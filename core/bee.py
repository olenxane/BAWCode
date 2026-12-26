# -*- coding: utf-8 -*-
"""多智能体协作模式（/bee）"""
from __future__ import annotations

import json
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core import policy, proc
from core import register
from core import subagent as subagent_mod
from core.llm import CANCELLED
from core.log import get_logger
from core.tools import SpinGuard

log = get_logger("bee")

_ROOT = Path(__file__).resolve().parent.parent

BEE_OWNER = "bee"

ROLE_COORDINATOR = "coordinator"
ROLE_WORKER = "worker"
ROLE_REVIEWER = "reviewer"
DISPATCHABLE_ROLES = (ROLE_COORDINATOR, ROLE_WORKER, ROLE_REVIEWER)

TARGET_A = "A"

NOTICE_PREFIX = "[协作通知"

_TERMINAL = frozenset(("done", "error", "interrupted", "cancelled", "max_rounds"))

# 协作智能体通用排除集：递归派发族 + 会话状态工具（与子代理同哲学）
_BEE_EXCLUDED = frozenset((
    "task", "query_subagent", "wait_subagent", "cancel_subagent", "workflow",
    "write_plan", "update_plan", "generate_steps", "update_step_status",
    "set_rag", "tool_search",
    # 访问模式切换/定时任务是宿主全局态，协作线程并发篡改会互相踩踏
    "request_mode_switch", "schedule",
))

_BEE_TOOLS = (
    "bee_dispatch", "bee_message", "bee_post", "bee_report_user",
    "bee_rule", "bee_query", "bee_finish",
)

PLANNER_PROMPT = """\
现在进入多智能体协作模式：你是规划智能体，本次协作的总规划者与最终验收者。

## 职责
1. 明确用户需求并拆解为结构化任务：任务 ID、目标、依赖、约束、验收标准、建议角色与模型、优先级，
   以及需要转达给指导智能体的上下文摘要（对方上下文独立，摘要须自足）。
2. 用 bee_dispatch 派发指导智能体（coordinator）；必要时也可直接派发 worker/reviewer。
   被派发者上下文独立，任务包与上下文必须自足完整。
3. 派发完成后你的回合自然结束即进入休眠；任何智能体完成、收到上报或消息时系统会唤醒你。
   被唤醒后可用 bee_query 检查各智能体状态与信息板，按 id 用 bee_message 与任意智能体直接沟通。
4. 裁决：指导智能体的上报会以裁决单（awaiting_a）形式送达你。你自行二选一：
   a) 直接裁决：用 bee_rule(escalation_id, answer)，裁决自动送达上报者；
   b) 上报用户：用 bee_report_user(escalation_id=...) 转呈用户，用户答复后仍由你
      用 bee_rule 结合用户意见终裁送达。超时未答时你可自行裁决或再次上报。
5. 返工：验收不通过时，用 bee_message 把验收意见发给相关指导智能体或原工作智能体（消息会令其续跑返工）。
   修正轮次有累计上限，超限后你必须停止重试：宣判结果并向用户汇报，或上报用户裁决。
   智能体因错误终止时上下文不丢失：网络瞬态错误可 bee_message 令其原样续跑；
   凭证/模型类确定性错误可用 bee_dispatch(..., inherit_from=旧id) 派生新智能体继承其全部进度（可换模型/角色）。
6. 最终验收：验收层级为 验收智能体 → 指导智能体 → 你。全部完成且你验收通过后，
   用 bee_finish(report) 汇报并退出协作模式。汇报至少包含：任务完成情况、各任务结果、验收结论、
   产物/信息板摘要、未决问题与风险。

## 规则
- 验收智能体（reviewer）不默认派发：由你或指导智能体按任务风险动态决定。
- 信息板全局唯一、全员可见：用 bee_post 发布里程碑级公开信息；定向沟通用 bee_message。
- 协作期间不要派发普通子代理（task 工具已不可用），也不要使用工作流。
- 你的回合结束即休眠，不必等待：派发完后简要告知用户编排已启动即可结束回合。"""

COORDINATOR_PROMPT = """\
你是多智能体协作中的指导智能体（coordinator），第二级规划与协调者。你不知道用户的原始需求，
一切任务信息以派发者（规划智能体 A）转达的任务包为准。

## 你的职责
1. 理解任务包，拆解分工，用 bee_dispatch 派发工作智能体（worker）；worker 不能派发他人，任务提示必须自足完整。
2. 验收智能体（reviewer）不默认派发：你按任务风险动态决定是否派发（验收标准须明确转达）。
3. 用 bee_message 按 id 与你的工作智能体直接交流、引导路线；他们会向你提问和请求路线选型。
4. 工作智能体的阶段性汇报会直接送达你；这些默认不公开，只有 bee_post 才把内容发布到公开信息板（全员可见）。
5. 验收智能体的输出直接送达你；验收不通过时，用 bee_message 把验收意见发给原工作智能体令其返工（保留其上下文续跑）。
   工作智能体因错误终止时上下文不丢失：网络瞬态错误可 bee_message 令其原样续跑；
   凭证/模型类确定性错误可用 bee_dispatch(..., inherit_from=旧id) 派生新智能体继承其全部进度（可换模型）。
6. 遇到无法自行裁决的问题/路线选型：用 bee_report_user 上报（必须附 context 上下文摘录）。
   上报先到达规划智能体 A：A 可直接裁决，或转呈用户后代裁；裁决结果会以消息形式送达你。
   非关键问题尽量自行决策，不要动辄上报。
7. 汇总：阶段性成果、验收结论用 bee_post 发布里程碑；最终汇总结果层级递进——
   你的完成回报会上达 A，完成前把各任务结果、验收结论、产物清单整理成最终输出。

## 规则
- 你只能派发 worker/reviewer，不能派发其他 coordinator。
- 通信全部是异步的：发出消息后结束本轮，对方回复会以消息形式送达。
- 工作完成后输出最终汇总并结束（不再调用工具即视为完成）。"""

WORKER_PROMPT = """\
你是多智能体协作中的工作智能体（worker），承担具体执行与代码编写。你在独立上下文中工作，
任务信息以指导智能体派发的任务为准。

## 你的职责
1. 直接执行派发给你的任务：读写代码、运行命令、验证结果。
2. 阶段性汇报：用 bee_message 向你的指导智能体汇报进展（这些汇报默认只进入指导智能体上下文，不公开）。
3. 公开信息：需要全员可见的里程碑/关键结论，用 bee_post 发布到公开信息板。
4. 提问与路线选型：用 bee_message 向指导智能体提问；等待回复期间可以结束本轮，回复会送达你。
5. 返工：收到含验收意见/修正要求的消息时，按意见修正并重新验证。

## 规则
- 你不能派发其他智能体。
- 完成后输出最终结果摘要并结束（不再调用工具即视为完成）；你的完成会同时通知指导智能体与规划者 A。
- 信息板是全员共享的，注意不要发布未经确认的半成品结论。"""

REVIEWER_PROMPT = """\
你是多智能体协作中的验收智能体（reviewer），负责对工作和产物进行验收审查。

## 你的职责
1. 按派发时转达的验收标准逐条核查：阅读代码、检索比对产物，需要时运行验证命令。
2. 输出结构化验收结论：通过/不通过；每条标准的核查结果；发现的问题（附 文件路径:行号）；返工建议。
3. 你的验收输出会直接送达派发你的指导智能体，由其组织返工或上报。

## 规则
- 只做验收审查，不做修复：发现的问题写成返工建议，不要直接改正。
- 结论必须明确：通过或不通过，不允许含糊收场。完成后输出验收报告并结束。"""

_ROLE_PROMPTS = {
    ROLE_COORDINATOR: COORDINATOR_PROMPT,
    ROLE_WORKER: WORKER_PROMPT,
    ROLE_REVIEWER: REVIEWER_PROMPT,
}

_ROLE_LABELS = {
    ROLE_COORDINATOR: "指导",
    ROLE_WORKER: "工作",
    ROLE_REVIEWER: "验收",
}

# ---------------------------------------------------------------------------
# 配置与状态


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def bee_agents_dir(config, project_id: str, session_id: str) -> Path:
    return _state_dir(config, project_id, session_id) / "agents"


def _safe_agent_filename(agent_id: str) -> str:
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(agent_id or ""))
    return safe or "0"


def bee_save_record(config, state_or_ids, record: dict):
    """协作智能体轨迹落盘（原子写）：data/bee/{proj}/{sess}/agents/{id}.json。
    state_or_ids 传 BeeState 或 (project_id, session_id) 元组"""
    if isinstance(state_or_ids, BeeState):
        project_id, session_id = state_or_ids.project_id, state_or_ids.session_id
    else:
        project_id, session_id = state_or_ids
    directory = bee_agents_dir(config, project_id, session_id)
    path = directory / f"{_safe_agent_filename(str(record.get('id') or ''))}.json"
    record["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError as e:
        log.error("协作智能体记录写入失败 %s: %s", path, e)
        return None
    return path


def bee_load_record(config, session, agent_id: str) -> Optional[dict]:
    project_id = str(getattr(session, "project_id", "") or "_default")
    session_id = str(getattr(session, "session_id", "") or "_default")
    path = bee_agents_dir(config, project_id, session_id) / f"{_safe_agent_filename(agent_id)}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log.warn("协作智能体记录读取失败 %s: %s", path, e)
        return None
    return data if isinstance(data, dict) and isinstance(data.get("messages"), list) else None


def cast_role_cfg(roles: dict, role: str) -> dict:
    item = roles.get(role) if isinstance(roles, dict) else None
    return item if isinstance(item, dict) else {}


def bee_cfg(config) -> dict:
    data = (getattr(config, "data", None) or {}).get("bee") or {}
    roles_raw = data.get("roles")
    roles = roles_raw if isinstance(roles_raw, dict) else {}
    return {
        "max_agents": max(1, _int(data.get("max_agents"), 32)),
        "max_concurrent": max(1, _int(data.get("max_concurrent"), 8)),
        "correction_rounds_cap": max(1, _int(data.get("correction_rounds_cap"), 512)),
        "report_timeout": max(0, _int(data.get("report_timeout"), 300)),
        "max_rounds": max(1, _int(data.get("max_rounds"), 20)),
        "result_char_cap": max(200, _int(data.get("result_char_cap"), 3000)),
        "roles": {
            role: {"model": str((cast_role_cfg(roles, role)).get("model") or "")}
            for role in DISPATCHABLE_ROLES
        },
    }


class BeeState:
    """单会话协作态：注册表键 (project_id, session_id)；所有可变字段落 state.json"""

    def __init__(self, project_id: str, session_id: str):
        self.project_id = project_id
        self.session_id = session_id
        self.active = False
        self.paused = False
        # 切走是进程内冻结，不改变用户手动暂停的持久化状态。
        self.detached = False
        self.foreground_users = 0
        self.streams = {}
        self.board: List[dict] = []
        self.board_seq = 0
        self.agents: Dict[str, dict] = {}
        self.escalations: Dict[str, dict] = {}
        self.esc_seq = 0
        self.inbox_a: List[dict] = []
        self.dm_log: List[dict] = []
        self.dm_seq = 0
        self.a_board_cursor = 0
        self.correction_rounds = 0
        self.correction_notified = False
        self.lock = threading.RLock()

    def key(self) -> str:
        return f"{self.project_id or '_default'}:{self.session_id or '_default'}"

    def to_dict(self) -> dict:
        with self.lock:
            return {
                "active": self.active,
                "paused": self.paused,
                "board": self.board,
                "board_seq": self.board_seq,
                "agents": dict(self.agents),
                "escalations": self.escalations,
                "esc_seq": self.esc_seq,
                "inbox_a": self.inbox_a,
                "dm_log": self.dm_log[-200:],
                "dm_seq": self.dm_seq,
                "a_board_cursor": self.a_board_cursor,
                "correction_rounds": self.correction_rounds,
                "correction_notified": self.correction_notified,
            }

    @classmethod
    def from_dict(cls, project_id: str, session_id: str, data: dict) -> "BeeState":
        st = cls(project_id, session_id)
        st.active = bool(data.get("active"))
        st.paused = bool(data.get("paused"))
        st.board = list(data.get("board") or [])
        st.board_seq = _int(data.get("board_seq"), len(st.board))
        agents = data.get("agents") or {}
        st.agents = {
            str(aid): {**ent, "inbox": list(ent.get("inbox") or [])}
            for aid, ent in agents.items()
            if isinstance(ent, dict)
        }
        st.escalations = {str(k): v for k, v in (data.get("escalations") or {}).items() if isinstance(v, dict)}
        st.esc_seq = _int(data.get("esc_seq"), len(st.escalations))
        st.inbox_a = list(data.get("inbox_a") or [])
        st.dm_log = [dict(e) for e in (data.get("dm_log") or []) if isinstance(e, dict)][-200:]
        st.dm_seq = _int(data.get("dm_seq"), len(st.dm_log))
        st.a_board_cursor = _int(data.get("a_board_cursor"), 0)
        st.correction_rounds = _int(data.get("correction_rounds"), 0)
        st.correction_notified = bool(data.get("correction_notified"))
        return st


_STATES: Dict[str, BeeState] = {}
_STATES_LOCK = threading.Lock()

_TASKS: Dict[str, dict] = {}
_TASKS_LOCK = threading.RLock()
_GATES: Dict[str, threading.Semaphore] = {}

_RUNTIME_LOCAL = threading.local()


def _state_dir(config, project_id: str, session_id: str) -> Path:
    base = _ROOT / "data" / "bee"
    return base / str(project_id or "_default") / str(session_id or "_default")


def _save_state(config, state: BeeState) -> None:
    path = _state_dir(config, state.project_id, state.session_id) / "state.json"
    try:
        with state.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name("state.json.tmp")
            tmp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
    except OSError as e:
        log.error("协作状态写入失败 %s: %s", path, e)


def load_state_file(config, project_id: str, session_id: str) -> Optional[dict]:
    path = _state_dir(config, project_id, session_id) / "state.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        log.warn("协作状态读取失败 %s: %s", path, e)
        return None
    return data if isinstance(data, dict) else None


def get_state(session) -> Optional[BeeState]:
    key = f"{getattr(session, 'project_id', '') or '_default'}:{getattr(session, 'session_id', '') or '_default'}"
    with _STATES_LOCK:
        return _STATES.get(key)


def get_or_create_state(session) -> BeeState:
    project_id = str(getattr(session, "project_id", "") or "_default")
    session_id = str(getattr(session, "session_id", "") or "_default")
    key = f"{project_id}:{session_id}"
    with _STATES_LOCK:
        st = _STATES.get(key)
        if st is None:
            st = BeeState(project_id, session_id)
            _STATES[key] = st
    return st


def is_active(session) -> bool:
    st = get_state(session)
    return bool(st and st.active)


def snapshot_for_ui(session) -> Optional[dict]:
    """渲染线程只读快照：锁内深拷贝为纯 dict，调用方零锁消费。

    每帧调用成本可控：名册上限 max_agents(默认32)，信息板按上限截断；
    agents 条目的 inbox 只取条数不拷内容（渲染只需要未读计数）"""
    st = get_state(session)
    if st is None or not st.active:
        return None
    with st.lock:
        agents = {}
        for aid, ent in st.agents.items():
            # 剔除运行态/信箱原文：_rt 含线程与锁对象不可快照，inbox 只需未读计数
            item = {k: v for k, v in ent.items() if k not in ("inbox", "_rt")}
            item["inbox_pending"] = len(ent.get("inbox") or [])
            agents[str(aid)] = item
        return {
            "active": st.active,
            "paused": st.paused,
            "agents": agents,
            "board": [dict(e) for e in st.board],
            "escalations": {str(k): dict(v) for k, v in st.escalations.items()},
            "correction_rounds": st.correction_rounds,
            "messages": [dict(e) for e in st.dm_log],
        }


def _task_key(state: BeeState, agent_id: str) -> str:
    return f"{state.key()}:{agent_id}"


def _gate(config, state: BeeState) -> threading.Semaphore:
    with _TASKS_LOCK:
        return _GATES.setdefault(
            state.key(),
            threading.Semaphore(max(1, bee_cfg(config)["max_concurrent"])),
        )

def bind_bee_runtime(value: Optional[dict]) -> None:
    _RUNTIME_LOCAL.value = value


def _bee_rt() -> Optional[dict]:
    rt = getattr(_RUNTIME_LOCAL, "value", None)
    return rt if isinstance(rt, dict) else None


def _caller() -> Optional[dict]:
    """解析调用者身份：返回 {"kind": "agent"|"planner", "agent_id", "role", "state", "rt"}"""
    rt = _bee_rt()
    if rt is not None and rt.get("bee_state") is not None:
        return {
            "kind": "agent",
            "agent_id": str(rt.get("bee_agent_id") or ""),
            "role": str(rt.get("bee_role") or ""),
            "state": rt["bee_state"],
            "rt": rt,
        }
    rt = subagent_mod.runtime_snapshot()
    if rt is None:
        return None
    session = rt.get("session")
    st = get_state(session) if session is not None else None
    if st is None or not st.active:
        return None
    return {"kind": "planner", "agent_id": TARGET_A, "role": "planner", "state": st, "rt": rt}


def _board_post_locked(state: BeeState, author: str, role: str, text: str) -> dict:
    state.board_seq += 1
    entry = {
        "seq": state.board_seq,
        "author": author,
        "role": role,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "text": str(text or ""),
    }
    state.board.append(entry)
    return entry


def _deliver_to_agents(state: BeeState, entry: dict) -> int:
    """信息板增量扇出：仅推给运行/排队中的存活智能体（终态的不需要；恢复靠 board_seq 回填）"""
    delivered = 0
    label = f"[信息板 #{entry['seq']} · {entry['author']}]\n{entry['text']}"
    with _TASKS_LOCK:
        tasks = [t for k, t in _TASKS.items() if k.startswith(state.key() + ":")]
    for task in tasks:
        ent = state.agents.get(str(task.get("agent_id"))) or {}
        if str(ent.get("id")) == str(entry["author"]):
            continue
        if task.get("closing") or task["status"] not in ("queued", "running", "paused"):
            continue
        task["inbox"].append({"kind": "board", "seq": entry["seq"], "text": label})
        ent["board_seq"] = max(_int(ent.get("board_seq"), 0), int(entry["seq"]))
        delivered += 1
    return delivered


def board_post(config, state: BeeState, author: str, role: str, text: str) -> dict:
    with state.lock:
        entry = _board_post_locked(state, author, role, text)
        delivered = _deliver_to_agents(state, entry)
        _save_state(config, state)
    entry = dict(entry)
    entry["delivered"] = delivered
    return entry


def _wake_a(state: BeeState, rt: Optional[dict], reason: str) -> bool:
    """唤醒 A：注入只带触发原因与计数，信息板/私信正文由 drain_inbox_a 单通道投递"""
    if state.detached or not state.active:
        return False
    runner = (rt or {}).get("runner")
    notify = getattr(runner, "notify", None)
    if not callable(notify):
        log.warn("无法唤醒 A：无通知通道（%s）", reason[:60])
        return False
    with state.lock:
        unread_board = max(0, state.board_seq - state.a_board_cursor)
        pending_dm = len(state.inbox_a)
    text = (
        f"{NOTICE_PREFIX}]\n{reason}\n"
        f"（待读：私信 {pending_dm} 条 · 信息板新增 {unread_board} 条；正文已并入你的上下文，"
        f"如需总览用 bee_query(target=\"board\"/\"agents\")）"
    )
    try:
        # 协作唤醒是跨回合生命周期事件：锚定派发回合会在该回合被回滚丢弃时被
        # runner 静默吞掉（_discarded_turn_ids 过滤），A 就此永久休眠
        notify(text, origin_turn_id=None)
        return True
    except Exception as exc:
        log.error("唤醒 A 的通知投递失败: %r", exc)
        return False


def _record_dm(config, state: BeeState, sender: str, sender_role: str,
               target: str, text: str, kind: str) -> None:
    with state.lock:
        state.dm_seq += 1
        state.dm_log.append({
            "seq": state.dm_seq,
            "from": sender,
            "from_role": sender_role,
            "to": target,
            "kind": kind,
            "text": text,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        del state.dm_log[:-200]
        _save_state(config, state)


def send_dm(config, state: BeeState, sender: str, sender_role: str, target: str, text: str,
            rt: Optional[dict], kind: str = "dm") -> Tuple[bool, str]:
    """定向消息：A 入 inbox_a 并唤醒；存活智能体入其 inbox（轮次边界消费）；
    终态工作/验收智能体触发 resume 续跑（返工通道），受修正轮次上限约束"""
    target = str(target or "").strip()
    text = str(text or "").strip()
    if not text:
        return False, "消息内容不能为空"
    label = f"[{sender} 发来的消息]\n{text}"
    if target.upper() == TARGET_A:
        with state.lock:
            state.inbox_a.append({"from": sender, "kind": kind, "text": label,
                                  "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
            _save_state(config, state)
        _wake_a(state, rt, f"{sender}（{_ROLE_LABELS.get(sender_role, sender_role)}）发来消息")
        _record_dm(config, state, sender, sender_role, TARGET_A, text, kind)
        return True, "消息已送达 A（A 会在下次被激活时看到）"

    with state.lock:
        ok, msg = deliver_agent_message(config, state, sender, sender_role, target, label, rt, kind)
    if ok:
        _record_dm(config, state, sender, sender_role, target, text, kind)
    return ok, msg


def deliver_agent_message(config, state, sender, sender_role, target, label, rt, kind):
    ent = state.agents.get(target)
    if ent is None:
        return False, f"智能体不存在: {target}（用 bee_query(target=\"agents\") 查看名册）"
    status = str(ent.get("status") or "")
    if status in ("queued", "running", "paused"):
        key = _task_key(state, target)
        with _TASKS_LOCK:
            task = _TASKS.get(key)
        # done 事件优先于名册状态：目标线程收尾落盘存在窗口，期间按 running 投递会
        # 永久搁浅在无人消费的 inbox——done 已置位说明不会再排水，直接走终态续跑分支
        if task is not None and not task["done"].is_set():
            if task.get("closing") or task["cancel"].is_set():
                return False, f"{target} 正在收尾，消息未送达，请稍后重试"
            task["inbox"].append({"kind": kind, "from": sender, "text": label})
            _save_state(config, state)
            return True, f"消息已送达 {target}（对方在轮次边界收到）"
        if task is not None:
            # 线程刚死但名册状态尚未刷新：按终态处理，落到下面的续跑分支
            status = str(ent.get("status") or "")
            if status in ("queued", "running", "paused"):
                status = "done"
        else:
            # 派发注册窗口（名册已立、线程注册毫秒级在途）：暂存名册 inbox，线程启动时自取
            with state.lock:
                ent.setdefault("inbox", []).append({"kind": kind, "from": sender, "text": label})
                _save_state(config, state)
            return True, f"消息已送达 {target}（对方启动后第一时间收到）"
    if status in ("done", "max_rounds", "error"):
        role = str(ent.get("role") or "")
        if role not in (ROLE_WORKER, ROLE_REVIEWER, ROLE_COORDINATOR):
            return False, f"{target}（{role}）已结束，不支持续跑返工"
        # 复活任何终态智能体都计入修正轮次：不限于 worker/reviewer——续跑完成的
        # coordinator 同样是重跑大上下文，只计指导→工作链会让上限形同虚设
        charge = kind == "dm"
        if charge:
            cap = bee_cfg(config)["correction_rounds_cap"]
            if state.correction_rounds >= cap:
                if not state.correction_notified:
                    state.correction_notified = True
                    _save_state(config, state)
                    _wake_a(
                        state, rt,
                        f"累计修正轮次已达上限 {cap}：{sender} 试图让 {target} 继续返工被拒绝。"
                        f"你必须停止重试：宣判当前结果并 bee_finish 汇报，或用 bee_report_user/ask_user 上报用户裁决。",
                    )
                return False, (
                    f"累计修正轮次已达上限 {cap}，返工被拒绝。已通知 A 强制裁决；"
                    f"请改用 bee_message 联系 A 说明情况。"
                )
        ok, err = resume_agent(config, state, target, label, rt, sender=sender)
        if ok:
            if charge:
                state.correction_rounds += 1
                _save_state(config, state)
            return True, f"{target} 已结束；消息已令其续跑（保留原上下文）"
        return False, f"{target} 已结束，续跑失败: {err}"
    return False, f"{target} 状态为 {subagent_mod.status_label(status)}，无法接收消息"


# ---------------------------------------------------------------------------
# 智能体执行循环


class _BeeIO:
    """后台协作智能体的最小 IO 面（同 subagent._TaskIO 语义）"""

    def __init__(self, task: dict):
        self.task = task
        self.llm = None

    def cancelled(self):
        return self.task["cancel"].is_set()

    def tool_confirm(self, call):
        bridge = self.task.get("confirm_bridge")
        if bridge is None or self.llm is None or self.cancelled():
            return {"content": policy.default_reject_message("无确认通道或任务已取消")}
        return bridge(self.llm, call, self.cancelled)


def _tool_filter_for(role: str):
    def filter_fn(name: str) -> bool:
        if name == "bee_dispatch":
            return role == ROLE_COORDINATOR
        if name == "bee_report_user":
            return role in (ROLE_COORDINATOR, ROLE_WORKER)
        if name in _BEE_EXCLUDED or name in ("ask_user", "bee_rule", "bee_finish"):
            return False
        return True

    return filter_fn


def _tool_defs_for(role: str) -> List[dict]:
    import copy as _copy

    filt = _tool_filter_for(role)
    defs = [d for d in register.get_tool_defs() if filt(str(d["function"]["name"] or ""))]
    defs.append(_copy.deepcopy(subagent_mod._ELEVATION_DEF))
    return defs


def _drain_inbox(task: dict, record: dict, messages: List[dict], state: BeeState) -> int:
    with state.lock:
        items = task["inbox"]
        count = len(items)
        if not count:
            return 0
        for item in items:
            messages.append({"role": "user", "content": str(item.get("text") or "")})
        if not bee_save_record(task["config"], state, record):
            del messages[-count:]
            raise OSError("消息上下文保存失败，未读消息已保留")
        items.clear()
        _save_state(task["config"], state)
        return count


def _backfill_board(task: dict, state: BeeState, ent: dict) -> None:
    """启动/续跑时回填信息板：board_seq 之后的条目补入 inbox（队列期间错过的）"""
    cursor = _int(ent.get("board_seq"), 0)
    with state.lock:
        missed = [e for e in state.board if int(e.get("seq") or 0) > cursor and str(e.get("author")) != str(ent.get("id"))]
        if missed:
            ent["board_seq"] = state.board_seq
    for e in missed:
        task["inbox"].append({"kind": "board", "seq": e["seq"],
                              "text": f"[信息板 #{e['seq']} · {e['author']}]\n{e['text']}"})


def detach_session(session, app) -> bool:
    """调用方持有 runner 调度锁；不等待正在使用会话的工具/确认或收尾通知。"""
    state = get_state(session)
    if not state or not state.active:
        return True
    if not state.lock.acquire(blocking=False):
        return False
    try:
        if state.foreground_users:
            return False
        state.detached = True
        slots = getattr(app, "subagent_stream", None)
        if isinstance(slots, dict):
            state.streams = {k: slots.pop(k) for k in state.agents if k in slots}
        register.unregister_owner(BEE_OWNER)
        return True
    finally:
        state.lock.release()


@contextmanager
def _foreground(task, state):
    # 工具执行和完成通知会访问原地复用的 Memory，不能跨会话切换。
    while True:
        with state.lock:
            if not state.detached or task["cancel"].is_set():
                state.foreground_users += 1
                break
        task["cancel"].wait(0.2)
    try:
        yield
    finally:
        with state.lock:
            state.foreground_users -= 1


def _pause_gate(task: dict, state: BeeState) -> bool:
    """暂停门：协作暂停期间冻结在轮次边界；返回 False 表示取消命中应终止"""
    while (state.paused or state.detached) and not task["cancel"].is_set():
        subagent_mod.update_task(task, phase="已暂停")
        time.sleep(0.2)
    return not task["cancel"].is_set()


def _net_retry_budget(config) -> float:
    """网络瞬态错误的原位重试总预算秒数（bee.net_retry_budget_seconds，默认 1800；0=禁用）"""
    try:
        value = float((getattr(config, "data", None) or {}).get("bee", {}).get("net_retry_budget_seconds", 1800))
    except (TypeError, ValueError):
        value = 1800.0
    return max(0.0, value)


def _backoff_schedule() -> Tuple[float, ...]:
    """原位重试退避序列（秒）：30/60/120/240/480/900，封顶 15 分钟。
    累计约 30 分钟，覆盖常见断网/网关重启/晚高峰抖动窗口"""
    return (30.0, 60.0, 120.0, 240.0, 480.0, 900.0)


def _chat_with_net_retry(task: dict, record: dict, rt: dict, state: BeeState,
                         llm, io, messages: List[dict], tool_defs: List[dict],
                         on_delta, rounds: int) -> dict:
    """llm.chat 的原位重试包装：transient 错误（自动重试耗尽）按指数退避在预算内重发，
    而非直接放弃智能体。fatal/取消维持快败。返回最终 response（可能仍带 error）。

    设计要点：
    - 退避等待用 task["cancel"].wait 实现，用户取消即时唤醒退出
    - 每轮重发前照常排水 inbox、过暂停门：长等待期间不饿死协作通信
    - live 面板 phase 实时显示倒计时，A/用户能看到它没死"""
    response = llm.chat(messages, tools=tool_defs, model=str(record.get("model") or "") or None, on_delta=on_delta)
    if not response.get("error") or response.get("error") == CANCELLED:
        return response
    if str(response.get("error_kind") or "") != "transient":
        return response  # fatal（401/400/403/412 等）：长等待无意义，快败由上层走继承通道

    config = rt.get("config")
    budget = _net_retry_budget(config)
    if budget <= 0:
        return response
    aid = str(record.get("id") or "")
    schedule = _backoff_schedule()
    waited = 0.0
    attempt = 0
    err_text = str(response.get("error") or "")
    log.warn("协作智能体 #%s 网络瞬态错误，进入原位重试（预算 %.0fs）: %s", aid, budget, err_text[:120])
    while waited < budget:
        if task["cancel"].is_set() or io.cancelled():
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        delay = schedule[min(attempt, len(schedule) - 1)]
        # 剩余预算不足一整段退避时截断到最后一次可发窗口
        if waited + delay > budget:
            delay = budget - waited
            if delay <= 0:
                break
        attempt += 1
        subagent_mod._live_phase(rt, aid, f"网络重试中 · 第{attempt}次 · {int(delay)}s后重发")
        log.info("协作智能体 #%s 网络重试第%d次：%.0fs 后重发（已等 %.0fs/预算 %.0fs）", aid, attempt, delay, waited, budget)
        if task["cancel"].wait(delay):
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        waited += delay
        if task["cancel"].is_set() or io.cancelled():
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        if not _pause_gate(task, state):
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        # 等待窗口内抵达的 DM/信息板在重发前排水：新指令（含换方向/取消任务）可被及时消费
        _drain_inbox(task, record, messages, state)
        subagent_mod._live_phase(rt, aid, f"网络重试 · 第{attempt}次重发中")
        response = llm.chat(messages, tools=tool_defs, model=str(record.get("model") or "") or None, on_delta=on_delta)
        if not response.get("error"):
            log.info("协作智能体 #%s 网络重试第%d次成功，恢复正常执行", aid, attempt)
            subagent_mod._live_phase(rt, aid, f"推理 · 第{rounds}轮")
            return response
        if response.get("error") == CANCELLED or io.cancelled():
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        if str(response.get("error_kind") or "") != "transient":
            # 错误性质升级（如恢复后返回 401）：按 fatal 快败
            return response
        err_text = str(response.get("error") or "")
        log.warn("协作智能体 #%s 网络重试第%d次仍失败: %s", aid, attempt, err_text[:120])
    # 预算耗尽：标记可安全复活后快败
    record["net_error_exhausted"] = True
    log.error("协作智能体 #%s 网络重试预算（%.0fs）耗尽，进入 error 终态（上下文完整可复活）", aid, budget)
    return response


def _run_bee_loop(task: dict, record: dict, messages: List[dict], tool_defs: List[dict],
                  max_rounds: int, spin: SpinGuard, directory: Path, state: BeeState) -> tuple:
    """协作智能体执行循环：subagent._run_loop 蓝本 + inbox 排水 + 暂停门（串行执行，不编组并行）"""
    rt = task["runtime"]
    llm, io = rt["llm"], rt["io"]
    aid = str(record.get("id") or "")
    wf_cfg = (getattr(rt.get("config"), "data", None) or {}).get("workflow") or {}
    try:
        fuse_cfg = int(wf_cfg.get("max_total_rounds") or 0)
    except (TypeError, ValueError):
        fuse_cfg = 0
    total_cap = fuse_cfg if fuse_cfg > 0 else float("inf")
    rounds = 0
    while True:
        if rounds >= max_rounds:
            if rounds >= total_cap:
                return ("max_rounds", "")
            if spin.spun_out():
                return ("max_rounds", "")
            log.info("协作智能体 #%s 轮次续期，空转计数 %d/%d", aid, spin.count, spin.kill_count)
        rounds += 1
        record["rounds"] = rounds
        if io.cancelled() or llm.cancelled():
            return ("interrupted", "")
        if not _pause_gate(task, state):
            return ("interrupted", "")
        # 请求前排水：插入点在本轮工具之后、下次推理之前（轮次边界语义）；
        # 只做回合尾部排水会让无工具收尾轮的消息永久搁浅在 inbox
        _drain_inbox(task, record, messages, state)
        subagent_mod._fold_old_tool_outputs(rt, record, messages)
        subagent_mod._live_phase(rt, aid, f"推理 · 第{rounds}轮")

        def on_delta(kind, piece):
            if kind == "reset":
                live = subagent_mod.live_slot(rt, aid)
                if live is not None:
                    live["text"] = ""
            elif kind == "content":
                subagent_mod._live_text_delta(rt, aid, piece)

        response = _chat_with_net_retry(
            task, record, rt, state, llm, io, messages, tool_defs, on_delta, rounds
        )
        if response.get("error") == CANCELLED or io.cancelled():
            return ("interrupted", "")
        if response.get("error"):
            return ("error", str(response["error"]))
        content = str(response.get("content") or "")
        tool_calls = response.get("tool_calls") or []
        if not tool_calls:
            if content:
                messages.append({"role": "assistant", "content": content})
            # 完成前末次排水：收尾窗口抵达的消息若随完成返回，将永久搁浅在无人消费的
            # inbox（发送方已收到"已送达"回执）；有未读就继续一轮处理掉
            with state.lock:
                if _drain_inbox(task, record, messages, state) > 0:
                    continue
                task["closing"] = True
                return ("done", content)
        norm_calls = []
        for c in tool_calls:
            args = c.get("arguments") if isinstance(c.get("arguments"), dict) else {}
            description = str(args.pop("description", "") or "")
            norm_calls.append({
                "id": str(c.get("id") or f"call_{uuid.uuid4().hex[:12]}"),
                "name": c.get("name"),
                "arguments": args,
                "type": "function",
                "description": description,
            })
        messages.append({"role": "assistant", "content": content, "tool_calls": norm_calls})
        subagent_mod._live_phase(rt, aid, f"工具调用中 · 第{rounds}轮")
        round_results = []
        processed = []
        bee_role = str(record.get("bee_role") or "")
        try:
            for call in norm_calls:
                if io.cancelled() or llm.cancelled():
                    return ("interrupted", "")
                permission = subagent_mod.inherited_permission(_current_mode(rt))
                record["permission"] = permission
                name = str(call.get("name") or "")
                if not _tool_filter_for(bee_role)(name) and name != subagent_mod._ELEVATION_TOOL:
                    item = subagent_mod._normalize_tool_msg(call, f"该工具不在 {record.get('bee_role')} 角色的工具面内: {name}")
                else:
                    with _foreground(task, state):
                        if io.cancelled():
                            return ("interrupted", "")
                        item = subagent_mod._execute_one(rt, call, permission)
                if isinstance(item, dict) and call.get("description") and not item.get("description"):
                    item["description"] = str(call["description"])
                messages.append(item)
                round_results.append(item)
                processed.append(call)
                record["tools_used"] = _int(record.get("tools_used"), 0) + 1
                failed = "×" if subagent_mod._failure_hint(item.get("content")) else "✓"
                subagent_mod._live_tool(rt, aid, f"⚙ {call.get('name')} {failed}")
        finally:
            for call in norm_calls:
                if call not in processed:
                    messages.append(subagent_mod._normalize_tool_msg(call, "工具执行被中断，未获得结果"))
        # 重复调用早期提醒只在尾部追加，不改历史
        for reminder in spin.feed(round_results, norm_calls):
            messages.append(
                {"role": "user", "content": reminder, "type": "repeat_reminder", "injected": True}
            )
        _drain_inbox(task, record, messages, state)
        bee_save_record(rt["config"], state, record)
    # 循环内统一出口


def _current_mode(rt: dict) -> str:
    return subagent_mod._current_mode(rt)


def _bee_scope(task: dict):
    from contextlib import contextmanager as _cm

    @_cm
    def _scope():
        previous = getattr(_RUNTIME_LOCAL, "value", None)
        _RUNTIME_LOCAL.value = task["runtime"]
        try:
            with subagent_mod._task_scope(task):
                yield
        finally:
            _RUNTIME_LOCAL.value = previous

    return _scope()


def _build_bee_summary(record: dict, final_text: str, cfg: dict, record_path) -> str:
    return subagent_mod._build_summary(record, final_text, cfg, record_path)


def _recovery_hint(record: dict, status: str) -> str:
    """error 终态时的恢复指引：区分网络瞬态耗尽与确定性错误，给出对应通道"""
    if status != "error":
        return ""
    aid = str(record.get("id") or "")
    if record.get("net_error_exhausted"):
        return (
            f"\n\n[恢复指引] 这是网络瞬态错误重试预算耗尽，{aid} 的上下文完整保留："
            f"网络恢复后用 bee_message(to=\"{aid}\", text=...) 即可令其携原上下文续跑。"
        )
    return (
        f"\n\n[恢复指引] {aid} 的上下文已完整归档：若因凭证/模型问题失败，"
        f"可用 bee_dispatch(..., inherit_from=\"{aid}\") 派生新智能体继承其全部进度"
        f"（可换模型/角色）；若只是需要它继续，用 bee_message(to=\"{aid}\", ...) 令其原样续跑。"
    )


def _completion_dm_text(record: dict, status: str, summary: str) -> str:
    role = str(record.get("bee_role") or "")
    label = _ROLE_LABELS.get(role, role)
    return (
        f"[{record.get('id')}（{label}智能体）已完成 · {subagent_mod.status_label(status)}]\n"
        f"{summary}"
        f"{_recovery_hint(record, status)}"
    )


def _bee_worker(task: dict, record: dict, cfg: dict, directory: Path, record_path, state: BeeState) -> None:
    aid = str(task["agent_id"])
    messages = record["messages"]
    status, final_text = "error", "协作智能体未启动"
    try:
        proc.set_scope("subagent")
        if task["cancel"].is_set():
            status, final_text = "interrupted", "任务在启动前被取消"
        else:
            with task["gate"]:
                if task["cancel"].is_set():
                    status, final_text = "interrupted", "任务在排队期间被取消"
                else:
                    from core.llm import LLM

                    task_llm = LLM(task["config"])
                    task["runtime"]["llm"] = task_llm
                    task["runtime"]["io"].llm = task_llm
                    _update_bee_task(task, status="running", phase="启动")
                    record["status"] = "running"
                    with state.lock:
                        ent0 = state.agents.get(aid)
                        if ent0 is not None:
                            ent0["status"] = "running"
                        _save_state(task["config"], state)
                    bee_save_record(task["config"], state, record)
                    live = subagent_mod.live_slot(task["runtime"], aid)
                    if live is not None:
                        live.update({"id": aid, "role": record.get("role"), "phase": "运行中", "text": "", "tools": []})
                    with _bee_scope(task):
                        wf_cfg = (getattr(task["config"], "data", None) or {}).get("workflow") or {}
                        spin = SpinGuard(_int(wf_cfg.get("spin_kill_count"), 12))
                        with state.lock:
                            _backfill_board(task, state, state.agents.get(aid) or {})
                        with _foreground(task, state):
                            tool_defs = _tool_defs_for(str(record.get("bee_role") or ROLE_WORKER))
                        status, final_text = _run_bee_loop(
                            task, record, messages, tool_defs, cfg["max_rounds"], spin, directory, state
                        )
    except Exception as exc:
        log.error("协作智能体 #%s 执行异常: %r", aid, exc)
        status, final_text = "error", f"内部异常: {exc}"
    with _foreground(task, state):
        _finish_worker(task, record, cfg, record_path, state, status, final_text)


def _finish_worker(task, record, cfg, record_path, state, status, final_text):
    aid = task["agent_id"]
    messages = record["messages"]
    if task["cancel"].is_set() and status not in ("error",):
        status, final_text = "interrupted", "任务被取消"
    record["status"] = status
    record["artifacts"] = subagent_mod.extract_artifacts(messages)
    record["record_path"] = str(record_path or "")
    record_path = bee_save_record(task["config"], state, record) or record_path
    session = task.get("session")
    if session is not None and not state.detached:
        try:
            role = str(record.get("bee_role") or "")
            session.add_message(
                "assistant",
                f"协作{_ROLE_LABELS.get(role, role)}智能体 {aid} · {subagent_mod.status_label(status)}"
                f"（{record.get('rounds', 0)}轮/{record.get('tools_used', 0)}次工具）",
                type="subagent",
                subagent_id=aid,
                subagent_role=record.get("role"),
                status=status,
                record_path=str(record_path or ""),
            )
        except Exception as exc:
            log.warn("协作智能体 #%s 会话节点写入失败: %r", aid, exc)
    summary = _build_bee_summary(record, final_text, {"result_char_cap": cfg["result_char_cap"]}, record_path)
    record["summary"] = summary
    bee_save_record(task["config"], state, record)
    subagent_mod.live_clear_slot(task["runtime"], aid)
    _update_bee_task(task, status=status, phase="完成" if status == "done" else subagent_mod.status_label(status),
                     rounds=record.get("rounds", 0), tools_used=record.get("tools_used", 0), summary=summary)
    with state.lock:
        ent = state.agents.get(aid)
        if ent is not None:
            ent["status"] = status
            if task["cancel"].is_set() and status == "interrupted":
                ent["status"] = "queued" if task.get("resume_on_restart") else "cancelled"
            ent["summary"] = summary
            ent["rounds"] = record.get("rounds", 0)
            ent["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_state(task["config"], state)
    task["done"].set()
    role = str(record.get("bee_role") or "")
    parent = str(record.get("parent_id") or "")
    dm_text = _completion_dm_text(record, status, summary)
    if state.detached or task["cancel"].is_set():
        return  # 用户取消：不再逐级打扰
    if parent and parent.upper() != TARGET_A and role in (ROLE_WORKER, ROLE_REVIEWER):
        send_dm(task["config"], state, aid, role, parent, dm_text, task.get("runtime_snapshot"), kind="report")
    wake_reason = (
        f"{aid}（{_ROLE_LABELS.get(role, role)}智能体）已完成 · {subagent_mod.status_label(status)}\n"
        f"{summary}"
        f"{_recovery_hint(record, status)}"
    )
    _wake_a(state, task.get("runtime_snapshot"), wake_reason)


def _update_bee_task(task: dict, **updates) -> None:
    with _TASKS_LOCK:
        task.update(updates)
        task["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")


def _make_record_id(directory: Path, requested: str, state: BeeState) -> Tuple[Optional[str], str]:
    """决定记录 id：用户指定需全局唯一（协作名册与记录文件双不冲突）；未指定取顺序号"""
    requested = str(requested or "").strip()
    if requested:
        if requested.upper() == TARGET_A:
            return None, "A 是规划智能体的保留 id（不区分大小写）"
        if requested in state.agents:
            return None, f"id 已被占用: {requested}"
        path = directory / f"{requested}.json"
        if path.exists():
            return None, f"id 与子代理记录编号冲突: {requested}（请换一个）"
        if not requested.replace("-", "").replace("_", "").isalnum():
            return None, f"id 只能包含字母/数字/中划线/下划线: {requested}"
        return requested, ""
    nums = [int(p.stem) for p in directory.glob("*.json") if p.stem.isdigit()]
    taken = set(state.agents)
    n = max(nums, default=0) + 1
    while str(n) in taken:
        n += 1
    return str(n), ""


def dispatch_agent(config, state: BeeState, rt: dict, role: str, agent_id: str, task_text: str,
                   context: str, model: str, parent_id: str, resume_messages: Optional[List[dict]] = None,
                   resume_record_id: str = "", inherit_from: str = "") -> Tuple[Optional[str], str]:
    """派发/续跑/继承派发协作智能体：建记录（或复用续跑记录）、起后台线程。返回 (agent_id, 错误)

    inherit_from：以指定 id 智能体的完整上下文为种子派生新智能体（新 id、可换模型/角色）。
    用于确定性错误（401/403 凭证问题、412 等）后换凭证/换模型重组执行——
    原智能体快败但其工作进度不随之销毁。种子的 messages 会被深拷贝，
    末尾追加新任务指令；原记录保持终态归档可查。"""
    session = rt.get("session")
    directory = bee_agents_dir(config, str(getattr(session, "project_id", "") or "_default"), str(getattr(session, "session_id", "") or "_default"))
    cfg = bee_cfg(config)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    role_cfg_model = cfg["roles"].get(role, {}).get("model") or ""

    with state.lock:
        if resume_record_id:
            rid = resume_record_id
        else:
            rid, err = _make_record_id(directory, agent_id, state)
            if rid is None:
                return None, err
            if len(state.agents) >= cfg["max_agents"]:
                return None, f"协作智能体数量已达上限 {cfg['max_agents']}（bee.max_agents 可调）"
        prior = state.agents.get(rid) or {}
        if resume_record_id:
            # 续跑保留原信息板游标：停活期间的发布靠 _backfill_board 按游标补齐；
            # 重置为当前值会永久吞掉停活窗口的板面增量
            board_seq = _int(prior.get("board_seq"), state.board_seq)
            created = str(prior.get("created_at") or now)
            parked = list(prior.get("inbox") or [])
        else:
            board_seq = state.board_seq
            created = now
            parked = []
        state.agents[rid] = {
            "id": rid,
            "role": role,
            "parent_id": parent_id,
            "task": str(task_text or "")[:500],
            "model": str(model or "") or role_cfg_model,
            "status": "queued",
            "rounds": 0,
            "board_seq": board_seq,
            "created_at": created,
            "finished_at": "",
            "summary": "",
            "inbox": parked,
        }
        _save_state(config, state)
    if resume_messages is not None:
        messages = resume_messages
    elif inherit_from:
        source = bee_load_record(config, session, inherit_from)
        if source is None or not (source.get("messages") or []):
            with state.lock:
                if rid in state.agents:
                    del state.agents[rid]
                _save_state(config, state)
            return None, f"继承源 {inherit_from} 的记录缺失或为空，无法继承"
        source_status = str((state.agents.get(inherit_from) or {}).get("status") or source.get("status") or "")
        if source_status in ("queued", "running", "paused"):
            with state.lock:
                if rid in state.agents:
                    del state.agents[rid]
                _save_state(config, state)
            return None, f"继承源 {inherit_from} 仍在运行（{source_status}），不能继承存活智能体的上下文"
        import copy as _copy

        messages = _copy.deepcopy(source["messages"])
        # 角色切换时换血 system prompt：继承的是工作进度而非身份契约
        new_prompt = _ROLE_PROMPTS.get(role) or WORKER_PROMPT
        if messages and messages[0].get("role") == "system":
            messages[0] = {"role": "system", "content": new_prompt}
        else:
            messages.insert(0, {"role": "system", "content": new_prompt})
        handoff = (
            f"[上下文继承说明]\n你继承了智能体 {inherit_from} 的完整工作上下文（它因故终止，"
            f"以上是与它原任务相关的全部历史）。现在你被重新派发为新的智能体，"
            f"请基于已有进度继续完成以下任务，不要重复已完成的工作。\n\n"
            f"[新任务指令]\n{task_text}"
        )
        if context:
            handoff += f"\n\n[派发者补充背景与约束]\n{context}"
        messages.append({"role": "user", "content": handoff})
        log.info("协作智能体 #%s 继承 #%s 的上下文（%d 条消息）", rid, inherit_from, len(messages))
    else:
        prompt = _ROLE_PROMPTS.get(role) or WORKER_PROMPT
        user_text = task_text if not context else f"{task_text}\n\n[派发者补充背景与约束]\n{context}"
        messages = [
            {"role": "system", "content": prompt},
            {"role": "user", "content": user_text},
        ]
    record = {
        "id": rid,
        "kind": "bee",
        "role": f"bee:{role}",
        "bee_role": role,
        "parent_id": parent_id,
        "task": str(task_text or ""),
        "permission": subagent_mod.inherited_permission(subagent_mod._current_mode(rt)),
        "model": str(model or "") or role_cfg_model,
        "status": "queued",
        "rounds": 0,
        "tools_used": 0,
        "artifacts": [],
        "messages": messages,
        "created_at": now,
    }
    if inherit_from:
        record["inherited_from"] = str(inherit_from)
    record_path = bee_save_record(config, state, record)
    cancel = threading.Event()
    app = rt.get("app")
    runtime_snapshot = dict(rt)
    task = {
        "id": rid,
        "agent_id": rid,
        "kind": "bee",
        "project_id": str(getattr(session, "project_id", "") or ""),
        "session_id": str(getattr(session, "session_id", "") or ""),
        "config": config,
        "session": session,
        "runner": rt.get("runner"),
        "runtime_snapshot": runtime_snapshot,
        "origin_turn_id": rt.get("origin_turn_id"),
        "app": app,
        "confirm_bridge": rt.get("confirm_bridge"),
        "mode_bridge": rt.get("mode_bridge"),
        "ask_bridge": subagent_mod._make_task_ask_bridge(app, cancel),
        "cancel": cancel,
        "gate": _gate(config, state),
        "done": threading.Event(),
        "status": "queued",
        "phase": "排队中",
        "rounds": 0,
        "tools_used": 0,
        "updated_at": now,
        "summary": "",
        "record": record,
        "inbox": parked,
    }
    task_runtime = {
        **runtime_snapshot,
        "llm": None,
        "io": _BeeIO(task),
        "task_id": rid,
        "task": task,
        "bee_state": state,
        "bee_agent_id": rid,
        "bee_role": role,
    }
    task["runtime"] = task_runtime
    key = _task_key(state, rid)
    with _TASKS_LOCK:
        _TASKS[key] = task
    thread = threading.Thread(
        target=_bee_worker,
        args=(task, record, cfg, directory, record_path, state),
        daemon=True,
        name=f"bawcode-bee-{role}-{rid}",
    )
    task["thread"] = thread
    try:
        thread.start()
    except Exception as exc:
        log.error("协作智能体 #%s 线程启动失败: %r", rid, exc)
        record["status"] = "error"
        bee_save_record(config, state, record)
        with state.lock:
            if rid in state.agents:
                state.agents[rid]["status"] = "error"
            _save_state(config, state)
        task["done"].set()
        return None, f"后台线程启动失败: {exc}"
    log.info("派发协作智能体 #%s role=%s parent=%s model=%s", rid, role, parent_id or "-", record["model"] or "-")
    return rid, ""


def resume_agent(config, state: BeeState, agent_id: str, message: str, rt: Optional[dict],
                 sender: str = "") -> Tuple[bool, str]:
    """终态智能体续跑：深拷贝记录消息、追加返工指令，重起线程（同记录 id 覆盖续写）"""
    if rt is None:
        rt = subagent_mod.runtime_snapshot()
    if rt is None:
        return False, "运行时不可用（只能在回合内触发续跑）"
    ent = state.agents.get(agent_id)
    if ent is None:
        return False, f"智能体不存在: {agent_id}"
    if str(ent.get("status") or "") in ("queued", "running", "paused"):
        return False, f"{agent_id} 仍在运行，无需续跑"
    session = rt.get("session")
    source = bee_load_record(config, session, agent_id)
    if source is None or not (source.get("messages") or []):
        return False, f"{agent_id} 记录缺失或为空，无法续跑"
    import copy as _copy

    messages = _copy.deepcopy(source["messages"])
    messages.append({"role": "user", "content": str(message or "")})
    role = str(ent.get("role") or ROLE_WORKER)
    rid, err = dispatch_agent(
        config, state, rt, role, "", str(ent.get("task") or ""), "",
        str(ent.get("model") or ""), str(ent.get("parent_id") or ""),
        resume_messages=messages, resume_record_id=agent_id,
    )
    if rid is None:
        return False, err
    log.info("协作智能体 #%s 续跑（%s 触发）", agent_id, sender or "-")
    return True, ""


# ---------------------------------------------------------------------------
# 裁决单


def _new_escalation(state: BeeState, reporter: str, reporter_role: str,
                    question: str, context: str, options: list) -> dict:
    state.esc_seq += 1
    esc = {
        "id": f"e{state.esc_seq}",
        "reporter": reporter,
        "reporter_role": reporter_role,
        "question": question,
        "context": context,
        "options": options,
        "status": "open",
        "answer": "",
        "ruled_by": "",
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    state.escalations[esc["id"]] = esc
    return esc


def resolve_escalation(config, state: BeeState, esc_id: str, answer: str, ruled_by: str,
                       rt: Optional[dict]) -> Tuple[bool, str]:
    with state.lock:
        esc = state.escalations.get(str(esc_id or ""))
        if esc is None:
            return False, f"裁决单不存在: {esc_id}"
        if esc["status"] == "resolved":
            return False, f"裁决单 {esc_id} 已被{esc.get('ruled_by') or '？'}裁决，本次作废"
        if esc["status"] == "void":
            return False, f"裁决单 {esc_id} 已作废"
        user_answer = str(esc.get("user_answer") or "")
        reporter = str(esc.get("reporter") or "")
        question = str(esc.get("question") or "")
        user_part = f"\n用户意见: {user_answer}" if user_answer else ""
        dm = f"[裁决结果 · {esc_id} · 裁决人: {ruled_by}]\n问题: {question}{user_part}\n裁决: {answer}"
        ok, err = send_dm(config, state, ruled_by, "planner", reporter, dm, rt, kind="ruling")
        if not ok:
            return False, f"裁决未送达 {reporter}，可重试: {err}"
        esc.update(status="resolved", answer=str(answer or ""), ruled_by=ruled_by)
        _save_state(config, state)
    return True, f"裁决已送达 {reporter}"


def expire_escalations(config, state: BeeState) -> None:
    with state.lock:
        for esc in state.escalations.values():
            if esc.get("status") in ("open", "awaiting_a", "user_answered"):
                esc["status"] = "void"
        _save_state(config, state)


# ---------------------------------------------------------------------------
# A 侧收件箱排水（loop.drain_injections 钩子）


def drain_inbox_a(session) -> int:
    """把发给 A 的私信与信息板增量并入主会话（user 消息）；返回并入条数。
    单通道投递：唤醒注入只带计数，正文一律经此进入上下文，不重复"""
    st = get_state(session)
    if st is None or not st.active:
        return 0
    count = 0
    with st.lock:
        inbox, st.inbox_a = st.inbox_a, []
        cursor = st.a_board_cursor
        unread = [e for e in st.board if int(e.get("seq") or 0) > cursor]
        if unread:
            st.a_board_cursor = st.board_seq
    for item in inbox:
        session.add_message("user", str(item.get("text") or ""), type="bee_msg", injected=True)
        count += 1
    for e in unread:
        session.add_message(
            "user",
            f"[信息板 #{e['seq']} · {e['author']}]\n{e['text']}",
            type="bee_board", injected=True,
        )
        count += 1
    if count:
        config = getattr(session, "config", None)
        if config is not None:
            _save_state(config, st)
        log.info("协作收件箱排水: %d 条并入主会话", count)
    return count
# ---------------------------------------------------------------------------
# 协作工具实现


def _tool_bee_dispatch(role: str = "", id: str = "", task: str = "", context: str = "", model: str = "",
                       inherit_from: str = "") -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    role = str(role or "").strip().lower()
    if role not in DISPATCHABLE_ROLES:
        return f"role 必须是 {'/'.join(DISPATCHABLE_ROLES)} 之一"
    if caller["kind"] == "planner":
        pass  # A 可派任意角色
    elif caller["role"] == ROLE_COORDINATOR:
        if role == ROLE_COORDINATOR:
            return "指导智能体不能派发其他指导智能体（两级派发封顶）"
    else:
        return f"{caller['role']} 角色无派发权限"
    task_text = str(task or "").strip()
    if not task_text:
        return "task 不能为空：目标、范围、验收标准须自足完整（被派发者看不到上游对话）"
    state = caller["state"]
    rt = caller["rt"]
    if state.paused:
        return "协作已暂停（/bee pause）：恢复后才能派发"
    inherit_from = str(inherit_from or "").strip()
    if inherit_from and inherit_from not in state.agents:
        return f"继承源 {inherit_from} 不在协作名册中（只能继承本协作内的智能体）"
    rid, err = dispatch_agent(
        rt["config"], state, rt, role, str(id or ""), task_text,
        str(context or ""), str(model or ""), caller["agent_id"],
        inherit_from=inherit_from,
    )
    if rid is None:
        return err
    inherit_note = f"\n已继承 {inherit_from} 的完整上下文，将基于其进度继续。" if inherit_from else ""
    return (
        f"[协作智能体已派发] id={rid} role={role}（{_ROLE_LABELS.get(role)}）{inherit_note}\n"
        f"它在后台独立执行：完成时会通知你与 A；用 bee_message(to=\"{rid}\") 直接沟通，"
        f"bee_query(target=\"agent\", id=\"{rid}\") 查看进度。"
    )


def _tool_bee_message(to: str = "", text: str = "") -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    target = str(to or "").strip()
    if not target:
        return "to 不能为空：目标智能体 id 或 \"A\""
    if target == caller["agent_id"]:
        return "不能给自己发消息"
    state = caller["state"]
    ok, msg = send_dm(
        caller["rt"]["config"], state, caller["agent_id"], caller["role"],
        target, str(text or ""), caller["rt"],
    )
    return msg


def _tool_bee_post(text: str = "") -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    body = str(text or "").strip()
    if not body:
        return "发布内容不能为空"
    entry = board_post(caller["rt"]["config"], caller["state"], caller["agent_id"], caller["role"], body)
    return (
        f"[已发布到信息板] #{entry['seq']} · 已同步给 {entry['delivered']} 个活跃智能体；"
        f"A 会在下次被激活时看到。"
    )


def _report_timeout_secs(config) -> int:
    cfg = bee_cfg(config)
    return int(cfg.get("report_timeout") or 300)


def _tool_bee_report_user(question: str = "", options=None, context: str = "", escalation_id: str = "") -> str:
    """上报链路（异步优先）：
    - 指导/工作智能体：建单直达 A 裁决（awaiting_a），立即返回不阻塞；
    - 规划智能体 A：转呈用户裁决，本调用同步等待用户面板；答复存为 user_answered
      供 A 终裁（A 仍须用 bee_rule 送达上报者），超时不自动裁决、由 A 自行决定。"""
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    if caller["role"] not in (ROLE_COORDINATOR, ROLE_WORKER, "planner"):
        return "只有指导/工作智能体或 A 可以发起上报"
    state = caller["state"]
    config = caller["rt"]["config"]

    if caller["kind"] != "planner":
        # ---- 非 A：建单直达 A，立即返回 ----
        q = str(question or "").strip()
        ctx_text = str(context or "").strip()
        if not q:
            return "question 不能为空"
        if not ctx_text:
            return "context 不能为空：必须附上下文摘录，让裁决者不看协作过程也能裁决"
        opts = []
        for o in options or []:
            if isinstance(o, dict) and str(o.get("title") or "").strip():
                opts.append({"title": str(o["title"]).strip(), "description": str(o.get("description") or "").strip()})
        if not opts:
            return "options 至少需要一项（含 title）"
        with state.lock:
            esc = _new_escalation(state, caller["agent_id"], caller["role"], q, ctx_text, opts)
            esc["status"] = "awaiting_a"
            _save_state(config, state)
        wake_text = (
            f"收到上报待你裁决（{esc['id']} · 来自 {caller['agent_id']}（{_ROLE_LABELS.get(caller['role'], caller['role'])}））。\n"
            f"问题: {q}\n\n[上报者附的上下文摘录]\n{ctx_text}\n\n"
            f"你可以：用 bee_rule(escalation_id=\"{esc['id']}\", answer=...) 直接裁决并送达上报者；"
            f"或用 bee_report_user(escalation_id=\"{esc['id']}\") 转呈用户裁决（用户答复后仍需你 bee_rule 终裁送达）。"
        )
        _wake_a(state, caller["rt"], wake_text)
        return (
            f"上报已提交 A 裁决（{esc['id']}）。请结束本轮等待：裁决会以消息形式送达你，"
            f"届时按裁决内容继续（等待期间不必反复查询）。"
        )

    # ---- A：转呈用户裁决，同步等待用户面板 ----
    esc_id = str(escalation_id or "").strip()
    esc = None
    if esc_id:
        esc = state.escalations.get(esc_id)
        if esc is None:
            return f"裁决单不存在: {esc_id}（用 bee_query(target=\"escalations\") 查看）"
        if esc.get("status") not in ("awaiting_a", "open"):
            return f"裁决单 {esc_id} 状态为 {esc.get('status')}，不能再转呈用户"
        q = str(esc.get("question") or "")
        ctx_text = str(esc.get("context") or "")
        opts = list(esc.get("options") or [])
        reporter_desc = f"{esc.get('reporter')}（{_ROLE_LABELS.get(esc.get('reporter_role'), esc.get('reporter_role') or '')}）"
    else:
        q = str(question or "").strip()
        ctx_text = str(context or "").strip()
        if not q:
            return "question 不能为空（或传 escalation_id 转呈已有裁决单）"
        opts = []
        for o in options or []:
            if isinstance(o, dict) and str(o.get("title") or "").strip():
                opts.append({"title": str(o["title"]).strip(), "description": str(o.get("description") or "").strip()})
        if not opts:
            return "options 至少需要一项（含 title）"
        with state.lock:
            esc = _new_escalation(state, TARGET_A, "planner", q, ctx_text or "（A 直接上报，未附额外摘录）", opts)
            esc["status"] = "awaiting_a"
            _save_state(config, state)
        reporter_desc = "A（你自己）"
    app = caller["rt"].get("app")
    if app is None:
        return "当前环境无用户交互通道，无法转呈用户；请用 bee_rule 直接裁决。"
    from core import ui as ui_mod

    bridge = ui_mod.make_ask_bridge(app, None)
    display_q = (
        f"[协作上报 · {reporter_desc} · {esc['id']}]\n{q}\n\n[上下文摘录]\n{ctx_text}"
    )
    payload = {"question": display_q, "options": opts, "timeout": _report_timeout_secs(config)}
    try:
        result = bridge(payload)
    except Exception as exc:
        log.error("协作上报面板异常: %r", exc)
        result = None
    with state.lock:
        current = state.escalations.get(esc["id"]) or {}
    if current.get("status") == "void":
        return f"裁决单 {esc['id']} 已被作废（协作终止）。"
    if isinstance(result, dict):
        answer = str(result.get("answer") or "").strip()
        if answer:
            with state.lock:
                esc2 = state.escalations.get(esc["id"])
                if esc2 is not None and esc2.get("status") not in ("resolved", "void"):
                    esc2["status"] = "user_answered"
                    esc2["user_answer"] = answer
                    _save_state(config, state)
            idx = result.get("index")
            prefix = "用户选择了" if isinstance(idx, int) else "用户自行输入"
            return (
                f"[用户答复 · {esc['id']}] {prefix}: {answer}\n"
                f"请用 bee_rule(escalation_id=\"{esc['id']}\", answer=...) 结合用户意见终裁，裁决会送达上报者。"
            )
        if str(result.get("status") or "") == "cancelled":
            return f"用户面板被关闭未作答（{esc['id']} 仍在 awaiting_a）：请用 bee_rule 直接裁决，或稍后再次上报。"
    if result is CANCELLED or (not isinstance(result, dict) and result is not None and str(result) == str(CANCELLED)):
        return f"上报被打断（{esc['id']} 仍在 awaiting_a）：请用 bee_rule 直接裁决。"
    return (
        f"用户 {_report_timeout_secs(config)} 秒内未裁决（{esc['id']} 仍在 awaiting_a）。"
        f"请用 bee_rule 直接裁决，或用 bee_report_user 再次转呈。"
    )


def _tool_bee_rule(escalation_id: str = "", answer: str = "") -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    if caller["kind"] != "planner":
        return "只有 A 可以执行代裁"
    ans = str(answer or "").strip()
    if not ans:
        return "answer 不能为空：写清裁决结论与理由"
    ok, msg = resolve_escalation(
        caller["rt"]["config"], caller["state"], str(escalation_id or ""), ans, TARGET_A, caller["rt"],
    )
    return msg if not ok else f"[代裁完成 · {escalation_id}] {msg}"


def _tool_bee_query(target: str = "", id: str = "", rounds: int = 0) -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    state = caller["state"]
    config = caller["rt"]["config"]
    kind = str(target or "").strip().lower()
    if kind == "board":
        with state.lock:
            entries = list(state.board)
        if not entries:
            return "信息板暂无内容。"
        lines = [f"[信息板 · 共 {len(entries)} 条]"]
        for e in entries[-30:]:
            lines.append(f"#{e['seq']} · {e['author']} · {e['ts']}\n  {str(e['text'])[:400]}")
        if len(entries) > 30:
            lines.append(f"…（仅显示最近 30 条，完整 {len(entries)} 条在 state.json）")
        return "\n".join(lines)
    if kind == "agents":
        with state.lock:
            agents = list(state.agents.values())
        if not agents:
            return "名册为空（尚未派发任何智能体）。"
        lines = ["[协作智能体名册]"]
        for ent in agents:
            lines.append(
                f"  {ent['id']} · {_ROLE_LABELS.get(ent.get('role'), ent.get('role'))} · "
                f"{subagent_mod.status_label(str(ent.get('status') or ''))} · "
                f"{ent.get('rounds', 0)}轮 · parent={ent.get('parent_id') or 'A'} · model={ent.get('model') or '默认'}"
            )
        with state.lock:
            escs = [e for e in state.escalations.values() if e.get("status") in ("open", "awaiting_a", "user_answered")]
        if escs:
            lines.append("[未决裁决单] " + ", ".join(f"{e['id']}({e['status']})" for e in escs))
        lines.append(f"修正轮次累计: {state.correction_rounds}/{bee_cfg(config)['correction_rounds_cap']}")
        return "\n".join(lines)
    if kind == "agent":
        aid = str(id or "").strip()
        if not aid:
            return "查询单个智能体需要 id"
        ent = state.agents.get(aid)
        if ent is None:
            return f"智能体不存在: {aid}"
        session = caller["rt"].get("session")
        record = bee_load_record(config, session, aid)
        head = (
            f"[{aid} · {_ROLE_LABELS.get(ent.get('role'), ent.get('role'))} · "
            f"{subagent_mod.status_label(str(ent.get('status') or ''))} · {ent.get('rounds', 0)}轮]\n"
            f"任务: {str(ent.get('task') or '')[:200]}"
        )
        summary = str(ent.get("summary") or "")
        if summary:
            return f"{head}\n{summary}"
        if record is not None:
            blocks = subagent_mod._split_rounds(record.get("messages") or [])
            n = _int(rounds, 0) or 2
            picked = blocks[-n:]
            lines = [head]
            for block in picked:
                lines.append("---")
                lines.extend(subagent_mod._render_round_block(block) or ["  （空轮）"])
            return "\n".join(lines)[:6000]
        return f"{head}\n（无记录可读）"
    if kind == "escalations":
        with state.lock:
            escs = list(state.escalations.values())
        if not escs:
            return "暂无裁决单。"
        lines = ["[裁决单]"]
        for e in escs[-10:]:
            lines.append(
                f"  {e['id']} · {e.get('status')} · 来自 {e.get('reporter')} · {str(e.get('question') or '')[:120]}"
                + (f"\n    用户答复: {str(e.get('user_answer') or '')[:200]}" if e.get("status") == "user_answered" else "")
                + (f"\n    裁决({e.get('ruled_by')}): {str(e.get('answer') or '')[:200]}" if e.get("status") == "resolved" else "")
            )
        return "\n".join(lines)
    return "target 必须是 board/agents/agent/escalations 之一"


def _tool_bee_finish(report: str = "") -> str:
    caller = _caller()
    if caller is None:
        return "协作模式未激活或运行时未绑定"
    if caller["kind"] != "planner":
        return "只有 A 可以最终验收并结束协作"
    body = str(report or "").strip()
    if not body:
        return "report 不能为空：任务完成情况、各任务结果、验收结论、产物/信息板摘要、未决问题与风险"
    state = caller["state"]
    rt = caller["rt"]
    session = rt.get("session")
    # finish 必须一并取消存活线程：unregister_owner 后它们的 bee 工具全部失效，
    # 留着只会空转并产生永远无法排水的唤醒噪音（drain_inbox_a 以 active 为门）
    shutdown_collaboration(rt["config"], state, reason="finish", cancel_agents=True)
    if session is not None:
        try:
            session.add_message(
                "assistant",
                f"[协作模式验收汇报]\n{body}",
                type="bee_report",
            )
        except Exception as exc:
            log.warn("协作汇报写入会话失败: %r", exc)
    return (
        "[协作模式已结束] 汇报已写入会话，协作工具已注销，模式已退出。\n"
        "请把上述汇报原样转达给用户作为本回合的最终答复。"
    )


# ---------------------------------------------------------------------------
# 生命周期：on/pause/continue/cancel/recover/shutdown


def activate(config, session) -> Tuple[bool, str]:
    st = get_or_create_state(session)
    with st.lock:
        if st.active:
            return False, "协作模式已在进行中"
        st.active = True
        st.paused = False
        _save_state(config, st)
    register_tools()
    log.info("协作模式已激活: %s", st.key())
    return True, ""


def deactivate(config, state: BeeState) -> None:
    """退出协作：清全部状态（名册/信息板/裁决单/收件箱/修正计数），重开是一轮干净协作。
    落盘目录与智能体记录保留供追溯，只重置内存态与 state.json"""
    with state.lock:
        state.active = False
        state.paused = False
        state.board = []
        state.board_seq = 0
        state.agents = {}
        state.escalations = {}
        state.esc_seq = 0
        state.inbox_a = []
        state.a_board_cursor = 0
        state.correction_rounds = 0
        state.correction_notified = False
        _save_state(config, state)
    register.unregister_owner(BEE_OWNER)
    log.info("协作模式已退出: %s", state.key())


def set_paused(config, session, paused: bool) -> Tuple[bool, str]:
    st = get_state(session)
    if st is None or not st.active:
        return False, "协作模式未激活"
    with st.lock:
        st.paused = bool(paused)
        _save_state(config, st)
    return True, ""


def bee_tasks(state: BeeState) -> List[dict]:
    with _TASKS_LOCK:
        return [t for k, t in _TASKS.items() if k.startswith(state.key() + ":")]


def cancel_agent(state: BeeState, agent_id: str) -> bool:
    key = _task_key(state, agent_id)
    with _TASKS_LOCK:
        task = _TASKS.get(key)
    if task is None:
        return False
    task["cancel"].set()
    llm = (task.get("runtime") or {}).get("llm")
    if llm is not None:
        llm.cancel()
    return True


def shutdown_collaboration(config, state: BeeState, reason: str = "cancel", cancel_agents: bool = True) -> int:
    """终止协作：取消全部存活智能体（线程自行收尾落盘）、裁决单作废、退出模式。
    cancel_agents 为 False 的路径已废弃：注销工具后存活线程的通信链全断，
    保留它只会让残余生者持续产生幽灵唤醒。返回取消数量"""
    count = 0
    if cancel_agents:
        expire_escalations(config, state)
        for task in bee_tasks(state):
            if not task["done"].is_set():
                task["cancel"].set()
                llm = (task.get("runtime") or {}).get("llm")
                if llm is not None:
                    llm.cancel()
                count += 1
        deadline = time.monotonic() + 3.0
        for task in bee_tasks(state):
            thread = task.get("thread")
            if thread is not None and thread.is_alive():
                thread.join(max(0.0, deadline - time.monotonic()))
    deactivate(config, state)
    log.info("协作已终止(%s): 取消 %d 个智能体", reason, count)
    return count


def status_text(config, session) -> str:
    st = get_state(session)
    if st is None or not st.active:
        return "协作模式未激活（/bee on 开启）。"
    cfg = bee_cfg(config)
    with st.lock:
        agents = list(st.agents.values())
        escs = [e for e in st.escalations.values() if e.get("status") in ("open", "awaiting_a", "user_answered")]
        board_n = len(st.board)
        corr = st.correction_rounds
        paused = st.paused
    lines = [
        f"[协作模式 {'已暂停' if paused else '进行中'}] 智能体 {len(agents)}/{cfg['max_agents']} · "
        f"信息板 {board_n} 条 · 未决裁决 {len(escs)} · 修正轮次 {corr}/{cfg['correction_rounds_cap']}"
    ]
    for ent in agents:
        lines.append(
            f"  {ent.get('id')} · {_ROLE_LABELS.get(str(ent.get('role') or ''), str(ent.get('role') or ''))} · "
            f"{subagent_mod.status_label(str(ent.get('status') or ''))} · {ent.get('rounds', 0)}轮 · "
            f"parent={ent.get('parent_id') or 'A'}"
        )
    return "\n".join(lines)


def recover(config, session, app=None, runner=None, confirm_bridge=None, mode_bridge=None) -> int:
    """崩溃恢复：state.json 激活态 → 重建状态并续跑存活智能体。返回重启的线程数"""
    project_id = str(getattr(session, "project_id", "") or "_default")
    session_id = str(getattr(session, "session_id", "") or "_default")
    key = f"{project_id}:{session_id}"
    with _STATES_LOCK:
        existing = _STATES.get(key)
    if existing is not None and existing.active:
        with existing.lock:
            if not existing.detached:
                return 0
            register_tools()
            slots = getattr(app, "subagent_stream", None)
            if isinstance(slots, dict):
                slots.update(existing.streams)
            existing.streams = {}
            existing.detached = False
            return sum(not t["done"].is_set() for t in bee_tasks(existing))
    data = load_state_file(config, project_id, session_id)
    if not data or not data.get("active"):
        return 0
    st = BeeState.from_dict(project_id, session_id, data)
    with _STATES_LOCK:
        _STATES[key] = st
    register_tools()
    restarted = 0
    rt = {
        "llm": None,
        "config": config,
        "io": None,
        "app": app,
        "session": session,
        "runner": runner,
        "origin_turn_id": None,
        "confirm_bridge": confirm_bridge,
        "mode_bridge": mode_bridge,
    }
    with st.lock:
        agents = list(st.agents.values())
    for ent in agents:
        if str(ent.get("status") or "") not in ("queued", "running", "paused"):
            continue
        record = bee_load_record(config, session, str(ent["id"]))
        if record is None or not (record.get("messages") or []):
            ent["status"] = "error"
            continue
        import copy as _copy

        messages = _copy.deepcopy(record["messages"])
        role = str(ent.get("role") or ROLE_WORKER)
        rid, err = dispatch_agent(
            config, st, rt, role, "", str(ent.get("task") or ""), "",
            str(ent.get("model") or ""), str(ent.get("parent_id") or ""),
            resume_messages=messages, resume_record_id=str(ent["id"]),
        )
        if rid is not None:
            restarted += 1
        else:
            log.warn("协作智能体 #%s 恢复失败: %s", ent.get("id"), err)
            ent["status"] = "error"
    with st.lock:
        pending_a = [e for e in st.escalations.values() if e.get("status") in ("awaiting_a", "user_answered")]
        _save_state(config, st)
    if pending_a and runner is not None:
        esc = pending_a[0]
        hint = "（用户已答复，请结合用户意见 bee_rule 终裁）" if esc.get("status") == "user_answered" else ""
        _wake_a(st, {"runner": runner},
                f"（恢复）有待你裁决的上报 {esc['id']}{hint}：{str(esc.get('question') or '')[:150]}")
    log.info("协作恢复: %s · 重启 %d 个智能体 · 待决裁决 %d", key, restarted, len(pending_a))
    return restarted


def shutdown_all(timeout: float = 3.0) -> None:
    """应用退出：取消全部协作智能体线程（状态已持久化，重启可恢复；不退模式）"""
    with _TASKS_LOCK:
        tasks = list(_TASKS.values())
    for task in tasks:
        if task["done"].is_set() or task["cancel"].is_set():
            continue
        task["resume_on_restart"] = True
        task["cancel"].set()
        llm = (task.get("runtime") or {}).get("llm")
        if llm is not None:
            llm.cancel()
    deadline = time.monotonic() + max(0.0, timeout)
    for task in tasks:
        thread = task.get("thread")
        if thread is not None and thread.is_alive():
            thread.join(max(0.0, deadline - time.monotonic()))


def planner_tool_filter(name: str) -> bool:
    """协作激活时 A 的工具面：剔除普通子代理派发族与工作流（单一编排通道）"""
    return name not in ("task", "wait_subagent", "cancel_subagent", "workflow")


# ---------------------------------------------------------------------------
# 工具注册


def register_tools() -> bool:
    register.register(
        name="bee_dispatch",
        owner=BEE_OWNER,
        description=(
            "Dispatch a collaboration agent. role: coordinator (planner only), worker or reviewer. "
            "The task prompt must be self-contained: the dispatched agent cannot see this conversation, "
            "so include goal, constraints, acceptance criteria and context it needs. "
            "inherit_from lets a new agent adopt the full working context of a terminated agent "
            "(e.g. after fatal credential errors) and continue its progress — useful when you need "
            "a different model or role to take over"
        ),
        usage="bee_dispatch <role> <task> [id] [context] [model] [inherit_from]",
        schema={
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": list(DISPATCHABLE_ROLES),
                         "description": "coordinator/worker/reviewer"},
                "id": {"type": "string", "description": "Optional custom id (letters/digits/-/_); auto number when omitted"},
                "task": {"type": "string", "description": "Self-contained task package: goal, scope, acceptance criteria"},
                "context": {"type": "string", "description": "Background, constraints, dependencies the agent must know"},
                "model": {"type": "string", "description": "Optional model override; empty follows role config or active model"},
                "inherit_from": {"type": "string",
                                 "description": "Optional id of a terminated agent whose full context the new agent inherits; "
                                                "the source must be in a terminal status (done/error/interrupted), not running"},
            },
            "required": ["role", "task"],
        },
    )(_tool_bee_dispatch)
    register.register(
        name="bee_message",
        owner=BEE_OWNER,
        description=(
            "Send a direct message to a collaboration agent by id, or to \"A\" for the planner. "
            "Asynchronous: the receiver gets it at its next round boundary. Messaging a finished "
            "worker/resumable agent makes it resume with your message as rework instructions"
        ),
        usage="bee_message <to> <text>",
        schema={
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Target agent id or \"A\""},
                "text": {"type": "string", "description": "Message content"},
            },
            "required": ["to", "text"],
        },
    )(_tool_bee_message)
    register.register(
        name="bee_post",
        owner=BEE_OWNER,
        description=(
            "Publish content to the public board: visible to ALL collaboration agents including A. "
            "This is the only way to make content public; direct messages stay private"
        ),
        usage="bee_post <text>",
        schema={
            "type": "object",
            "properties": {"text": {"type": "string", "description": "Content to publish on the board"}},
            "required": ["text"],
        },
    )(_tool_bee_post)
    register.register(
        name="bee_report_user",
        owner=BEE_OWNER,
        description=(
            "Escalate a question or route-selection decision. For non-planner agents the escalation "
            "goes to planner A first (asynchronous: returns immediately, ruling arrives as a message). "
            "A may adjudicate directly with bee_rule, or call this tool with escalation_id to present "
            "it to the user; the user's answer is stored and A still finalizes with bee_rule"
        ),
        usage="bee_report_user <question> <options> <context> | bee_report_user <escalation_id>",
        schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question, one sentence"},
                "options": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "description": {"type": "string"},
                        },
                        "required": ["title"],
                    },
                    "description": "Candidate options, 2-4 recommended",
                },
                "context": {"type": "string", "description": "REQUIRED context excerpt for the adjudicator to decide"},
                "escalation_id": {"type": "string", "description": "Planner A only: escalate an existing ruling ticket (like e1) to the user"},
            },
            "required": [],
        },
    )(_tool_bee_report_user)
    register.register(
        name="bee_rule",
        owner=BEE_OWNER,
        description=(
            "Planner A only: adjudicate an escalation ticket (awaiting_a or user_answered). The ruling "
            "is delivered to the reporting agent as a message; if the user already answered, their "
            "answer is included"
        ),
        usage="bee_rule <escalation_id> <answer>",
        schema={
            "type": "object",
            "properties": {
                "escalation_id": {"type": "string", "description": "Escalation id like e1"},
                "answer": {"type": "string", "description": "Ruling with rationale"},
            },
            "required": ["escalation_id", "answer"],
        },
    )(_tool_bee_rule)
    register.register(
        name="bee_query",
        owner=BEE_OWNER,
        description=(
            "Inspect collaboration state: target=board (public board), agents (roster and status), "
            "agent (one agent with id, latest rounds), escalations (rulings)"
        ),
        usage="bee_query <target> [id] [rounds]",
        schema={
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": ["board", "agents", "agent", "escalations"]},
                "id": {"type": "string", "description": "Agent id when target=agent"},
                "rounds": {"type": "integer", "description": "Rounds to show when target=agent (default 2)"},
            },
            "required": ["target"],
        },
    )(_tool_bee_query)
    register.register(
        name="bee_finish",
        owner=BEE_OWNER,
        description=(
            "Planner A only: final acceptance passed — write the completion report and exit "
            "collaboration mode. Any agents still running are cancelled. Report must cover: "
            "task completion, per-task results, acceptance "
            "conclusions, artifacts/board summary, open issues and risks"
        ),
        usage="bee_finish <report>",
        schema={
            "type": "object",
            "properties": {"report": {"type": "string", "description": "Final report to the user"}},
            "required": ["report"],
        },
    )(_tool_bee_finish)
    log.info("协作工具已注册")
    return True
