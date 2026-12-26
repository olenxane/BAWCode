"""remote-control —— 浏览器远程查看与控制 BAWCode 终端。

装载时（或 /plugin reload）在后台线程启动一个 HTTP 服务：
  - 启动时生成七天有效期的唯一密钥，持久化在 ctx.storage_dir()/key.json
    （未过期跨重启复用，链接稳定；过期或 /remote revoke 时重新生成）
  - 链接形如 http://<局域网IP>:<端口>/?key=<密钥>，session_start 时经 notify
    展示一次；/remote 随时可查
浏览器打开页面进入远程控制页（web/index.html，SSE 实时事件流 + 快照拉取）：
  - 进入方式：链接带密钥直进；无密钥直接访问先到登录页，密码校验通过后进入
  - 实时观看：流式输出增量（含思考链）、工具活动、计划/步骤、回合状态
  - 远程控制：代发消息（与 TUI 同口径：空闲提交新回合；回合进行中按客户端 mode
    inject 插话并入本回合 / queue 排队为新回合）、停止按钮、
    工具确认与询问远程代答（tool_confirm / ui_request 扩展点：有浏览器在线时把确认请求
    或 ask_user 询问推给浏览器，confirm_timeout 内未响应则交回终端面板）
  - 会话管理：历史会话列表/切换/删除、新建/清空/重命名（busy 时拒绝，
    与主循环 /new /clear /resume 同规则）
  - 运行控制：切换模型、访问模式（confirm/edit/auto/full）、工作流、回合快照回滚
    （/undo）、清空回收站、查余额
  - 信息面板：计划与步骤、工具/子代理/技能/MCP/插件清单
  - 远程斜杠命令：/api/command 执行非交互命令（/settings /resume /refine /run
    /exit 等需终端交互或同步跑回合的命令被拦截；输出取命令写入会话的反馈文本）
安全模型：面向受信局域网（无 TLS）。两种进入方式：
  - 链接密钥：http://<局域网IP>:<端口>/?key=<密钥> 打开即进入；?token= 也接受密钥或登录 token
  - 密码登录：无密钥直接访问走登录页，密码取配置 login_password（留空即关闭密码登录），
    成功后下发 HttpOnly cookie（值 = 过期时间戳.HMAC-SHA256(密码+链接密钥)：
    无服务端会话表，reload 后登录态不丢；改密码或 /remote revoke 即令旧登录失效）
所有端点由链接密钥或登录 cookie 之一放行（hmac.compare_digest），页面本身静态放行；
密码连续错误 LOGIN_MAX_FAILS 次后短暂锁定。

多实例协调（multi_instance，默认开启）：同一台电脑上的全部 BAWCode 实例共用一个入口。
首个实例拉起独立进程 hub.py 作协调中心（监听 port/bind），各实例改在回环地址动态端口
服务并向协调中心注册、心跳；协调中心聚合各实例事件、转发 /api/i/<id>/... 请求，
在线实例全部退出后自退出。统一密钥由全部实例共用（协调中心首次启动继承拉起方密钥，
之后各实例向其看齐）。协调中心对实例的访问与心跳不计入浏览器在线：是否有真实浏览器
由协调中心经 /internal/presence 回推。multi_instance=false 时回到单实例直连。

私有配置（config.plugins_config["remote-control"]，均可缺省）：
  {"enabled": true, "port": 8399, "bind": "0.0.0.0",
   "remote_confirm": true, "confirm_timeout": 90, "max_history": 80,
   "login_password": "", "multi_instance": true, "instance_name": "",
   "hub_dir": "", "hub_idle_timeout": 60}
  （remote_confirm / confirm_timeout 同时管辖工具确认与 ask_user 询问的远程代答；
   hub_dir 为协调中心状态目录，默认 ~/.bawcode/remote-hub，环境变量
   BAWCODE_REMOTE_HUB_DIR 可覆盖；instance_name 留空取工作目录名）

依赖的宿主扩展（若宿主较旧则相应能力降级，插件仍可装载）：
  hooks 事件 ui_request（询问面板代答）/ stream_delta / turn_status（collect）；
  plugins.runtime() 只读运行时载体；ctx.register_teardown 卸载回调。
"""

from bawcode_sdk import PluginContext
import base64
import copy
import difflib
import functools
import hashlib
import hmac
import html
import importlib.util
import json
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List, Optional, Tuple
from urllib.parse import urlparse, parse_qs

try:
    from . import hub as hubmod
except ImportError:  # 入口被当独立文件加载（无包上下文）时按路径装载同目录模块
    _hub_spec = importlib.util.spec_from_file_location(
        "bawcode_remote_hub", str(Path(__file__).resolve().with_name("hub.py")))
    if _hub_spec is None or _hub_spec.loader is None:
        raise
    hubmod = importlib.util.module_from_spec(_hub_spec)
    sys.modules[_hub_spec.name] = hubmod
    _hub_spec.loader.exec_module(hubmod)

try:  # 语法高亮 / diff：与 TUI（core/render.py）同源 pygments，缺失时降级为纯文本
    from pygments import highlight as _pyg_highlight
    from pygments.formatters import HtmlFormatter as _PygHtmlFormatter
    from pygments.lexers import get_lexer_for_filename as _pyg_lexer_for_filename
    from pygments.util import ClassNotFound as _PygClassNotFound

    HAS_PYGMENTS = True
except ImportError:
    HAS_PYGMENTS = False

KEY_VALID_DAYS = 7
LOGIN_TTL = KEY_VALID_DAYS * 24 * 3600  # 秒；登录 cookie 有效期（与链接密钥同期）
LOGIN_COOKIE = "rc_session"  # 登录态 cookie 名
LOGIN_MAX_FAILS = 5          # 连续密码错误次数上限，达到即短暂锁定
LOGIN_BLOCK_SECONDS = 60     # 触发上限后的锁定时长（秒）
SSE_HEARTBEAT = 10  # 秒；顺带用于探测死连接与退出检查
CLIENT_TTL = 60  # 秒；窗口内有鉴权请求即视为浏览器在线（刷新/休眠会断 SSE，页面轮询仍在）
HUB_HEARTBEAT = 5  # 秒；向协调中心心跳并回读浏览器在线情况
HUB_PRESENCE_TTL = 30  # 秒；协调中心的在线回推超过此时长未刷新即视为无浏览器（协调中心失联时交回终端）
_SECRET_KEY_RE = re.compile(r"(?i)(api_key|password|secret|(?:^|_)token$)")


def _is_secret_key(key: str) -> bool:
    """配置项是否属于密钥类，网页端只回传是否已设置"""
    return bool(_SECRET_KEY_RE.search(str(key or "")))


# ---- 渲染辅助：与 TUI core/render.py 对齐的工具分类 / pygments 高亮 / diff ----
# 分类口径与 TUI 的 _tool_display_meta 保持一致；插件不依赖宿主内部实现，逻辑在此独立实现
# 高亮风格与 TUI 有意不同：页面是浅色清新风，深色 monokai 卡片上 #F8F8F2 预设色文字对比弱、
# 用户反馈「默认白色难以分辨」；网页端改用浅底深字的 xcode 风格（全 token 对比度 ≥5:1）
_HL_STYLE = "xcode"            # pygments 高亮风格（网页端浅色，独立于 TUI 的 monokai）
_HL_BG = "#ffffff"             # 高亮卡片底色，须与 _HL_STYLE 背景一致
_HL_FG = "#333333"             # 无词法着色部分的文字色
_HL_CLASS = "hl"               # 词法样式作用域类名
_TOOL_CMD = {"execute_command", "run_program"}
_TOOL_WRITE = {"write"}
_TOOL_EDIT = {"edit_file"}
_TOOL_READ = {"read"}
_PLAN_TOOLS = {"write_plan", "update_plan", "generate_steps", "update_step_status"}
_WRITE_MAX_LINES = 500         # 写入高亮行数上限，防大文件拖垮网页
_READ_MAX_LINES = 500          # 读取高亮行数上限（结果带行号前缀时按行剥离再高亮）
_DIFF_MAX_LINES = 600          # 单处 diff 行数上限
_TOOL_OUT_PREVIEW = 2000       # 工具输出实时预览字符上限（完整输出随回合结束的快照下发）

def _as_text(value) -> str:
    """工具参数取值转文本：数组形态 content 优先取文本部分"""
    if isinstance(value, list):
        return "\n".join(str(p.get("text") or "") for p in value
                         if isinstance(p, dict) and p.get("type") == "text")
    if isinstance(value, str):
        return value
    return "" if value is None else str(value)

def _esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def _shortcut_text(value) -> str:
    """绑定值 → 网页文本：多绑定列表按 ' / ' 连接"""
    if isinstance(value, (list, tuple)):
        return " / ".join(str(x).lower() for x in value if x not in (None, ""))
    return str(value or "").lower()


def _shortcut_binding(value):
    """网页文本 → 绑定值：多键（' / ' 或 ',' 分隔）保留列表形态"""
    parts = [p.strip().lower() for p in re.split(r"[/,]", str(value or "")) if p.strip()]
    if not parts:
        return ""
    return parts if len(parts) > 1 else parts[0]

def _lexer_for(filename: str):
    if not HAS_PYGMENTS or not filename:
        return None
    try:
        return _pyg_lexer_for_filename(filename)
    except _PygClassNotFound:
        return None
    except Exception:
        return None

@functools.lru_cache(maxsize=32)
def _hl_lines(filename: str, code: str) -> Tuple[str, ...]:
    """代码 → 逐行 HTML（monokai 词法着色）；无 pygments 或行数错位时降级为转义纯文本"""
    want = (code or "").splitlines() or [""]
    lexer = _lexer_for(filename)
    if lexer is None:
        return tuple(_esc(line) for line in want)
    try:
        text = _pyg_highlight(code, lexer, _PygHtmlFormatter(nowrap=True, style=_HL_STYLE))
    except Exception:
        return tuple(_esc(line) for line in want)
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) != len(want):
        return tuple(_esc(line) for line in want)
    return tuple(lines)

@functools.lru_cache(maxsize=1)
def _hl_css() -> str:
    """词法样式表，限定在 .hl 作用域；随 /api/hlcss 下发一次"""
    base = f".{_HL_CLASS}{{background:{_HL_BG};color:{_HL_FG}}}"
    if not HAS_PYGMENTS:
        return base
    try:
        raw = _PygHtmlFormatter(style=_HL_STYLE).get_style_defs(f".{_HL_CLASS}")
    except Exception:
        return base
    # 只保留 .hl 作用域内的规则；pygments 顺带的 pre/linenos 全局规则会污染页面样式，丢弃
    keep = []
    for line in raw.splitlines():
        s = line.strip()
        if not s or not s.startswith(f".{_HL_CLASS}"):
            continue
        # 顶格 .hl{background:...} 已由 base 统一接管，跳过避免重复
        if s.startswith(f".{_HL_CLASS}{{") or s.startswith(f".{_HL_CLASS} {{"):
            continue
        keep.append(line)
    return base + "\n" + "\n".join(keep)

@functools.lru_cache(maxsize=16)
def _diff_items(filename: str, old: str, new: str) -> List[dict]:
    """old→new 差分 → [{t, html}]；t 为 ' ' / '-' / '+'，与 TUI _diff_wrapped 同算法"""
    old_l = old.splitlines() if old else []
    new_l = new.splitlines() if new else []
    old_hl = list(_hl_lines(filename, old)) if old else []
    new_hl = list(_hl_lines(filename, new)) if new else []
    if len(old_hl) != len(old_l):
        old_hl = [_esc(x) for x in old_l]
    if len(new_hl) != len(new_l):
        new_hl = [_esc(x) for x in new_l]
    out: List[dict] = []

    def emit(t: str, hl: List[str], idx: int) -> None:
        out.append({"t": t, "html": hl[idx] if 0 <= idx < len(hl) else ""})

    sm = difflib.SequenceMatcher(a=old_l, b=new_l, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i1, i2):
                emit(" ", new_hl, j1 + (k - i1))
        elif tag == "delete":
            for k in range(i1, i2):
                emit("-", old_hl, k)
        elif tag == "insert":
            for k in range(j1, j2):
                emit("+", new_hl, k)
        elif tag == "replace":
            for k in range(i1, i2):
                emit("-", old_hl, k)
            for k in range(j1, j2):
                emit("+", new_hl, k)
    return out

def _tool_render(name: str, args: dict, content: str, failed: bool) -> Optional[dict]:
    """命令/写入/编辑/读取类工具 → 网页渲染载荷；不适用返回 None（保持通用卡片）"""
    args = args if isinstance(args, dict) else {}
    if name in _TOOL_CMD:
        if name == "execute_command":
            command = _as_text(args.get("command"))
        else:  # run_program
            prog = str(args.get("program") or "")
            extra = " ".join(str(a) for a in (args.get("args") or []))
            command = (prog + " " + extra).strip()
        return {"kind": "cmd", "command": command, "output": str(content or "")}
    if name in _TOOL_WRITE and not failed:
        body = args.get("content")
        body = body if isinstance(body, str) else _as_text(body)
        path = str(args.get("file_path") or "")
        lines = body.splitlines()
        head = "\n".join(lines[:_WRITE_MAX_LINES])
        return {
            "kind": "write",
            "path": path,
            "html": "\n".join(_hl_lines(path, head)),
            "truncated": len(lines) > _WRITE_MAX_LINES,
        }
    if name in _TOOL_EDIT and not failed:
        raw: List[Tuple[str, str]] = []
        if isinstance(args.get("edits"), list):  # multi_edit 合并入 edit_file 前的旧载荷形态，兼容存量会话
            for e in args["edits"]:
                if isinstance(e, dict):
                    raw.append((str(e.get("old_str") or ""), str(e.get("new_str") or "")))
        else:
            raw.append((str(args.get("old_str") or ""), str(args.get("new_str") or "")))
        if not raw:
            return None
        path = str(args.get("file_path") or "")
        items = []
        for old, new in raw:
            lines = _diff_items(path, old, new)
            items.append({"lines": lines[:_DIFF_MAX_LINES], "truncated": len(lines) > _DIFF_MAX_LINES})
        return {"kind": "edit", "path": path, "items": items}
    if name in _TOOL_READ and not failed:
        path = str(args.get("file_path") or "")
        text = str(content or "")
        # read 结果形如 "[第 a-b 行 / 共 N 行]\n  100| 代码…"：剥离页眉与行号前缀后按文件语法高亮，
        # 行号作为独立列回显（与 TUI 行号+分隔线样式对齐）；图片等无页眉结果保持纯文本
        m = re.match(r"^\[第 (\d+)-(\d+) 行 / 共 \d+ 行\]\n?", text)
        if not m:
            return None
        start = int(m.group(1))
        body = text[m.end():]
        src_lines, numbers = [], []
        for ln in body.splitlines()[:_READ_MAX_LINES]:
            pm = re.match(r"^\s*(\d+)\| ?(.*)$", ln)
            if pm:
                numbers.append(int(pm.group(1)))
                src_lines.append(pm.group(2))
            else:
                numbers.append(None)
                src_lines.append(ln)
        hl = _hl_lines(path, "\n".join(src_lines))
        rows = [
            {"n": no if no is not None else (start + i), "html": h}
            for i, (no, h) in enumerate(zip(numbers, hl))
        ]
        return {"kind": "read", "path": path, "rows": rows,
                "truncated": len(body.splitlines()) > _READ_MAX_LINES}
    return None

def _plan_render(tool_name: str, content: str) -> Optional[dict]:
    """计划四件套工具结果（JSON 快照）→ 时间线渲染载荷；解析失败返回 None"""
    if tool_name not in _PLAN_TOOLS:
        return None
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, ValueError):
        return None
    if tool_name in ("write_plan", "update_plan") and isinstance(data, dict):
        return {
            "kind": "plan",
            "status": str(data.get("status") or ""),
            "title": str(data.get("title") or ""),
            "content": str(data.get("content") or ""),
        }
    if tool_name == "generate_steps" and isinstance(data, list) and all(isinstance(s, dict) for s in data):
        return {
            "kind": "steps",
            "steps": [
                {
                    "id": s.get("id"),
                    "title": str(s.get("title") or ""),
                    "status": str(s.get("status") or "pending"),
                    "detail": str(s.get("detail") or ""),
                }
                for s in data
            ],
        }
    if tool_name == "update_step_status" and isinstance(data, dict):
        return {
            "kind": "step_update",
            "id": data.get("id"),
            "status": str(data.get("status") or ""),
            "detail": str(data.get("detail") or ""),
            "title": str(data.get("title") or ""),
        }
    return None


class _Server(ThreadingHTTPServer):
    """监听全部网卡的服务端：SO_REUSEADDR 便于重启，daemon 线程便于 SSE 长连接下卸载"""

    # Windows 的 SO_REUSEADDR 语义等同 Linux SO_REUSEPORT：同端口双绑不报错、
    # 请求随机路由到任一实例，鉴权 key 各归各导致"有效 key 被判过期"的幽灵 403。
    # Windows 关闭复用使端口冲突显式失败走端口递增；Linux 保留复用便于重启
    allow_reuse_address = sys.platform != "win32"  # 需在 server_bind 前生效，故写在类属性上
    daemon_threads = True

    def __init__(self, addr, handler, log):  # 类在模块级，logger 由 setup 显式注入
        self._log = log
        super().__init__(addr, handler)

    def handle_error(self, request, client_address):
        """客户端中途断开（刷新/关页/网络抖动）属常态：不向 stderr 打 traceback 污染 TUI"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            self._log.debug("http 客户端断开: %r", exc)
            return
        self._log.error("http 处理异常: %r", exc)


class _State:
    """单个插件实例的运行态（reload 后随新模块重建，线程经 teardown 停止）"""

    def __init__(self):
        self.lock = threading.RLock()
        self.clients = set()      # {{"q": Queue, "epoch": int}}
        self.confirms = []        # 待远程确认：{id, name, arguments, event, response}
        self.asks = []            # 待远程回答的询问：{id, question, options, event, response}
        self.busy = False         # hook 观察的回合忙标志（与 runner.busy 合并取真）
        self.status = ""
        self.phase = ""
        self.link_shown = False
        self.key_data = {}        # {"key", "created_at", "expires_at"}
        self.key_epoch = 0        # revoke 时 +1，踢掉旧密钥建立的 SSE 连接
        self.last_client_seen = 0.0  # 最近一次通过鉴权的请求时刻（浏览器在线判定，见 CLIENT_TTL）
        self.login_fails = []     # 近期密码错误时刻（达 LOGIN_MAX_FAILS 即短暂锁定）
        self.login_block_until = 0.0  # 密码登录锁定截止时刻（time.monotonic 口径）
        self.shutdown_flag = threading.Event()
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.hub_clients = set()
        self.hub: Optional[dict] = None
        self.hub_online = False
        self.hub_viewers = 0
        self.hub_browsers = 0
        self.hub_presence_at = 0.0
        self.hb_stop = threading.Event()
        self.hb_thread: Optional[threading.Thread] = None
        self.instance_id = f"p{os.getpid()}"


_BEE_ROLE_ORDER = {"coordinator": 0, "worker": 1, "reviewer": 2}
_BEE_RUNNING = ("queued", "running")
_BEE_FAILED = ("error", "interrupted", "cancelled", "max_rounds")
_BEE_ESC_OPEN = ("open", "awaiting_a", "user_answered")


def _bee_depth_of(ent: dict, agents_map: dict) -> int:
    depth = 0
    cur = str(ent.get("parent_id") or "")
    guard = 32
    while cur in agents_map and guard > 0:
        depth += 1
        cur = str((agents_map.get(cur) or {}).get("parent_id") or "")
        guard -= 1
    return depth


def _bee_order_agents(agents_map: dict) -> list:
    items = {}
    for aid, ent in (agents_map or {}).items():
        item = dict(ent)
        item["id"] = str(item.get("id") or aid)
        item["parent_id"] = str(item.get("parent_id") or "A")
        item["depth"] = _bee_depth_of(item, agents_map)
        items[item["id"]] = item

    children = {}
    roots = []
    for item in items.values():
        parent = item["parent_id"]
        if parent in items and parent != item["id"]:
            children.setdefault(parent, []).append(item)
        else:
            roots.append(item)

    def sibling_key(item):
        return (
            _BEE_ROLE_ORDER.get(str(item.get("role") or ""), 3),
            str(item.get("created_at") or ""),
            item["id"],
        )

    ordered = []
    seen = set()

    def visit(item):
        if item["id"] in seen:
            return
        seen.add(item["id"])
        ordered.append(item)
        for child in sorted(children.get(item["id"], []), key=sibling_key):
            visit(child)

    for root in sorted(roots, key=sibling_key):
        visit(root)
    for item in sorted(items.values(), key=sibling_key):
        visit(item)
    return ordered


def _bee_live_for(streams, agent_id: str):
    if not isinstance(streams, dict):
        return None
    slot = streams.get(str(agent_id or ""))
    if not isinstance(slot, dict):
        return None
    text = str(slot.get("text") or "")
    tools = [str(t) for t in (slot.get("tools") or [])]
    return {
        "phase": str(slot.get("phase") or ""),
        "text_tail": text[-1200:],
        "tools": tools[-4:],
    }


def _bee_counts(agents: list, escalations: list, board: list, messages: list) -> dict:
    return {
        "agents": len(agents),
        "running": sum(1 for a in agents if str(a.get("status") or "") in _BEE_RUNNING),
        "done": sum(1 for a in agents if str(a.get("status") or "") == "done"),
        "failed": sum(1 for a in agents if str(a.get("status") or "") in _BEE_FAILED),
        "open_escalations": sum(1 for x in escalations if x.get("open")),
        "board": len(board),
        "messages": len(messages),
    }


def _bee_summary(snap: dict) -> dict:
    agents = list((snap.get("agents") or {}).values())
    esc_open = 0
    for esc in (snap.get("escalations") or {}).values():
        if str(esc.get("status") or "") in _BEE_ESC_OPEN:
            esc_open += 1
    return {
        "active": bool(snap.get("active")),
        "paused": bool(snap.get("paused")),
        "agents": len(agents),
        "running": sum(1 for a in agents if str(a.get("status") or "") in _BEE_RUNNING),
        "done": sum(1 for a in agents if str(a.get("status") or "") == "done"),
        "failed": sum(1 for a in agents if str(a.get("status") or "") in _BEE_FAILED),
        "escalations": esc_open,
        "board": len(snap.get("board") or []),
        "messages": len(snap.get("messages") or []),
        "rounds_sum": sum(int(a.get("rounds") or 0) for a in agents),
        "correction_rounds": int(snap.get("correction_rounds") or 0),
    }


def setup(ctx: PluginContext):
    st = _State()

    # ---- 配置 ----
    port = int(ctx.settings.get("port") or 8399)
    bind = str(ctx.settings.get("bind") or "0.0.0.0")
    remote_confirm = bool(ctx.settings.get("remote_confirm", True))
    confirm_timeout = float(ctx.settings.get("confirm_timeout") or 90)
    max_history = int(ctx.settings.get("max_history") or 80)
    upload_max_bytes = int(ctx.settings.get("upload_max_bytes") or 10 * 1024 * 1024)
    multi_instance = bool(ctx.settings.get("multi_instance", True))
    hub_dir = Path(str(ctx.settings.get("hub_dir") or hubmod.default_dir()))
    hub_idle = int(ctx.settings.get("hub_idle_timeout") or 60)
    _JSON_BODY_MAX = 16 * 1024 * 1024  # JSON 请求体上限：防异常/恶意超大 Content-Length 全量读入内存
    _BODY_TOO_LARGE = object()         # _body 超限哨兵（与 JSON 解析失败区分，回 413）
    page_path = Path(ctx.dir) / "web" / "index.html"
    root_workspace = Path(getattr(ctx, "workspace", Path.cwd())).resolve()
    instance_name = str(ctx.settings.get("instance_name") or "").strip() or root_workspace.name or "BAWCode"
    started_at = time.time()
    attachment_dir = root_workspace / ".bawcode" / "attachments" / "remote"
    attachment_dir.mkdir(parents=True, exist_ok=True)

    def _login_password() -> str:
        """登录密码：取自插件配置，逐次读取（设置面板改动即时生效）；留空即关闭密码登录"""
        return str(ctx.settings.get("login_password") or "")

    pushed_password = _login_password()

    # ---- 密钥 ----

    def _load_or_create_key(revoke: bool = False) -> dict:
        path = ctx.storage_dir() / "key.json"
        now = datetime.now()
        if not revoke:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                expires = datetime.fromisoformat(data["expires_at"])
                if data.get("key") and expires > now:
                    return data
            except Exception:
                pass
        data = {
            "key": secrets.token_urlsafe(24),
            "created_at": now.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(days=KEY_VALID_DAYS)).isoformat(timespec="seconds"),
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        ctx.log.info("远程控制密钥已生成，有效期至 %s", data["expires_at"])
        return data

    st.key_data = _load_or_create_key()

    def _lan_ip() -> str:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("223.5.5.5", 80))  # 不实际发包，仅取默认路由出口 IP
                ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"

    def _link() -> str:
        return f"http://{_lan_ip()}:{port}/?key={st.key_data.get('key', '')}"

    def _status_line() -> str:
        exp = str(st.key_data.get("expires_at", "")).replace("T", " ")
        try:
            expired = datetime.fromisoformat(str(st.key_data.get("expires_at") or "")) <= datetime.now()
        except (TypeError, ValueError):
            expired = True
        exp_state = f"密钥有效期至 {exp}" + ("（已过期：现有连接已断开，/remote revoke 重置密钥后重发链接）" if expired else "")
        pwd_state = "已启用（无密钥直接访问进入登录页）" if _login_password() else "未设置（/settings → 插件 可配置）"
        if st.httpd is None:
            return (f"远程控制服务未运行（/remote on 启动）\n"
                    f"{exp_state}\n密码登录: {pwd_state}")
        if st.hub is not None:
            return (
                f"远程控制链接: {_link()}\n"
                f"统一入口 {st.hub.get('bind') or bind}:{port} · 协调中心 pid {st.hub.get('pid')} · "
                f"浏览器{'在线' if st.hub_online else '不在线'} · {exp_state}\n"
                f"本实例 {instance_name} · 同机实例用 /remote list 查看\n"
                f"密码登录: {pwd_state}\n"
                "（同一台电脑上的 BAWCode 实例共用此入口，网页内可切换实例）"
            )
        return (
            f"远程控制链接: {_link()}\n"
            f"服务 {bind}:{port} · 浏览器在线 {len(st.clients)} · {exp_state}\n"
            f"密码登录: {pwd_state}\n"
            "（同一局域网的手机/电脑浏览器打开即可远程查看与控制）"
        )

    # ---- 事件广播（SSE）----

    def _broadcast(event: dict) -> None:
        raw = json.dumps(event, ensure_ascii=False)
        with st.lock:
            targets = list(st.clients) + list(st.hub_clients)
        for client_q, _epoch in targets:
            try:
                client_q.put_nowait(raw)
            except queue.Full:
                pass  # 慢客户端丢事件，快照接口兜底

    def _trunc_args(args, cap: int = 300) -> dict:
        out = {}
        for k, v in (args or {}).items():
            s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            s = str(s)
            out[str(k)] = s[:cap] + ("…（已截断）" if len(s) > cap else "")
        return out

    # ---- hook 订阅（观察链一律返回 None，不参与改写）----

    def _on_before_turn(payload):
        st.busy = True
        text = str(payload.get("user_text") or "")
        _broadcast({"t": "turn_start", "user_text": text[:4000]})

    def _on_after_turn(payload):
        st.busy = False
        st.status = ""
        st.phase = ""
        _broadcast({"t": "turn_end"})

    def _on_stream_delta(payload):
        piece = payload.get("piece")
        if piece:
            _broadcast({"t": "delta", "kind": payload.get("kind") or "content", "piece": piece})

    def _on_turn_status(payload):
        if "status" in payload:
            st.status = payload.get("status") or ""
        if "phase" in payload:
            st.phase = payload.get("phase") or ""
        _broadcast({"t": "status", "status": st.status, "phase": st.phase})

    def _on_before_tool(payload):
        _broadcast({"t": "tool_before", "name": payload.get("name"),
                    "arguments": _trunc_args(payload.get("args")),
                    "description": str(payload.get("description") or "")[:200]})

    def _on_after_tool(payload):
        name = str(payload.get("name") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        output = str(payload.get("output") or "")
        failed = bool(ctx.host.tools.failure_hint(output)) if ctx.host.tools.failure_hint else False
        render = _plan_render(name, output) or _tool_render(name, args, output, failed)
        # 实时事件只带输出预览（完整输出随回合结束的快照下发）；截断时显式标记，页面据此提示
        evt = {"t": "tool_after", "name": payload.get("name"),
               "arguments": _trunc_args(payload.get("args")),
               "description": str(payload.get("description") or "")[:200],
               "output": output[:_TOOL_OUT_PREVIEW], "elapsed": payload.get("elapsed"), "failed": failed}
        if len(output) > _TOOL_OUT_PREVIEW:
            evt["truncated"] = True
        if render:
            evt["render"] = render
        _broadcast(evt)

    def _on_step_update(payload):
        step = payload.get("step") or {}
        _broadcast({"t": "step",
                    "step": {"content": str(step.get("content") or step.get("title") or "")[:200],
                             "status": str(step.get("status") or "")}})

    def _on_session_start(payload):
        _broadcast({"t": "reset"})
        if not st.link_shown:
            st.link_shown = True
            exp = str(st.key_data.get("expires_at", "")).replace("T", " ")
            ctx.notify(
                f"[远程控制] 浏览器打开以下链接可远程查看与控制本终端:\n{_link()}\n"
                f"密钥有效期至 {exp} · 详情见 /remote"
            )

    def _on_message_added(payload):
        """把回合中并入的插话广播到所有网页客户端。"""
        if payload.get("injected") and payload.get("role") == "user":
            content = payload.get("content")
            text = ctx.host.sessions.content_text(content) if ctx.host.sessions else str(content or "")
            _broadcast({"t": "message_added", "role": "user", "content": text,
                        "injected": True, "turn_id": str(getattr(_runner(), "active_turn_id", "") or "")})
            return None
        if _busy():
            return None
        _broadcast({"t": "reset"})

    ctx.register_hook("before_turn", _on_before_turn)
    ctx.register_hook("after_turn", _on_after_turn)
    ctx.register_hook("stream_delta", _on_stream_delta)
    ctx.register_hook("turn_status", _on_turn_status)
    ctx.register_hook("before_tool", _on_before_tool)
    ctx.register_hook("after_tool", _on_after_tool)
    ctx.register_hook("step_update", _on_step_update)
    ctx.register_hook("message_added", _on_message_added)
    ctx.register_hook("session_start", _on_session_start)

    # ---- 工具确认远程代答（tool_confirm 变换链：返回 dict 生效，None 交回终端面板）----

    def _browser_online() -> bool:
        """浏览器在线判定：有 SSE 连接，或 CLIENT_TTL 内有鉴权请求（刷新/休眠只断 SSE）；
        经协调中心接入时只认其回推的真实浏览器在线，协调中心自身的订阅与转发不算"""
        with st.lock:
            if st.clients or (time.monotonic() - st.last_client_seen) < CLIENT_TTL:
                return True
            return st.hub_online and (time.monotonic() - st.hub_presence_at) < HUB_PRESENCE_TTL

    def _is_cancelled() -> bool:
        """宿主回合取消信号（tool_confirm/ui_request payload 里的 cancelled 被宿主剥走，只能轮询 runner）"""
        llm = _llm()
        cancelled = getattr(llm, "cancelled", None) if llm is not None else None
        return callable(cancelled) and cancelled()

    def _wait_remote_answer(event: threading.Event) -> bool:
        """分片等待远程应答：期间轮询取消信号，终端 Esc/中断即时生效（纯 wait 会卡满 confirm_timeout）"""
        deadline = time.monotonic() + confirm_timeout
        while True:
            if event.wait(timeout=0.5):
                return True
            if _is_cancelled() or time.monotonic() >= deadline:
                return False

    def _on_tool_confirm(payload):
        if payload.get("phase") == "closed":
            with st.lock:
                pending = [c for c in st.confirms if c["request_id"] == payload.get("request_id")]
                for item in pending:
                    item["event"].set()
            for item in pending:
                _broadcast({"t": "confirm_done", "id": item["id"], "action": "closed"})
            return None
        if not remote_confirm or not _browser_online():
            return None  # 无浏览器在线：立即交回 TUI 确认面板，不空等
        name = str(payload.get("name") or "")
        arguments = payload.get("arguments") or {}
        description = str(payload.get("description") or arguments.get("description") or "")
        item = {
            "id": uuid.uuid4().hex,
            "request_id": payload.get("request_id"),
            "name": name,
            "arguments": arguments,
            "description": description,
            "event": threading.Event(),
            "response": None,
        }
        with st.lock:
            st.confirms.append(item)
        _broadcast({"t": "confirm", "id": item["id"], "name": name,
                    "arguments": _trunc_args(arguments, 500),
                    "description": description})
        ctx.notify(f"[远程控制] 工具 {name} 等待远程确认（{confirm_timeout:.0f}s 内未响应将转回终端面板）")
        try:
            answered = _wait_remote_answer(item["event"])
        finally:
            with st.lock:
                st.confirms.remove(item)
        resp = item["response"]
        if answered and isinstance(resp, dict):
            action = str(resp.get("action") or "").lower()
            if action in ("allow_once", "allow_always"):
                ctx.notify(f"[远程控制] 远程已允许 {name}")
                return {"action": action}
            if action in ("deny", "reject"):
                ctx.notify(f"[远程控制] 远程已拒绝 {name}")
                return {"action": "deny", "reason": str(resp.get("reason") or "")}
        if not answered and _is_cancelled():
            _broadcast({"t": "confirm_done", "id": item["id"], "action": "cancelled"})
            return None
        _broadcast({"t": "confirm_done", "id": item["id"], "action": "timeout"})
        return None

    ctx.register_hook("tool_confirm", _on_tool_confirm, priority=50)
    ctx.register_hook("tool_confirm_closed", _on_tool_confirm)

    # ---- 询问面板远程代答（ui_request 变换链：返回 show_ask_form 同语义结构，None 交回终端面板）----

    def _on_ui_request(payload):
        """ask_user 询问面板推给浏览器：选项回答回填 index，自由输入只给 answer；跳过=declined"""
        if str(payload.get("kind") or "") != "ask":
            return None  # 工具确认由 tool_confirm 扩展点覆盖，其余弹窗无远程通道
        if not remote_confirm or not _browser_online():
            return None  # 无浏览器在线：立即交回 TUI 询问面板，不空等
        question = str(payload.get("question") or "")
        options = [
            {"title": str(o.get("title") or ""), "description": str(o.get("description") or "")}
            for o in (payload.get("options") or [])
            if isinstance(o, dict) and str(o.get("title") or "").strip()
        ]
        multiline = bool(payload.get("multiline"))
        item = {
            "id": uuid.uuid4().hex,
            "question": question,
            "options": options,
            "multiline": multiline,
            "event": threading.Event(),
            "response": None,
        }
        with st.lock:
            st.asks.append(item)
        _broadcast({"t": "ask", "id": item["id"], "question": question, "options": options, "multiline": multiline})
        ctx.notify(f"[远程控制] 询问已推送浏览器等待回答（{confirm_timeout:.0f}s 内未响应将转回终端面板）")
        try:
            answered = _wait_remote_answer(item["event"])
        finally:
            with st.lock:
                st.asks.remove(item)
        resp = item["response"]
        if answered and isinstance(resp, dict):
            if str(resp.get("status") or "") == "declined":
                ctx.notify("[远程控制] 浏览器已跳过本次询问")
                return {"status": "declined"}
            answer = str(resp.get("answer") or "").strip()
            if answer:
                ctx.notify(f"[远程控制] 浏览器已回答: {answer}")
                out: dict[str, Any] = {"status": "answer", "answer": answer}
                index = resp.get("index")
                if isinstance(index, int):
                    out["index"] = index
                return out
        if not answered and _is_cancelled():
            _broadcast({"t": "ask_done", "id": item["id"], "action": "cancelled"})
            return None
        _broadcast({"t": "ask_done", "id": item["id"], "action": "timeout"})
        return None

    ctx.register_hook("ui_request", _on_ui_request, priority=50)

    # ---- 宿主运行时访问（缺载体/缺属性时降级为 None，端点各自兜底）----

    def _session() -> Any:
        return ctx.host.sessions.get_session() if ctx.host.sessions else None

    def _runner() -> Any:
        return ctx.runtime.get("runner") if ctx.host.plugins else None

    def _app() -> Any:
        return ctx.runtime.get("app") if ctx.host.plugins else None

    def _llm():
        runner = _runner()
        return getattr(runner, "llm", None) if runner is not None else None

    def _busy() -> bool:
        runner = _runner()
        return bool(st.busy or getattr(runner, "busy", False))

    def _send_message(text: str, mode: str) -> dict:
        """代发用户消息，返回 {result, injected}。

        与 TUI 主循环同口径：空闲时提交新回合；回合进行中 mode=inject 走插话
        （工具批次完成后、下一次模型请求前并入），mode=queue 排队为后续新回合。"""
        runner = _runner()
        inject = getattr(runner, "inject_turn", None)
        if mode == "inject" and callable(inject) and getattr(runner, "busy", False):
            result: Any = inject(text)  # callable 窄化丢 Any，显式标回
            return {"result": result, "injected": result.startswith("[已接收，")}
        return {"result": ctx.submit_turn(text), "injected": False}

    def _app_refresh(session) -> None:
        """会话状态变更后刷新 UI 缓存（只改不渲染，帧循环统一上屏）"""
        app = _app()
        if app is None or session is None:
            return
        try:
            app.refresh_from_session(session, render=False)
        except Exception:
            pass

    def _tokens_info() -> dict:
        meter = getattr(_llm(), "meter", None)
        if meter is None:
            return {}
        out = {
            "context_tokens": int(getattr(meter, "context_tokens", 0) or 0),
            "context_window": int(getattr(meter, "context_window", 0) or 0),
            "billed_tokens": int(getattr(meter, "billed_tokens", 0) or 0),
            "context_scope": "current_session",
            "billed_scope": "llm_instance",
        }
        # 分类预算分项（本地分词估算）：总数仍以 API usage 为准，/context 命令查看明细
        breakdown = getattr(meter, "breakdown", None)
        if isinstance(breakdown, dict) and any(int(v or 0) > 0 for v in breakdown.values()):
            out["breakdown"] = {k: int(v or 0) for k, v in breakdown.items()}
        if getattr(meter, "balance", None) is not None:
            out["balance"] = meter.balance
            out["balance_currency"] = getattr(meter, "balance_currency", "") or ""
        return out

    # ---- 快照 ----

    def _pending_confirms() -> list:
        with st.lock:
            return [{"id": c["id"], "name": c["name"], "arguments": _trunc_args(c["arguments"], 500),
                     "description": str(c.get("description") or "")}
                    for c in list(st.confirms)]

    def _pending_asks() -> list:
        with st.lock:
            return [{"id": a["id"], "question": a["question"], "options": a["options"],
                     "multiline": a["multiline"]}
                    for a in list(st.asks)]

    def _status_fields(session) -> dict:
        """实时状态字段（顶栏/会话条/计划条）：/api/state 与 /api/status 共用，不含消息列表"""
        app = _app()
        runner = _runner()
        queue_len = len(getattr(runner, "_queue", None) or [])
        inject_pending = 0
        if app is not None:
            try:
                inject_pending = len(getattr(app, "inject_queue", None) or [])
            except Exception:
                inject_pending = 0
        retry_gate = getattr(app, "_llm_retry_gate", None)
        retry_wait = retry_gate is not None
        pending_retry = bool(
            getattr(runner, "pending_failed_turn", None)
            and getattr(app, "last_failed_text", None)
        )
        last_error = str(
            getattr(runner, "last_error", None)
            or getattr(app, "last_turn_error", None)
            or ""
        )
        if retry_wait and retry_gate.error:
            last_error = retry_gate.error
        mode = str(getattr(app, "mode", "") or getattr(ctx.config, "mode", "") or "auto")
        info = {}
        if session is not None:
            info = {
                "session": {
                    "id": session.session_id,
                    "title": session.session_title,
                    "created_at": session.session_created_at,
                    "message_count": len(session.messages),
                    "project_id": session.project_id,
                    "revision": getattr(session, "revision", 0),
                    "cleared_at": getattr(session, "cleared_at", ""),
                },
                "plan": dict(session.plan or {}),
                "steps": [
                    {"id": s.get("id"), "title": str(s.get("title") or "")[:120],
                     "status": str(s.get("status") or ""), "detail": str(s.get("detail") or "")[:200]}
                    for s in list(session.steps or [])
                ],
            }
        try:
            info["model"] = ctx.config.active_model_name()
        except Exception:
            info["model"] = ""
        info["mode"] = mode
        if ctx.host.policy is not None:
            info["mode_label"] = ctx.host.policy.MODE_LABELS.get(mode, mode)
        if ctx.host.workflows is not None:
            try:
                # 工作流非常驻模式：状态显示待命名（一次性，跑一轮自动回直接对话）
                info["workflow"] = str(getattr(session, "pending_workflow", "") or "") if session is not None else ""
            except Exception:
                pass
        if getattr(ctx.host, "bee", None) is not None and session is not None:
            try:
                snap = ctx.host.bee.snapshot_for_ui(session) or {}
                if snap:
                    info["bee"] = _bee_summary(snap)
                else:
                    info["bee"] = {"active": False}
            except Exception:
                pass
        info["tokens"] = _tokens_info()
        with st.lock:
            clients_n = len(st.clients) + (st.hub_viewers if st.hub_online else 0)
        return {
            "busy": _busy(),
            "queue": queue_len,
            "inject_pending": inject_pending,
            "retry_wait": retry_wait,
            "can_retry": pending_retry,
            "turn_id": str(getattr(runner, "active_turn_id", "") or ""),
            "last_error": last_error,
            "status": st.status or str(getattr(app, "status", "") or ""),
            "phase": st.phase or str(getattr(app, "phase_hint", "") or ""),
            "clients": clients_n,
            "expires_at": st.key_data.get("expires_at", ""),
            **info,
        }

    def _snapshot() -> dict:
        session = _session()
        raw = list(session.messages)[-max_history:] if session is not None else []
        messages = []
        # 工具调用索引：结果消息不带参数，按 tool_call_id 关联到 tool_call 信封（与 TUI 同法）
        call_info: dict = {}
        for m in raw:
            if m.get("type") != "tool_call":
                continue
            for c in m.get("tool_calls") or []:
                if isinstance(c, dict) and c.get("id"):
                    call_info[str(c["id"])] = {
                        "name": str(c.get("name") or ""),
                        "args": c.get("arguments") if isinstance(c.get("arguments"), dict) else {},
                    }
        for m in raw:
            # 数组形态 content 取文本部分（防 base64 图片块灌进网页）；附图片计数
            text = ctx.host.sessions.content_text(m.get("content")) if ctx.host.sessions else str(m.get("content") or "")
            n_imgs = ctx.host.sessions.count_image_parts(m.get("content")) if ctx.host.sessions else 0
            # 消息正文/思考链不做字符截断：截断会丢信息且网页无法还原（工具载荷另有行数上限，
            # 且都带 truncated 标记让页面提示）；总量由 max_history 的条数上限约束
            entry = {"role": m.get("role"), "content": text}
            if n_imgs:
                entry["images"] = n_imgs
            if m.get("tool_name"):
                entry["tool_name"] = str(m.get("tool_name"))
            if m.get("type"):
                entry["type"] = str(m.get("type"))
            if m.get("description"):
                entry["description"] = str(m.get("description"))[:200]
            thinking = m.get("thinking")
            if thinking and not m.get("thinking_stripped"):
                entry["thinking"] = str(thinking)
            # 工具结果：附与 TUI 对齐的分类渲染载荷（命令/写入/编辑/计划四件套）
            if m.get("role") == "tool" or m.get("type") == "tool":
                info = call_info.get(str(m.get("tool_call_id") or ""))
                name = str((info or {}).get("name") or m.get("tool_name") or "")
                args = (info or {}).get("args") or {}
                failed = bool(ctx.host.tools.failure_hint(text)) if ctx.host.tools.failure_hint else False
                entry["failed"] = failed
                # 行内 content 可能已被剥离为摘要；persist_path 指向完整外置文件，
                # 页面按需经 /api/tool_output 回读（与 TUI 手动展开回读一致）
                if m.get("persist_path"):
                    entry["persist_path"] = str(m.get("persist_path"))
                render = _plan_render(name, text) or _tool_render(name, args, text, failed)
                if render:
                    entry["render"] = render
            # 工具调用信封：附被调用的工具名与调用目的（TUI 显示「⚙ a,b」节点）
            if m.get("type") == "tool_call":
                calls = [
                    {"name": str(c.get("name") or ""),
                     "description": str(c.get("description") or "")[:120]}
                    for c in (m.get("tool_calls") or []) if isinstance(c, dict)
                ]
                calls = [c for c in calls if c["name"]]
                if calls:
                    entry["calls"] = calls
            # 子代理：附角色/状态，前端渲染为独立节点
            if m.get("type") == "subagent":
                entry["subagent"] = {
                    "id": m.get("subagent_id"),
                    "role": m.get("subagent_role"),
                    "status": str(m.get("status") or ""),
                }
            messages.append(entry)
        app = _app()
        streaming = None
        sm = getattr(app, "streaming_msg", None) if app is not None else None
        if sm:
            streaming = {"content": str(sm.get("content") or ""), "thinking": str(sm.get("thinking") or "")}
        return {
            "ok": True,
            "streaming": streaming,
            "messages": messages,
            "pending": _pending_confirms(),
            "asks": _pending_asks(),
            **_status_fields(session),
        }

    # ---- 远程操作：会话管理 / 运行控制 / 信息面板 / 斜杠命令 ----

    def _require_session() -> tuple[Any, Optional[dict]]:
        session = _session()
        if session is None:
            return None, {"ok": False, "message": "会话未就绪（宿主仍在启动）"}
        return session, None

    def _session_op_guard():
        """会话结构操作在回合进行中拒绝（与主循环 /new /clear /resume /undo 同规则）"""
        if _busy():
            return {"ok": False, "message": "回合进行中：请先停止，或发送新消息按设置中断/排队后再操作"}
        return None

    def _idle_operation(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            return ctx.run_when_idle(lambda: fn(*args, **kwargs))
        return wrapped

    def _discard_pending_turn() -> None:
        """切换会话前收束挂起的失败回合（与宿主 /new /resume 同口径），防回滚消息写进新会话"""
        runner = _runner()
        discard = getattr(runner, "discard_pending_turn", None) if runner is not None else None
        if callable(discard):
            discard()

    def _switch_session(session, data=None):
        switch = getattr(_runner(), "switch_session", None)
        if callable(switch):
            ok, msg = switch(data)
            return None if ok else {"ok": False, "message": msg}
        _discard_pending_turn()
        session.save_session()
        if data is None:
            session.start_new_session()
        else:
            session.switch_to(data)
        return None

    @_idle_operation
    def _op_session_new() -> dict:
        err = _session_op_guard()
        if err:
            return err
        session, err = _require_session()
        if err:
            return err
        err = _switch_session(session)
        if err:
            return err
        app = _app()
        if app is not None:
            app.task = ""
            app.status = "新会话已开启"
        _app_refresh(session)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": "新会话已开启"}

    def _op_session_clear() -> dict:
        session, err = _require_session()
        if err:
            return err
        runner = _runner()
        clear_idle = getattr(runner, "clear_session_when_idle", None)
        if callable(clear_idle):
            ret: Any = clear_idle()  # callable 窄化丢 Any，显式标回
            idle, cleanup = ret
            if not idle:
                return {"ok": False, "message": "回合进行中：请先停止后再清空会话"}
        else:
            cleanup = ctx.run_when_idle(session.clear)
            if not isinstance(cleanup, dict) or "resources" not in cleanup:
                return cleanup if isinstance(cleanup, dict) else {
                    "ok": False, "message": "会话调度器不可用"
                }
        app = _app()
        if app is not None:
            app.task = ""
            app.status = "会话已清空"
        _app_refresh(session)
        _broadcast({"t": "reset", "revision": session.revision})
        _broadcast({"t": "session_cleared", "session_id": session.session_id, "revision": session.revision})
        complete = cleanup.get("ok", False) and cleanup.get("persisted", False)
        result = "会话已清空"
        if not cleanup.get("ok"):
            result = "会话已清空，但部分衍生记录清理失败"
        elif not cleanup.get("persisted"):
            result = "会话已清空，但 revision 未能持久化"
        return {
            "ok": complete,
            "result": result,
            "revision": session.revision,
            "cleanup": cleanup.get("resources", {}),
        }

    @_idle_operation
    def _op_session_rename(title: str) -> dict:
        session, err = _require_session()
        if err:
            return err
        title = (title or "").strip()
        if not title:
            return {"ok": False, "message": "标题不能为空"}
        name = session.rename_session(title)
        session.save_session()
        _app_refresh(session)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"已重命名: {name}", "title": name}

    @_idle_operation
    def _op_session_switch(sid: str) -> dict:
        err = _session_op_guard()
        if err:
            return err
        session, err = _require_session()
        if err:
            return err
        if ctx.host.sessions is None:
            return {"ok": False, "message": "宿主缺少 session_store 模块"}
        sid = (sid or "").strip()
        if not sid:
            return {"ok": False, "message": "缺少会话 id"}
        if sid == session.session_id:
            return {"ok": True, "result": "已是当前会话"}
        directory = ctx.host.sessions.sessions_dir(ctx.config, session.project_id)
        data = ctx.host.sessions.load_session_data(directory, sid)
        if not data:
            return {"ok": False, "message": f"会话加载失败: {sid}"}
        err = _switch_session(session, data)
        if err:
            return err
        app = _app()
        if app is not None:
            app._tree_follow_tail = True  # 切换后贴底显示恢复的消息
            # 状态栏显示按显示宽裁剪（标题落库已全量，显示层统一口径）
            app.status = f"已切换: {session._clip_title(session.session_title or session.session_id)}"
        _app_refresh(session)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"已切换: {session.session_title or session.session_id}"}

    @_idle_operation
    def _op_session_delete(sid: str) -> dict:
        session, err = _require_session()
        if err:
            return err
        if ctx.host.sessions is None:
            return {"ok": False, "message": "宿主缺少 session_store 模块"}
        sid = (sid or "").strip()
        if sid == session.session_id:
            return {"ok": False, "message": "不能删除当前会话（可用清空/新建）"}
        result = ctx.host.sessions.clear_session_artifacts(ctx.config, session.project_id, sid)
        if result.get("ok") and result["resources"]["session"]["removed"]:
            _broadcast({"t": "sessions_changed", "id": sid})
            return {"ok": True, "result": f"会话及衍生记录已删除: {sid}", "cleanup": result["resources"]}
        if result.get("ok"):
            return {"ok": False, "message": f"会话不存在: {sid}"}
        return {"ok": False, "message": "会话删除不完整", "cleanup": result.get("resources", {})}

    def _sessions_listing() -> dict:
        session, err = _require_session()
        if err:
            return err
        if ctx.host.sessions is None:
            return {"ok": False, "message": "宿主缺少 session_store 模块"}
        directory = ctx.host.sessions.sessions_dir(ctx.config, session.project_id)
        items = []
        for row in ctx.host.sessions.list_sessions(directory):
            items.append({
                "id": row.get("id"),
                "title": row.get("title") or "（无标题会话）",
                "created_at": row.get("created_at") or "",
                "updated_at": row.get("updated_at") or "",
                "message_count": row.get("message_count") or 0,
                "revision": row.get("revision") or 0,
                "cleared_at": row.get("cleared_at") or "",
                "current": row.get("id") == session.session_id,
            })
        if not any(item["current"] for item in items):
            items.insert(0, {
                "id": session.session_id,
                "title": session.session_title or "（无标题会话）",
                "created_at": session.session_created_at,
                "updated_at": "",
                "message_count": len(session.messages),
                "revision": getattr(session, "revision", 0),
                "cleared_at": getattr(session, "cleared_at", ""),
                "current": True,
            })
        return {"ok": True, "sessions": items}

    def _models_listing() -> dict:
        try:
            rows = ctx.config.list_models()
        except Exception as e:
            return {"ok": False, "message": f"模型列表读取失败: {e}"}
        models = [
            {
                "model_name": r.get("model_name"),
                "provider_id": r.get("provider_id"),
                "model_id": r.get("model_id"),
                "context_window": r.get("context_window") or 0,
                "is_active": bool(r.get("is_active")),
            }
            for r in rows
        ]
        return {"ok": True, "models": models}

    def _op_model_switch(name: str) -> dict:
        name = (name or "").strip()
        if not name:
            return {"ok": False, "message": "缺少模型名"}
        row = ctx.config.switch_model(name)
        if not row:
            return {"ok": False, "message": f"未找到模型: {name}"}
        llm = _llm()
        if llm is not None and hasattr(llm, "refresh_from_config"):
            llm.refresh_from_config(ctx.config)
        app = _app()
        if app is not None and hasattr(app, "bind_config"):
            app.bind_config(ctx.config)
        ctx.config.save()
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"已切换 {row['model_name']}", "model": row["model_name"]}

    def _op_mode(mode: str) -> dict:
        if ctx.host.policy is None:
            return {"ok": False, "message": "宿主缺少 policy 模块"}
        mode = (mode or "").strip().lower()
        if mode == "manual":  # 旧值兼容：manual 已更名 confirm（与 /mode 命令同映射）
            mode = ctx.host.policy.MODE_CONFIRM
        if mode not in ctx.host.policy.MODES:
            return {"ok": False, "message": "模式: " + " | ".join(ctx.host.policy.MODES)}
        app = _app()
        if app is not None:
            app.mode = mode
        ctx.config.data.setdefault("ui", {})["mode"] = mode
        ctx.config.mode = mode
        ctx.config.save()
        label = ctx.host.policy.MODE_LABELS.get(mode, mode)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"访问模式: {label}", "mode": mode, "mode_label": label}

    def _workflows_listing() -> dict:
        if ctx.host.workflows is None:
            return {"ok": False, "message": "宿主缺少 workflow 模块"}
        try:
            pending = ""
            session, _err = _require_session()
            if session is not None:
                pending = str(getattr(session, "pending_workflow", "") or "")
            # 携带各工作流定义（nodes 原样透传）：WebUI 编排面板直接读写
            items = []
            for name in ctx.host.workflows.list_workflows(ctx.config):
                wf = ctx.host.workflows.load_workflow(ctx.config, name)
                if not isinstance(wf, dict):
                    continue
                items.append({
                    "name": str(wf.get("name") or name),
                    "description": str(wf.get("description") or ""),
                    "nodes": wf.get("nodes") or [],
                })
            return {
                "ok": True,
                "pending": pending,
                "workflows": ctx.host.workflows.list_workflows(ctx.config),
                "items": items,
                "builtin_agents": ctx.host.workflows.builtin_agents(),
                "roles": [
                    {"id": rid, "description": (spec or {}).get("description") or "",
                     "model": (spec or {}).get("model") or "", "task_prompt": (spec or {}).get("task_prompt") or "",
                     "prompt": (spec or {}).get("prompt") or "", "builtin": False}
                    for rid, spec in (ctx.host.agents.get_specs() or {}).items()
                ] if ctx.host.agents is not None else [],
            }
        except Exception as e:
            return {"ok": False, "message": f"工作流列表读取失败: {e}"}

    def _op_workflow_save(data: dict) -> dict:
        if ctx.host.workflows is None:
            return {"ok": False, "message": "宿主缺少 workflow 模块"}
        name = str(data.get("name") or "").strip()
        if not name:
            return {"ok": False, "message": "缺少 name"}
        wf = {
            "name": name,
            "description": str(data.get("description") or ""),
            "nodes": data.get("nodes") or [],
        }
        _path, err = ctx.host.workflows.save_workflow(ctx.config, wf)
        if err:
            return {"ok": False, "message": err}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"工作流 {name} 已保存（{len(wf['nodes'])}节点）"}

    def _op_workflow_delete(name: str) -> dict:
        if ctx.host.workflows is None:
            return {"ok": False, "message": "宿主缺少 workflow 模块"}
        name = (name or "").strip()
        ok, err = ctx.host.workflows.delete_workflow(ctx.config, name)
        if not ok:
            return {"ok": False, "message": err}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"工作流 {name} 已删除"}

    def _op_agent_save(data: dict) -> dict:
        if ctx.host.agents is None:
            return {"ok": False, "message": "宿主缺少 subagent 模块"}
        role = {
            "name": str(data.get("id") or data.get("name") or "").strip(),
            "description": str(data.get("description") or ""),
            "model": str(data.get("model") or ""),
            "prompt": str(data.get("prompt") or ""),
            "task_prompt": str(data.get("task_prompt") or ""),
        }
        _path, err = ctx.host.agents.save_role(ctx.config, role)
        if err:
            return {"ok": False, "message": err}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"角色 {role['name']} 已保存"}

    def _op_agent_delete(role_id: str, confirm: bool) -> dict:
        if ctx.host.agents is None:
            return {"ok": False, "message": "宿主缺少 subagent 模块"}
        role_id = (role_id or "").strip()
        if not role_id:
            return {"ok": False, "message": "缺少 id"}
        if not confirm and ctx.host.workflows is not None:
            # 引用检查：任一预定义工作流的节点引用该角色时须带确认重提
            for name in ctx.host.workflows.list_workflows(ctx.config):
                wf = ctx.host.workflows.load_workflow(ctx.config, name)
                for node in (wf.get("nodes") or []) if isinstance(wf, dict) else []:
                    if str(node.get("agent") or "").strip() == role_id:
                        return {"ok": False, "confirm_required": True,
                                "message": f"角色 {role_id} 被工作流 {name} 引用，确认删除请再次提交（confirm=true）"}
        ok, err = ctx.host.agents.delete_role(ctx.config, role_id)
        if not ok:
            return {"ok": False, "message": err}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"角色 {role_id} 已删除"}

    def _op_workflow_switch(name: str) -> dict:
        if ctx.host.workflows is None:
            return {"ok": False, "message": "宿主缺少 workflow 模块"}
        name = (name or "").strip()
        if name not in ctx.host.workflows.list_workflows(ctx.config):
            return {"ok": False, "message": f"未找到工作流: {name}"}
        session, err = _require_session()
        if err:
            return err
        # 待命（一次性）：下一条消息按节点链跑一轮后自动回直接对话，与 /workflow 命令同语义
        session.pending_workflow = name
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"已进入工作流 {name} 待命：下一条消息执行一轮后回到直接对话", "workflow": name}

    def _undo_listing() -> dict:
        session, err = _require_session()
        if err:
            return err
        if ctx.host.snapshots is None:
            return {"ok": False, "message": "宿主缺少 snapshot 模块"}
        turns = ctx.host.snapshots.list_turns(ctx.config, session.project_id, session.session_id)
        keep = ctx.host.snapshots.snapshot_cfg(ctx.config)["max_turns"]
        return {
            "ok": True,
            "turns": turns,
            "total": len(turns),
            "has_more": False,
            "keep": keep,
            "session_id": session.session_id,
            "trash": ctx.host.snapshots.trash_count(ctx.config, session.project_id),
        }

    @_idle_operation
    def _op_undo(which, checkpoint=None) -> dict:
        err = _session_op_guard()
        if err:
            return err
        session, err = _require_session()
        if err:
            return err
        if ctx.host.snapshots is None:
            return {"ok": False, "message": "宿主缺少 snapshot 模块"}
        result = ctx.host.snapshots.undo(
            ctx.config, session.project_id, session.session_id, which, checkpoint=checkpoint
        )
        if result is None:
            return {"ok": False, "message": "没有可回滚的回合快照或检查点"}
        lines = [f"已回滚回合 #{result['seq']}（{result['task'] or '（无任务摘要）'}）:"]
        if checkpoint is not None:
            lines.append(f"  检查点 #{checkpoint}")
        for p in result["restored"]:
            lines.append(f"  还原 {p}")
        for p in result["deleted"]:
            lines.append(f"  删除 {p}")
        for p, why in result["skipped"]:
            lines.append(f"  跳过 {p}（{why}）")
        for p in result["external_changes"]:
            lines.append(f"  无法还原（非工具改动）{p}")
        if not (result["restored"] or result["deleted"] or result["skipped"]):
            lines.append("  （该回合无文件改动）")
        text = "\n".join(lines)
        session.add_message("system", text, type="help")
        app = _app()
        if app is not None:
            status_text = "部分回滚" if result["status"] == "partial" else "已回滚"
            app.status = f"{status_text}回合 #{result['seq']}"
        _app_refresh(session)
        _broadcast({"t": "reset"})
        return {
            "ok": result["status"] == "complete",
            "result": text,
            "status": result["status"],
            "skipped": result["skipped"],
            "external_changes": result["external_changes"],
            "external_changes_action": result["external_changes_action"],
            "turn_id": result["turn_id"],
            "session_id": result["session_id"],
            "revision": result["revision"],
            "task_messages": result["task_messages"],
            "checkpoint": result["checkpoint"],
        }

    def _tools_listing() -> dict:
        if ctx.host.tools is None:
            return {"ok": False, "message": "宿主缺少 register 模块"}
        return {"ok": True, "tools": [
            {"name": t.get("name"), "description": t.get("description") or ""}
            for t in ctx.host.tools.list_tools()
        ]}

    def _agents_listing() -> dict:
        if ctx.host.agents is None:
            return {"ok": False, "message": "宿主缺少 subagent 模块"}
        session = _session()
        records = []
        if session is not None:
            try:
                for rec in ctx.host.agents.list_records(ctx.config, session)[-20:]:
                    records.append({
                        "id": rec.get("id"),
                        "role": rec.get("role"),
                        "status": str(rec.get("status") or ""),
                        "status_label": ctx.host.agents.status_label(str(rec.get("status") or "")),
                        "rounds": rec.get("rounds", 0),
                        "task": " ".join(str(rec.get("task") or "").split())[:120],
                    })
            except Exception:
                pass
        # 结构化角色清单（内置 Agent + 自定义角色）：角色管理面板用；roles 字符串保留兼容
        roles_list = []
        if ctx.host.workflows is not None:
            for item in ctx.host.workflows.builtin_agents():
                roles_list.append({"id": item["id"], "description": item["description"],
                                   "model": "", "prompt": "", "task_prompt": "", "builtin": True})
        for rid, spec in (ctx.host.agents.get_specs() or {}).items():
            spec = spec or {}
            roles_list.append({
                "id": rid, "description": spec.get("description") or "",
                "model": spec.get("model") or "", "prompt": spec.get("prompt") or "",
                "task_prompt": spec.get("task_prompt") or "", "builtin": False,
            })
        return {"ok": True, "records": records, "roles": ctx.host.agents.roles_listing(), "roles_list": roles_list}

    def _bee_role_label(role: str) -> str:
        return {
            "planner": "规划", "coordinator": "指导", "worker": "工作", "reviewer": "验收",
        }.get(str(role or ""), str(role or ""))

    def _bee_listing() -> dict:
        """协作模式快照（TUI bee_view 同一份只读数据）：名册/信息板/裁决单"""
        if getattr(ctx.host, "bee", None) is None:
            return {"ok": False, "message": "宿主缺少 bee 服务"}
        session, err = _require_session()
        if err:
            return err
        try:
            active = bool(ctx.host.bee.is_active(session))
            snap = ctx.host.bee.snapshot_for_ui(session) or {}
        except Exception as e:
            return {"ok": False, "message": f"协作状态读取失败: {e}"}
        if not active or not snap:
            return {"ok": True, "active": False, "agents": [], "board": [],
                    "escalations": [], "messages": [], "counts": _bee_counts([], [], [], [])}
        app = _app()
        streams = getattr(app, "subagent_stream", None) if app is not None else None
        agents = _bee_order_agents(snap.get("agents") or {})
        for item in agents:
            item["role_label"] = _bee_role_label(item.get("role"))
            item["status"] = str(item.get("status") or "")
            item["status_label"] = ctx.host.agents.status_label(item["status"]) if ctx.host.agents is not None else item["status"]
            item["live"] = _bee_live_for(streams, item["id"])
        escalations = []
        for esc in (snap.get("escalations") or {}).values():
            item = dict(esc)
            item["reporter_label"] = _bee_role_label(item.get("reporter_role"))
            item["open"] = str(item.get("status") or "") in _BEE_ESC_OPEN
            escalations.append(item)
        escalations.sort(key=lambda x: str(x.get("id") or ""))
        board = [dict(e) for e in (snap.get("board") or [])]
        board.sort(key=lambda x: int(x.get("seq") or 0))
        for e in board:
            e["role_label"] = _bee_role_label(e.get("role"))
        messages = [dict(e) for e in (snap.get("messages") or [])]
        messages.sort(key=lambda x: int(x.get("seq") or 0))
        for e in messages:
            e["from_label"] = _bee_role_label(e.get("from_role"))
        counts = _bee_counts(agents, escalations, board, messages)
        return {
            "ok": True, "active": True, "paused": bool(snap.get("paused")),
            "correction_rounds": int(snap.get("correction_rounds") or 0),
            "agents": agents, "board": board[-50:], "escalations": escalations[-30:],
            "messages": messages[-50:], "counts": counts,
        }

    def _bee_state_for_op() -> tuple[Any, Any, Optional[dict]]:
        if getattr(ctx.host, "bee", None) is None:
            return None, None, {"ok": False, "message": "宿主缺少 bee 服务"}
        session, err = _require_session()
        if err:
            return None, None, err
        state = ctx.host.bee.get_state(session)
        return session, state, None

    def _op_bee_control(action: str) -> dict:
        """生命周期：on/pause/continue/cancel。操作语义与 /bee 命令一致"""
        action = str(action or "").strip().lower()
        if getattr(ctx.host, "bee", None) is None:
            return {"ok": False, "message": "宿主缺少 bee 服务"}
        session, err = _require_session()
        if err:
            return err
        if action == "on":
            if _busy():
                return {"ok": False, "message": "回合进行中：请先停止后再开启协作模式"}
            ok, msg = ctx.host.bee.activate(ctx.config, session)
            if not ok:
                return {"ok": False, "message": msg}
            app = _app()
            if app is not None:
                enter = getattr(app, "bee_reset_view", None)
                if callable(enter):
                    try:
                        enter()
                    except Exception:
                        pass
            _broadcast({"t": "reset"})
            return {"ok": True, "result": "协作模式已开启：下一条消息将交给规划智能体 A 拆解编排"}
        state = ctx.host.bee.get_state(session)
        if state is None or not getattr(state, "active", False):
            return {"ok": False, "message": "协作模式未激活"}
        if action in ("pause", "continue"):
            ok, msg = ctx.host.bee.set_paused(ctx.config, session, action == "pause")
            if not ok:
                return {"ok": False, "message": msg}
            _broadcast({"t": "reset"})
            return {"ok": True, "result": "协作已暂停" if action == "pause" else "协作已恢复"}
        if action == "cancel":
            count = ctx.host.bee.shutdown_collaboration(ctx.config, state, reason="remote")
            _broadcast({"t": "reset"})
            return {"ok": True, "result": f"协作模式已退出：{count} 个智能体已取消；各自记录保留在 data/subagents 可查询"}
        return {"ok": False, "message": "action 须为 on/pause/continue/cancel 之一"}

    def _op_bee_message(text: str) -> dict:
        """用户从网页发给规划者 A 的定向消息：与终端输入同通道（排队/插话由前端通用输入负责，
        这里作为协作面板内的快捷补充，直接进 A 的收件箱并唤醒）"""
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "message": "消息内容不能为空"}
        session, state, err = _bee_state_for_op()
        if err:
            return err
        if state is None or not getattr(state, "active", False):
            return {"ok": False, "message": "协作模式未激活"}
        rt = dict(ctx.runtime)
        rt["config"] = ctx.config
        rt["session"] = session
        ok, msg = ctx.host.bee.send_dm(ctx.config, state, "用户", "user", "A", text, rt, kind="user_dm")
        if not ok:
            return {"ok": False, "message": msg}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": msg}

    def _op_bee_rule(esc_id: str, answer: str) -> dict:
        """用户直接终裁裁决单：越过了「A 结合用户意见代裁」的一步，裁决人标记为 用户。
        仅在裁决单仍开放时生效；送达路径与 A 的 bee_rule 相同（resolve_escalation → send_dm）"""
        esc_id = str(esc_id or "").strip()
        answer = str(answer or "").strip()
        if not esc_id or not answer:
            return {"ok": False, "message": "缺少裁决单 id 或裁决内容"}
        session, state, err = _bee_state_for_op()
        if err:
            return err
        if state is None or not getattr(state, "active", False):
            return {"ok": False, "message": "协作模式未激活"}
        rt = dict(ctx.runtime)
        rt["config"] = ctx.config
        rt["session"] = session
        ok, msg = ctx.host.bee.resolve_escalation(ctx.config, state, esc_id, answer, "用户", rt)
        if not ok:
            return {"ok": False, "message": msg}
        _broadcast({"t": "reset"})
        return {"ok": True, "result": msg}

    def _skills_listing() -> dict:
        if ctx.host.skills is None:
            return {"ok": False, "message": "宿主缺少 skills 模块"}
        loader = ctx.host.skills.get_loader(ctx.config)
        if loader is None:
            return {"ok": False, "message": "技能系统未启用（config.skills.enabled 或缺少 pyyaml）"}
        listing = loader.listing()
        return {"ok": True, "count": len(loader),
                "listing": listing or "暂无技能（放置 data/skills/<name>/SKILL.md）"}

    def _mcp_listing() -> dict:
        if ctx.host.mcp is None:
            return {"ok": False, "message": "宿主缺少 mcp 模块"}
        return {"ok": True, "status": ctx.host.mcp.status_listing()}

    def _plugins_listing() -> dict:
        if ctx.host.plugins is None:
            return {"ok": False, "message": "宿主缺少 plugins 模块"}
        return {"ok": True, "plugins": ctx.host.plugins.statuses(),
                "text": ctx.host.plugins.status_listing()}

    def _commands_listing() -> dict:
        if ctx.host.commands is None:
            return {"ok": False, "message": "宿主缺少 commands 模块"}
        items = []
        for meta in ctx.host.commands.list_commands():
            if not meta.get("callable"):
                continue
            items.append({
                "name": meta.get("name"),
                "hint": meta.get("hint") or "",
                "usage": meta.get("usage") or "",
            })
        return {"ok": True, "commands": items}

    # 需要终端交互 / 同步跑回合 / 退出进程：远程一律拦截（对应能力由专用端点覆盖）
    _CMD_BLOCKED = {"/settings", "/resume", "/refine", "/exit", "/quit", "/run"}
    # 回合进行中拒绝的会话结构操作（与主循环口径一致）
    _CMD_BUSY_BLOCKED = {"/clear", "/new", "/resume", "/undo", "/clear-trash"}

    def _norm_url(u) -> str:
        return str(u or "").strip().rstrip("/").lower()

    def _provider_models(data: dict) -> dict:
        url = data.get("base_url", "")
        key = data.get("api_key", "")
        if not isinstance(url, str) or not url.strip() or not isinstance(key, str):
            return {"ok": False, "message": "请填写有效的 base_url 和 api_key"}
        url = url.strip()
        key = key.strip()
        if not key:
            # 网页端不持有已存密钥，留空时取该提供商已保存的值——仅限表单 base_url
            # 与已存提供商端点一致：任意指向第三方主机的表单值若也能借用已存密钥，
            # 等于把明文 key 发到任意外部服务（鉴权会话内一次点击即外泄）
            saved = ctx.config.find_provider(str(data.get("provider_id") or "")) or {}
            saved_url = _norm_url(saved.get("base_url"))
            saved_key = str(saved.get("api_key") or "")
            if saved_key:
                if saved_url and _norm_url(url) == saved_url:
                    key = saved_key
                else:
                    return {"ok": False, "message": "端点与已存提供商不一致，请显式填写 api_key"}
        try:
            from openai import OpenAI

            with OpenAI(base_url=ctx.host.models.normalize_base_url(url), api_key=key or "no-key",
                        timeout=15, max_retries=0) as client:
                ids = []
                seen = set()
                for model in client.models.list().data:
                    mid = model.id
                    if not isinstance(mid, str):
                        continue
                    mid = mid.strip()
                    if mid and mid not in seen:
                        seen.add(mid)
                        ids.append(mid)
            return {"ok": True, "models": ids}
        except Exception:
            return {"ok": False, "message": "获取模型失败，请检查地址、密钥和网络"}

    @_idle_operation
    def _provider_delete(provider_id: str) -> dict:
        err = _session_op_guard()
        if err:
            return err
        try:
            ctx.config.remove_provider(provider_id)
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        ctx.config.save()
        llm = _llm()
        if llm is not None and hasattr(llm, "refresh_from_config"):
            llm.refresh_from_config(ctx.config)
        app = _app()
        if app is not None and hasattr(app, "bind_config"):
            app.bind_config(ctx.config)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": "提供商已删除", "model": ctx.config.active_model_name()}

    def _file_candidates(prefix, depth=1) -> dict:
        if ctx.host.files is None:
            return {"ok": False, "message": "宿主缺少 file 模块"}
        session = _session()
        selected_workspace = getattr(session, "workspace", root_workspace)
        depth = max(1, int(depth))
        depth = min(depth, getattr(ctx.host.files, "MAX_SCAN_DEPTH", 32))
        result = ctx.host.files.scan_candidates(str(prefix or ""), selected_workspace, depth=depth)
        items = result["items"]
        return {
            "ok": True,
            "items": [
                {**item, "path": item["path"], "referable": True}
                for item in items
            ],
            "more": result["more"],
            "depth": depth,
            "max_depth": getattr(ctx.host.files, "MAX_SCAN_DEPTH", 32),
            "count": len(items),
        }

    _FILE_PREVIEW_MAX_BYTES = 5 * 1024 * 1024
    _FILE_IMAGE_EXT = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
        ".webp": "image/webp", ".bmp": "image/bmp", ".svg": "image/svg+xml",
    }
    _FILE_TEXT_EXT = {
        ".txt", ".md", ".markdown", ".rst", ".log", ".json", ".yaml", ".yml", ".toml", ".ini",
        ".cfg", ".csv", ".py", ".js", ".ts", ".jsx", ".tsx", ".css", ".html", ".htm", ".xml",
        ".sql", ".sh", ".bat", ".ps1", ".c", ".h", ".cpp", ".hpp", ".java", ".kt", ".go", ".rs",
        ".rb", ".php", ".swift", ".vue", ".tex",
    }
    # 敏感目录黑名单：插件密钥(key.json)/附件/会话快照都在 .bawcode 下
    _FILE_PREVIEW_BLOCKED_DIRS = {".bawcode", ".git"}
    # 宿主主配置含 provider api_key，同样不进网页预览
    _FILE_PREVIEW_BLOCKED_PREFIXES = {("data", "config.json"), ("data", "config.example.json")}

    def _file_preview(ws_root: Path, raw: str) -> dict:
        """工作区文件预览读取：越界 403、不存在 404、超限 413、类型/编码不支持 415；
        图片/pdf base64 回传，文本 utf-8 直传（失败回退 gbk，再失败按不支持）"""
        p = Path(str(raw or "").strip().strip('"'))
        try:
            candidate = (p if p.is_absolute() else ws_root / p).resolve()
            rel = candidate.relative_to(ws_root)
        except (ValueError, OSError):
            return {"ok": False, "status": 403, "message": "路径超出工作区"}
        if set(rel.parts) & _FILE_PREVIEW_BLOCKED_DIRS:
            return {"ok": False, "status": 403, "message": "敏感目录禁止预览"}
        if rel.parts[:2] in _FILE_PREVIEW_BLOCKED_PREFIXES:
            return {"ok": False, "status": 403, "message": "宿主配置文件禁止预览"}
        if not candidate.is_file():
            return {"ok": False, "status": 404, "message": "文件不存在"}
        try:
            size = candidate.stat().st_size
        except OSError:
            return {"ok": False, "status": 404, "message": "文件不可读"}
        if size > _FILE_PREVIEW_MAX_BYTES:
            return {"ok": False, "status": 413, "message": "文件超过预览大小上限（5MB）"}
        ext = candidate.suffix.lower()
        name = candidate.name
        if ext in _FILE_IMAGE_EXT or ext == ".pdf":
            # stat 与读取间文件可能被删/占用/增长（Windows 文件锁常见），读取统一兜底
            try:
                blob = candidate.read_bytes()
            except OSError:
                return {"ok": False, "status": 404, "message": "文件不可读"}
            if len(blob) > _FILE_PREVIEW_MAX_BYTES:
                return {"ok": False, "status": 413, "message": "文件超过预览大小上限（5MB）"}
            data = base64.b64encode(blob).decode("ascii")
            if ext == ".pdf":
                return {"ok": True, "category": "pdf", "mime": "application/pdf", "name": name, "data": data}
            return {"ok": True, "category": "image", "mime": _FILE_IMAGE_EXT[ext], "name": name, "data": data}
        if ext in _FILE_TEXT_EXT or not ext:
            try:
                text = candidate.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                try:
                    text = candidate.read_text(encoding="gbk")
                except (UnicodeDecodeError, OSError):
                    return {"ok": False, "status": 415, "message": "不支持的文件编码"}
            except OSError:
                return {"ok": False, "status": 404, "message": "文件不可读"}
            return {"ok": True, "category": "text", "mime": "text/plain", "name": name, "data": text}
        return {"ok": False, "status": 415, "message": "不支持的文件类型"}

    @_idle_operation
    def _provider_refill(provider_id: str) -> dict:
        """按预置表重填该提供商未手动配置的模型参数（手动配置的保留）"""
        err = _session_op_guard()
        if err:
            return err
        if not ctx.config.find_provider(provider_id):
            return {"ok": False, "message": "提供商不存在"}
        summary = ctx.config.refill_preset_params(provider_id)
        updated = summary.get("updated") or []
        skipped = summary.get("skipped_manual") or []
        if not updated:
            return {
                "ok": True,
                "result": f"没有需要重填的模型（保留手动配置 {len(skipped)} 个）",
                "updated": [], "skipped": skipped,
            }
        ctx.config.save()
        llm = _llm()
        if llm is not None and hasattr(llm, "refresh_from_config"):
            llm.refresh_from_config(ctx.config)
        app = _app()
        if app is not None and hasattr(app, "bind_config"):
            app.bind_config(ctx.config)
        _broadcast({"t": "reset"})
        return {
            "ok": True,
            "result": f"已重填 {len(updated)} 个模型的预置参数（保留手动配置 {len(skipped)} 个）",
            "updated": updated, "skipped": skipped,
        }

    def _complete(prefix) -> dict:
        if not isinstance(prefix, str):
            return {"ok": False, "message": "prefix 须为字符串"}
        if ctx.host.commands is None:
            return {"ok": False, "message": "宿主缺少 commands 模块"}
        return {"ok": True, "items": ctx.host.commands.complete(prefix, config=ctx.config)}

    # ---- 设置面板：读取 / 保存（与 TUI /settings 同源，经 config 对象读写）----

    def _settings_get() -> dict:
        """汇总当前配置，按标签页组织返回给网页端"""
        cfg = ctx.config
        d = cfg.data or {}
        providers = cfg.providers() or []
        active_pid = d.get("active_provider_id", "")
        provider = cfg.find_provider(active_pid) or (providers[0] if providers else {})
        models = provider.get("models") or []
        active_mid = d.get("active_model_id", "")
        model_row = next((m for m in models if m.get("model_id") == active_mid), models[0] if models else {})
        model_entries = [
            {
                "model_name": row.get("model_name", ""),
                "provider_id": row.get("provider_id", ""),
                "model_id": row.get("model_id", ""),
                "modalities": ",".join(row.get("modalities") or ["text"]),
                "context_window": row.get("context_window", 0),
                "max_tokens": row.get("max_tokens", 0),
                "temperature": row.get("temperature", 1.0),
                "thinking_effort": row.get("thinking_effort", "none"),
            }
            for row in cfg.list_models()
        ]
        provider_entries = []
        for row in providers:
            entry = copy.deepcopy(row)
            entry["api_key_set"] = bool(entry.pop("api_key", ""))
            provider_entries.append(entry)
        # 插件列表 + 声明式配置（与 TUI 设置页"插件"标签对齐）
        plugins_list = []
        if ctx.host.plugins:
            for row in ctx.host.plugins.statuses():
                pid = row["id"]
                decls = ctx.host.plugins.declared_configs(pid)
                configs = []
                for d in decls:
                    current = ctx.host.plugins.get_setting(pid, d["key"], d.get("default"), cfg)
                    secret = _is_secret_key(d["key"])
                    configs.append({
                        "key": d["key"],
                        "label": d.get("label") or d["key"],
                        "type": d["type"],
                        "hint": d.get("hint") or "",
                        "default": "" if secret else d.get("default"),
                        "options": d.get("options"),
                        "min": d.get("min"),
                        "max": d.get("max"),
                        "current": "" if secret else current,
                        "secret": secret,
                        "is_set": bool(current) if secret else None,
                    })
                plugins_list.append({
                    "id": pid,
                    "name": row.get("name") or pid,
                    "description": row.get("description") or "",
                    "status": row["status"],
                    "error": row.get("error") or "",
                    "configs": configs,
                })
        return {
            "ok": True,
            "provider": {
                "providers": [{"provider_id": p.get("provider_id"), "name": p.get("name")} for p in providers],
                "entries": provider_entries,
                "active_provider_id": active_pid,
                "provider_id": provider.get("provider_id", ""),
                "provider_name": provider.get("name", ""),
                "api_key_set": bool(provider.get("api_key")),
                "base_url": provider.get("base_url", ""),
                "balance_url": provider.get("balance_url", ""),
                "temperature": provider.get("temperature", 1.0),
                "default_model_id": provider.get("default_model_id", ""),
                "models": [m.get("model_id") for m in models],
            },
            "model": {
                "active_model_name": cfg.model_name,
                "model_id": model_row.get("model_id", ""),
                "modalities": ",".join(model_row.get("modalities") or ["text"]),
                "context_window": model_row.get("context_window", 0),
                "max_tokens": model_row.get("max_tokens", 0),
                "temperature": model_row.get("temperature", 1.0),
                "thinking_effort": model_row.get("thinking_effort", "none"),
                "task_plan": (cfg.task_models() or {}).get("plan", ""),
                "task_code": (cfg.task_models() or {}).get("code", ""),
                "task_review": (cfg.task_models() or {}).get("review", ""),
                "model_names": cfg.list_model_names() or [],
                "entries": model_entries,
            },
            # 系统/快捷键：字段清单与当前值由宿主 settings 服务按
            # data/settings_schema.json 声明生成（与 TUI /settings 同源）
            "system": {
                "fields": [
                    {
                        "key": f["key"],
                        "label": f.get("label") or f["key"],
                        "type": f["type"],
                        "hint": f.get("hint") or "",
                        "options": f.get("options"),
                        "min": f.get("min"),
                        "max": f.get("max"),
                        "current": f.get("current"),
                    }
                    for f in ctx.host.settings.fields("system", cfg)
                ],
            },
            "shortcuts": {
                "fields": [
                    {
                        "key": f["key"],
                        "label": f.get("label") or f["key"],
                        "hint": f.get("hint") or "",
                        "current": _shortcut_text(f.get("current")),
                    }
                    for f in ctx.host.settings.fields("shortcuts", cfg)
                ],
            },
            "plugins": plugins_list,
        }

    def _settings_save(data: dict) -> dict:
        """网页端提交设置：写入 config.data 并 save + apply_active"""
        cfg = ctx.config
        d = cfg.data or {}
        section = str(data.get("section") or "")
        values = data.get("values") or {}
        if not isinstance(values, dict):
            return {"ok": False, "message": "values 须为对象"}

        if section == "provider":
            pid = str(values.get("provider_id") or "").strip()
            if not pid:
                return {"ok": False, "message": "provider_id 不能为空"}
            existing = cfg.find_provider(pid) or {}
            models_after = None
            if "models" in values:
                ids = values["models"]
                if not isinstance(ids, list) or any(not isinstance(mid, str) or not mid.strip() for mid in ids):
                    return {"ok": False, "message": "models 须为非空字符串 ID 列表"}
                before = {m["model_id"]: m for m in existing.get("models") or []}
                models_after = [copy.deepcopy(before.get(mid, {"model_id": mid})) for mid in ids]
            provider = dict(existing)
            provider["provider_id"] = pid
            for key in ("api_key", "base_url", "balance_url", "temperature", "default_model_id"):
                if key in values:
                    # 网页端拿不到已存密钥，空值表示不修改
                    if key == "api_key" and not str(values[key] or "").strip() and existing:
                        continue
                    provider[key] = values[key]
            if "provider_name" in values:
                provider["name"] = str(values["provider_name"] or pid)
            cfg.save_provider_from_form(provider, models_after=models_after)
            if models_after == []:
                saved = cfg.find_provider(pid)
                saved["models"] = []
                saved["default_model_id"] = ""
                if d.get("active_provider_id") == pid:
                    d["active_model_id"] = ""
            active = str(values.get("active_provider_id") or pid)
            if cfg.find_provider(active):
                d["active_provider_id"] = active
                if not cfg.provider_model_ids(active):
                    d["active_model_id"] = ""
            cfg.apply_active()

        elif section == "model":
            select_model = str(values.get("select_model") or "").strip()
            row = cfg.find_model(select_model) if select_model else None
            if row:
                updates = {}
                if "model_id" in values:
                    updates["model_id"] = str(values["model_id"]).strip()
                if "modalities" in values:
                    updates["modalities"] = [x.strip().lower() for x in str(values["modalities"]).split(",") if x.strip()]
                if "context_window" in values:
                    updates["context_window"] = int(float(values["context_window"]))
                if "max_tokens" in values:
                    updates["max_tokens"] = int(float(values["max_tokens"]))
                if "temperature" in values:
                    updates["temperature"] = float(values["temperature"])
                if "thinking_effort" in values:
                    updates["thinking_effort"] = str(values["thinking_effort"])
                cfg.update_model(row["provider_id"], row["model_id"], updates)
                d["active_provider_id"] = row["provider_id"]
                d["active_model_id"] = updates.get("model_id", row["model_id"])
            for task_key in ("task_plan", "task_code", "task_review"):
                v = str(values.get(task_key) or "").strip()
                if v:
                    cfg.set_task_model(task_key.replace("task_", ""), v)
            active_model = str(values.get("active_model_name") or "").strip()
            # row 未命中时 updates 未定义且 row 不可下标，必须随 row 联动
            if row and active_model == select_model:
                active_model = ctx.host.models.make_model_name(row["provider_id"], updates.get("model_id", row["model_id"]))
            if active_model:
                cfg.switch_model(active_model)
            cfg.apply_active()

        elif section == "system":
            # 按声明字段写回：类型转换/钳制/副作用（mode setter、log_level
            # 重初始化、workflow_active、font_size 双写等）在宿主模块内
            fields = {f["key"]: f for f in ctx.host.settings.fields("system", cfg)}
            for key, raw in values.items():
                field = fields.get(key)
                if field is not None:
                    ctx.host.settings.write_field(cfg, field, raw)

        elif section == "shortcuts":
            ui_cfg = d.setdefault("ui", {})
            for f in ctx.host.settings.fields("shortcuts", cfg):
                if f["key"] in values:
                    ui_cfg[f["key"]] = _shortcut_binding(values[f["key"]])

        elif section == "plugins":
            # 插件启停：{plugin_id: true/false}
            if ctx.host.plugins is None:
                return {"ok": False, "message": "宿主缺少 plugins 模块"}
            for pid, enabled in values.items():
                if not ctx.host.plugins.set_enabled(pid, bool(enabled), cfg):
                    return {"ok": False, "message": f"插件 {pid} 状态写入失败"}
            ctx.host.plugins.reload(cfg)

        elif section == "plugin_config":
            # 单个插件配置项写透：{plugin_id, key, value}
            if ctx.host.plugins is None:
                return {"ok": False, "message": "宿主缺少 plugins 模块"}
            pid = str(values.get("plugin_id") or "")
            key = str(values.get("key") or "")
            value = values.get("value")
            if not pid or not key:
                return {"ok": False, "message": "缺少 plugin_id 或 key"}
            secret = _is_secret_key(key)
            if secret and not str(value or "").strip():
                return {"ok": True, "result": f"{pid}.{key} 未修改"}
            try:
                val = ctx.host.plugins.set_setting(pid, key, value, cfg)
            except ValueError as e:
                return {"ok": False, "message": str(e)}
            return {"ok": True, "result": f"{pid}.{key} 已更新" if secret else f"{pid}.{key} = {val}"}

        else:
            return {"ok": False, "message": f"未知设置分区: {section}"}

        cfg.save()
        # 同步 LLM 与 UI
        llm = _llm()
        if llm is not None and hasattr(llm, "refresh_from_config"):
            llm.refresh_from_config(cfg)
        app = _app()
        if app is not None and hasattr(app, "bind_config"):
            app.bind_config(cfg)
        _broadcast({"t": "reset"})
        return {"ok": True, "result": f"设置已保存（{section}）"}

    def _op_command(line: str) -> dict:
        if ctx.host.commands is None:
            return {"ok": False, "message": "宿主缺少 commands 模块"}
        line = (line or "").strip()
        if not line.startswith("/"):
            return {"ok": False, "message": "命令须以 / 开头"}
        head = line.split()[0].lower()
        if head in _CMD_BLOCKED:
            return {"ok": False,
                    "message": f"{head} 需要终端交互，远程不可用（对应功能请用网页侧栏面板）"}
        if head == "/workflow" and "edit" in [p.lower() for p in line.split()[1:]]:
            return {"ok": False, "message": "工作流编辑器在宿主机浏览器打开（本地 WebUI），远程会话不可用"}
        if head in _CMD_BUSY_BLOCKED and _busy():
            return {"ok": False, "message": "回合进行中：请先停止，或发送新消息按设置中断/排队后再操作"}
        if head in _CMD_BUSY_BLOCKED:
            return ctx.run_when_idle(lambda: _execute_command(line))
        return _execute_command(line)

    def _execute_command(line: str) -> dict:
        head = line.split()[0].lower()
        session, err = _require_session()
        if err:
            return err
        runner = _runner()
        app = _app()
        cctx = {"llm": getattr(runner, "llm", None), "session": session, "config": ctx.config, "app": app}
        before = len(session.messages)
        origin_id = str(getattr(session, "session_id", "") or "")
        try:
            result = ctx.host.commands.execute(line, cctx)
        except Exception as e:
            return {"ok": False, "message": f"命令执行异常: {e}"}
        # 命令反馈多数经 _echo 写入会话 system 消息；部分 handler 返回说明文本
        payload: dict[str, Any] = {"ok": True}
        if str(getattr(session, "session_id", "") or "") == origin_id:
            echoed = [str(m.get("content") or "") for m in session.messages[before:]
                      if m.get("role") == "system"]
            payload["output"] = "\n".join(t for t in echoed if t)
        else:
            # 执行期间切换过会话：旧切片已指向别的会话，结果只走 result 不回读会话
            ctx.log.info("命令 %s 执行期间会话已切换（%s → %s），跳过输出回读",
                         head, origin_id, getattr(session, "session_id", ""))
        if isinstance(result, str) and result.strip() and result != "EXIT":
            payload["result"] = result
        elif isinstance(result, dict):
            if result.get("reason") in ("unknown", "no_handler"):
                return {"ok": False, "message": f"未知命令: {head}"}
            payload["result"] = str(result)
        status = str(getattr(app, "status", "") or "")
        if status:
            payload["status"] = status
        _app_refresh(session)
        _broadcast({"t": "reset"})
        return payload

    # ---- HTTP 服务 ----

    def _make_login_token(expires: int, password: str) -> str:
        secret = str(st.key_data.get("key") or "").encode("utf-8")
        message = f"remote-login:{password}:{expires}".encode("utf-8")
        signature = hmac.new(secret, message, hashlib.sha256).hexdigest()
        return f"{expires}.{signature}"

    def _login_token_valid(token: str) -> bool:
        password = _login_password()
        if not password:
            return False
        expires_text, separator, signature = token.partition(".")
        if not separator or not expires_text.isdigit() or len(signature) != 64:
            return False
        expires = int(expires_text)
        if expires <= int(time.time()):
            return False
        expected = _make_login_token(expires, password)
        return hmac.compare_digest(expected.encode("ascii"), token.encode("utf-8"))

    def _key_expired() -> bool:
        """密钥是否过期：硬校验点（鉴权/SSE）逐次判定，不只依赖装载时的一次检查"""
        exp = str(st.key_data.get("expires_at") or "")
        try:
            return datetime.fromisoformat(exp) <= datetime.now()
        except (TypeError, ValueError):
            return True

    def _credential_valid(value: str) -> bool:
        if _key_expired():
            return False
        real = str(st.key_data.get("key") or "")
        if real and hmac.compare_digest(real.encode("utf-8"), value.encode("utf-8")):
            return True
        return _login_token_valid(value)

    def _hub_internal(handler) -> bool:
        """协调中心对实例的内部访问：只认内部密钥，且不作为浏览器在线证据"""
        secret = str((st.hub or {}).get("secret") or "")
        given = handler.headers.get(hubmod.INTERNAL_HEADER) or ""
        return bool(secret) and hmac.compare_digest(secret.encode("utf-8"), given.encode("utf-8"))

    def _check_auth(self) -> bool:
        if _hub_internal(self):
            return True
        params = parse_qs(urlparse(self.path).query)
        given = [value for name in ("key", "token") for value in params.get(name, [])]
        # 登录 cookie（HttpOnly，密码登录成功后下发；reload/重启后仍有效，改密码或 revoke 即失效）
        cookie_hdr = self.headers.get("Cookie", "")
        for part in cookie_hdr.split(";"):
            part = part.strip()
            if part.startswith(LOGIN_COOKIE + "="):
                given.append(part[len(LOGIN_COOKIE) + 1:])
                break
        ok = any(value and _credential_valid(value) for value in given)
        if ok:
            st.last_client_seen = time.monotonic()  # 鉴权请求即在线证据：SSE 断流时确认仍能推到页面
        return ok

    def _make_handler():
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # 静默：默认写 stderr 会刷 TUI；query 含密钥不落日志
                ctx.log.debug("http %s", (fmt % args).split("?", 1)[0])

            def _json(self, code, obj, extra_headers=None):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    for k, v in (extra_headers or ()):
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
                    pass  # 客户端中途断开（刷新/关页）：响应无处可送，静默丢弃

            def _deny(self):
                self._json(403, {"ok": False, "message": "鉴权 token 无效或已过期"})

            def _login(self):
                data = self._body()
                if data is _BODY_TOO_LARGE:
                    self._json(413, {"ok": False, "message": "请求体超过大小上限（16MB）"})
                    return
                if data is None:
                    self._json(400, {"ok": False, "message": "请求体不是合法 JSON"})
                    return
                now = time.monotonic()
                with st.lock:
                    if now < st.login_block_until:
                        wait = int(st.login_block_until - now) + 1
                        self._json(429, {"ok": False, "message": f"尝试次数过多，请 {wait} 秒后重试"})
                        return
                password = _login_password()
                if not password:
                    self._json(403, {"ok": False, "message": "尚未配置登录密码"})
                    return
                given = str(data.get("password") or "")
                if not hmac.compare_digest(password.encode("utf-8"), given.encode("utf-8")):
                    with st.lock:
                        st.login_fails = [t for t in st.login_fails if now - t < LOGIN_BLOCK_SECONDS]
                        st.login_fails.append(now)
                        if len(st.login_fails) >= LOGIN_MAX_FAILS:
                            st.login_block_until = now + LOGIN_BLOCK_SECONDS
                            st.login_fails.clear()
                    self._json(403, {"ok": False, "message": "密码错误"})
                    return
                with st.lock:
                    st.login_fails.clear()
                    st.login_block_until = 0.0
                token = _make_login_token(int(time.time()) + LOGIN_TTL, password)
                cookie = (f"{LOGIN_COOKIE}={token}; HttpOnly; Path=/; "
                          f"Max-Age={LOGIN_TTL}; SameSite=Lax")
                self._json(200, {"ok": True, "token": token},
                           extra_headers=[("Set-Cookie", cookie)])

            def _body(self):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > _JSON_BODY_MAX:
                        return _BODY_TOO_LARGE
                    raw = self.rfile.read(length) if length > 0 else b""
                    return json.loads(raw.decode("utf-8")) if raw else {}
                except (ValueError, json.JSONDecodeError, OSError):
                    return None

            def _upload(self):
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length <= 0 or length > upload_max_bytes + 1024 * 1024:
                        return None, "上传文件超过大小限制"
                    content_type = self.headers.get("Content-Type") or ""
                    match = re.search(r"boundary=([^;]+)", content_type)
                    if not match:
                        return None, "上传请求缺少 multipart boundary"
                    boundary = ("--" + match.group(1).strip().strip('"')).encode("utf-8")
                    raw = self.rfile.read(length)
                    parts = raw.split(boundary)
                    for part in parts:
                        if b"Content-Disposition:" not in part or b"filename=" not in part:
                            continue
                        head, sep, body = part.partition(b"\r\n\r\n")
                        if not sep:
                            continue
                        if body.endswith(b"\r\n"):
                            body = body[:-2]
                        header = head.decode("utf-8", errors="replace")
                        name_match = re.search(r'filename="([^"]*)"', header)
                        filename = Path(name_match.group(1) if name_match else "upload.txt").name
                        filename = filename.strip() or "upload.txt"
                        if len(body) > upload_max_bytes:
                            return None, "上传文件超过大小限制"
                        target = attachment_dir / f"{uuid.uuid4().hex[:12]}-{filename}"
                        tmp = target.with_name(target.name + ".tmp")
                        tmp.write_bytes(body)
                        tmp.replace(target)
                        rel = target.relative_to(root_workspace).as_posix()
                        return {"name": filename, "path": rel, "reference": ctx.host.files.quote_reference(rel)}, ""
                    return None, "上传请求中没有文件"
                except (OSError, ValueError) as exc:
                    return None, f"上传失败: {exc}"

            def do_GET(self):
                try:
                    self._route_get()
                except Exception as exc:
                    if urlparse(getattr(self, "path", "")).path == "/api/events":
                        raise  # SSE 自管响应流，补发 500 会破坏流式语义
                    ctx.log.warn("GET %s 处理异常: %r", urlparse(getattr(self, "path", "")).path, exc)
                    try:
                        self._json(500, {"ok": False, "message": f"服务器内部错误: {type(exc).__name__}"})
                    except Exception:
                        pass

            def _route_get(self):
                path = urlparse(self.path).path
                if path == "/favicon.ico":
                    self._json(404, {"ok": False})
                    return
                if path == "/api/auth":
                    self._json(200, {
                        "ok": True,
                        "authed": _check_auth(self),
                        "password_required": bool(_login_password()),
                    })
                    return
                if path == "/" or path == "/index.html":
                    # 页面静态放行（地址栏清洗/刷新后 URL 无密钥）：密钥门禁在 JS 启动时
                    # 经 /api/state 校验，无效则页内横幅提示；全部 API/SSE 仍强制校验
                    try:
                        html = page_path.read_bytes()
                    except OSError:
                        self._json(500, {"ok": False, "message": "页面文件缺失"})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(html)
                    return
                if not _check_auth(self):
                    self._deny()
                    return
                if path == "/api/state":
                    self._json(200, _snapshot())
                elif path == "/api/status":
                    # 轻量状态快照：页面高频轮询用（回合进行中也能刷新顶栏/会话条）
                    self._json(200, {"ok": True, **_status_fields(_session())})
                elif path == "/api/confirms":
                    self._json(200, {"ok": True, "pending": _pending_confirms()})
                elif path == "/api/asks":
                    self._json(200, {"ok": True, "asks": _pending_asks()})
                elif path == "/api/hlcss":
                    body = _hl_css().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/css; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/events":
                    self._do_events()
                elif path == "/api/sessions":
                    self._json(200, _sessions_listing())
                elif path == "/api/models":
                    self._json(200, _models_listing())
                elif path == "/api/tools":
                    self._json(200, _tools_listing())
                elif path == "/api/agents":
                    self._json(200, _agents_listing())
                elif path == "/api/skills":
                    self._json(200, _skills_listing())
                elif path == "/api/mcp":
                    self._json(200, _mcp_listing())
                elif path == "/api/plugins":
                    self._json(200, _plugins_listing())
                elif path == "/api/workflows":
                    self._json(200, _workflows_listing())
                elif path == "/api/bee":
                    self._json(200, _bee_listing())
                elif path == "/api/undo":
                    self._json(200, _undo_listing())
                elif path == "/api/commands":
                    self._json(200, _commands_listing())
                elif path == "/api/files":
                    params = parse_qs(urlparse(self.path).query)
                    allowed = {"prefix", "depth", "key", "token"}
                    unknown = [k for k in params if k not in allowed]
                    if unknown:
                        self._json(400, {
                            "ok": False,
                            "code": "unknown_param",
                            "message": f"未知参数: {', '.join(sorted(unknown))}（支持: prefix, depth）",
                        })
                        return
                    query = (params.get("prefix") or [""])[0]
                    try:
                        depth = int((params.get("depth") or ["1"])[0])
                    except ValueError:
                        depth = 1
                    self._json(200, _file_candidates(query, depth))
                elif path == "/api/tool_output":
                    # 按需回读外置工具输出完整正文（与 TUI 手动展开节点回读一致）；
                    # 仅限当前会话存储目录内的文件，read_persisted_content 自带越界校验
                    params = parse_qs(urlparse(self.path).query)
                    unknown = [k for k in params if k not in {"path", "key", "token"}]
                    if unknown:
                        self._json(400, {"ok": False, "message": f"未知参数: {', '.join(sorted(unknown))}"})
                        return
                    session = _session()
                    if session is None or ctx.host.files is None:
                        self._json(503, {"ok": False, "message": "会话未就绪"})
                        return
                    text = ctx.host.files.read_persisted_content(
                        getattr(session, "config", None),
                        getattr(session, "project_id", ""),
                        getattr(session, "session_id", ""),
                        (params.get("path") or [""])[0],
                    )
                    if text:
                        self._json(200, {"ok": True, "output": text})
                    else:
                        self._json(404, {"ok": False, "message": "外置输出不存在或不可读"})
                elif path == "/api/file":
                    # 工作区文件预览：图片/文本/pdf，超限与不支持类型由前端弹窗仅显文件名；
                    # 路径按 workspace 根归一化并拒绝越界（绝对路径/.. 均不允许出根）
                    params = parse_qs(urlparse(self.path).query)
                    unknown = [k for k in params if k not in {"path", "key", "token"}]
                    if unknown:
                        self._json(400, {"ok": False, "message": f"未知参数: {', '.join(sorted(unknown))}"})
                        return
                    session = _session()
                    ws_root = Path(getattr(session, "workspace", root_workspace)).resolve()
                    result = _file_preview(ws_root, (params.get("path") or [""])[0])
                    status = result.pop("status", None)
                    self._json(200 if status is None else status, result)
                elif path == "/api/settings":
                    self._json(200, _settings_get())
                else:
                    self._json(404, {"ok": False, "message": "not found"})

            def _do_events(self):
                internal = _hub_internal(self)
                client_q = queue.Queue(maxsize=400)
                client = (client_q, st.key_epoch)  # (队列, 密钥纪元)：revoke 时纪元变化即断开
                pool = st.hub_clients if internal else st.clients
                with st.lock:
                    pool.add(client)
                self.close_connection = True
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    hello = json.dumps({"t": "hello", "expires_at": st.key_data.get("expires_at", "")},
                                       ensure_ascii=False)
                    self.wfile.write(f"data: {hello}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while not st.shutdown_flag.is_set():
                        try:
                            raw = client_q.get(timeout=SSE_HEARTBEAT)
                        except queue.Empty:
                            raw = None
                        kicked = not internal and (client[1] != st.key_epoch or _key_expired())
                        if st.shutdown_flag.is_set() or kicked:
                            break
                        try:
                            if raw is None:
                                self.wfile.write(b": ping\n\n")
                            else:
                                self.wfile.write(f"data: {raw}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                            break
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    with st.lock:
                        pool.discard(client)
            def do_POST(self):
                try:
                    self._route_post()
                except Exception as exc:
                    ctx.log.warn("POST %s 处理异常: %r", urlparse(getattr(self, "path", "")).path, exc)
                    try:
                        self._json(500, {"ok": False, "message": f"服务器内部错误: {type(exc).__name__}"})
                    except Exception:
                        pass

            def _route_post(self):
                path = urlparse(self.path).path
                if path == "/api/login":
                    self._login()
                    return
                if path == "/api/logout":
                    cookie = f"{LOGIN_COOKIE}=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax"
                    self._json(200, {"ok": True}, extra_headers=[("Set-Cookie", cookie)])
                    return
                if path.startswith("/internal/"):
                    if not _hub_internal(self):
                        self._json(403, {"ok": False, "message": "内部密钥无效"})
                        return
                    data = self._body()
                    if path != "/internal/presence":
                        self._json(404, {"ok": False, "message": "not found"})
                        return
                    if data is _BODY_TOO_LARGE:
                        self._json(413, {"ok": False, "message": "请求体超过大小上限（16MB）"})
                        return
                    if not isinstance(data, dict):
                        self._json(400, {"ok": False, "message": "请求体不是合法 JSON"})
                        return
                    try:
                        viewers, browsers = int(data.get("viewers") or 0), int(data.get("browsers") or 0)
                    except (TypeError, ValueError):
                        self._json(400, {"ok": False, "message": "viewers/browsers 须为整数"})
                        return
                    st.hub_online = bool(data.get("online"))
                    st.hub_viewers, st.hub_browsers = max(viewers, 0), max(browsers, 0)
                    st.hub_presence_at = time.monotonic()
                    self._json(200, {"ok": True})
                    return
                if not _check_auth(self):
                    self._deny()
                    return
                if path == "/api/upload":
                    result, error = self._upload()
                    self._json(200 if result else 400, {"ok": bool(result), **(result or {"message": error})})
                    return
                data = self._body()
                if data is _BODY_TOO_LARGE:
                    self._json(413, {"ok": False, "message": "请求体超过大小上限（16MB）"})
                    return
                if data is None:
                    self._json(400, {"ok": False, "message": "请求体不是合法 JSON"})
                    return
                if path == "/api/send":
                    text = str(data.get("text") or "").strip()
                    if not text:
                        self._json(400, {"ok": False, "message": "空消息"})
                        return
                    mode = str(data.get("mode") or "").strip().lower()
                    if mode not in ("", "inject", "queue"):
                        self._json(400, {"ok": False, "message": "mode 须为 inject 或 queue"})
                        return
                    self._json(200, {"ok": True, **_send_message(text, mode)})
                elif path in ("/api/stop", "/api/turn/interrupt"):
                    runner = _runner()
                    if runner is None:
                        self._json(200, {"ok": False, "message": "调度器未就绪"})
                        return
                    interrupt = getattr(runner, "interrupt_turn", None)
                    if not callable(interrupt):
                        self._json(200, {"ok": False, "message": "运行时不支持中断"})
                        return
                    if not interrupt():
                        self._json(200, {"ok": False, "message": "当前空闲，无在途回合"})
                        return
                    self._json(200, {"ok": True, "result": "已请求中断在途回合（保留已记录上下文）"})
                elif path == "/api/turn/retry":
                    app = _app()
                    retry_gate = getattr(app, "request_llm_retry", None) if app is not None else None
                    runner = _runner()
                    # 忙态：错误等待闸正在等待，触发重试同一请求
                    if runner is not None and getattr(runner, "busy", False):
                        if callable(retry_gate) and retry_gate():
                            self._json(200, {"ok": True, "result": "已触发重试"})
                        else:
                            self._json(200, {"ok": False, "message": "当前无等待重试的错误"})
                        return
                    # 空闲但存在失败挂起回合：用保留的原任务重发新回合
                    pending = getattr(runner, "pending_failed_turn", None) if runner is not None else None
                    failed_text = str(getattr(app, "last_failed_text", "") or "") if app is not None else ""
                    if pending and failed_text:
                        start = getattr(runner, "start", None)
                        if callable(start) and start(failed_text):
                            self._json(200, {"ok": True, "result": "已用保留的任务重发新回合"})
                            return
                    self._json(200, {"ok": False, "message": "当前无可重试的失败回合"})
                elif path == "/api/confirm":
                    cid = str(data.get("id") or "")
                    action = str(data.get("action") or "").lower()
                    if action not in ("allow_once", "allow_always", "deny", "reject"):
                        self._json(400, {"ok": False, "message": "action 须为 allow_once/allow_always/deny"})
                        return
                    with st.lock:
                        item = next((c for c in st.confirms if c["id"] == cid), None)
                        if item is None or item["event"].is_set():
                            self._json(200, {"ok": False, "message": "确认请求不存在或已处理"})
                            return
                        item["response"] = {"action": action, "reason": str(data.get("reason") or "")}
                        item["event"].set()
                    _broadcast({"t": "confirm_done", "id": cid, "action": action})
                    self._json(200, {"ok": True})
                elif path == "/api/ask":
                    aid = str(data.get("id") or "")
                    status = str(data.get("status") or "answer").lower()
                    with st.lock:
                        item = next((a for a in st.asks if a["id"] == aid), None)
                    if item is None or item["event"].is_set():
                        self._json(200, {"ok": False, "message": "询问请求不存在或已回答"})
                        return
                    if status == "declined":
                        response = {"status": "declined"}
                    elif status == "answer":
                        index = data.get("index")
                        titles = [str(o.get("title") or "") for o in item["options"]]
                        answer = str(data.get("answer") or "").strip()
                        if isinstance(index, int) and 0 <= index < len(titles):
                            response = {"status": "answer", "index": index, "answer": titles[index]}
                        elif answer:
                            response = {"status": "answer", "answer": answer}
                        else:
                            self._json(400, {"ok": False, "message": "回答内容不能为空"})
                            return
                    else:
                        self._json(400, {"ok": False, "message": "status 须为 answer/declined"})
                        return
                    with st.lock:
                        if item["event"].is_set():  # 别的端同时回答：后到者不覆盖
                            taken = False
                        else:
                            item["response"] = response
                            item["event"].set()
                            taken = True
                    if not taken:
                        self._json(200, {"ok": False, "message": "询问请求不存在或已回答"})
                        return
                    _broadcast({"t": "ask_done", "id": aid, "action": status})
                    self._json(200, {"ok": True})
                elif path == "/api/session/new":
                    self._json(200, _op_session_new())
                elif path == "/api/session/clear":
                    self._json(200, _op_session_clear())
                elif path == "/api/session/rename":
                    self._json(200, _op_session_rename(str(data.get("title") or "")))
                elif path == "/api/session/switch":
                    self._json(200, _op_session_switch(str(data.get("id") or "")))
                elif path == "/api/session/delete":
                    self._json(200, _op_session_delete(str(data.get("id") or "")))
                elif path == "/api/model/switch":
                    self._json(200, _op_model_switch(str(data.get("name") or "")))
                elif path == "/api/provider/models":
                    self._json(200, _provider_models(data))
                elif path == "/api/provider/delete":
                    self._json(200, _provider_delete(str(data.get("provider_id") or "")))
                elif path == "/api/provider/refill":
                    self._json(200, _provider_refill(str(data.get("provider_id") or "")))
                elif path == "/api/complete":
                    self._json(200, _complete(data.get("prefix", "")))
                elif path == "/api/mode":
                    self._json(200, _op_mode(str(data.get("mode") or "")))
                elif path == "/api/workflow/switch":
                    self._json(200, _op_workflow_switch(str(data.get("name") or "")))
                elif path == "/api/workflow/save":
                    self._json(200, _op_workflow_save(data))
                elif path == "/api/workflow/delete":
                    self._json(200, _op_workflow_delete(str(data.get("name") or "")))
                elif path == "/api/agent/save":
                    self._json(200, _op_agent_save(data))
                elif path == "/api/agent/delete":
                    self._json(200, _op_agent_delete(str(data.get("id") or ""), bool(data.get("confirm"))))
                elif path == "/api/bee/control":
                    self._json(200, _op_bee_control(str(data.get("action") or "")))
                elif path == "/api/bee/message":
                    self._json(200, _op_bee_message(str(data.get("text") or "")))
                elif path == "/api/bee/rule":
                    self._json(200, _op_bee_rule(str(data.get("escalation_id") or ""), str(data.get("answer") or "")))
                elif path == "/api/undo":
                    which = data.get("which", "last")
                    checkpoint = data.get("checkpoint")
                    if which != "last":
                        if isinstance(which, bool) or not (type(which) is int or isinstance(which, str) and which.isdigit()):
                            self._json(400, {"ok": False, "message": "which 须为 last 或正整数"})
                            return
                        which = int(which)
                        if which <= 0:
                            self._json(400, {"ok": False, "message": "which 须为 last 或正整数"})
                            return
                    if checkpoint is not None:
                        if isinstance(checkpoint, bool) or not (type(checkpoint) is int or isinstance(checkpoint, str) and checkpoint.isdigit()):
                            self._json(400, {"ok": False, "message": "checkpoint 须为正整数"})
                            return
                        checkpoint = int(checkpoint)
                        if checkpoint <= 0:
                            self._json(400, {"ok": False, "message": "checkpoint 须为正整数"})
                            return
                    self._json(200, _op_undo(which, checkpoint))
                elif path == "/api/command":
                    self._json(200, _op_command(str(data.get("line") or "")))
                elif path == "/api/settings":
                    self._json(200, _settings_save(data))
                else:
                    self._json(404, {"ok": False, "message": "not found"})

        return Handler

    def _listen(host: str, candidate: int) -> ThreadingHTTPServer:
        httpd = _Server((host, candidate), _make_handler(), ctx.log)
        st.httpd = httpd
        st.shutdown_flag.clear()
        st.thread = threading.Thread(
            target=st.httpd.serve_forever, kwargs={"poll_interval": 0.5},
            daemon=True, name="remote-control-http",
        )
        st.thread.start()
        return httpd

    def _adopt_key(key) -> None:
        if not isinstance(key, dict) or not key.get("key") or key.get("key") == st.key_data.get("key"):
            return
        st.key_data = key
        st.key_epoch += 1
        try:
            (ctx.storage_dir() / "key.json").write_text(
                json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _hub_status() -> dict:
        s = _status_fields(_session())
        bee, tokens = s.get("bee") or {}, s.get("tokens") or {}
        with st.lock:
            pending, asks = len(st.confirms), len(st.asks)
        return {
            "busy": bool(s.get("busy")), "status": str(s.get("status") or ""),
            "phase": str(s.get("phase") or ""), "model": str(s.get("model") or ""),
            "mode": str(s.get("mode") or ""), "mode_label": str(s.get("mode_label") or s.get("mode") or ""),
            "session_title": str((s.get("session") or {}).get("title") or ""),
            "pending": pending, "asks": asks, "bee_active": bool(bee.get("active")),
            "bee_escalations": int(bee.get("escalations") or 0),
            "context_tokens": int(tokens.get("context_tokens") or 0),
            "context_window": int(tokens.get("context_window") or 0),
        }

    def _hub_join():
        """接入协调中心（不存在则拉起）并注册本实例；成功返回协调中心信息，失败返回 None"""
        nonlocal port
        info = hubmod.ensure(hub_dir, port, bind, hub_idle, st.key_data, _login_password(),
                             Path(ctx.dir) / "web")
        if info is None:
            return None
        code, data = hubmod.register(info, {
            "instance_id": st.instance_id, "pid": os.getpid(),
            "port": st.httpd.server_address[1] if st.httpd is not None else 0,
            "name": instance_name, "workspace": str(root_workspace), "started_at": started_at,
            "password": _login_password(), "protocol": hubmod.PROTOCOL, "status": _hub_status(),
        })
        if code != 200 or not data.get("ok"):
            ctx.log.warn("向协调中心注册失败（HTTP %s）: %s", code, data.get("message") or "")
            return None
        st.hub = info
        port = int(info.get("port") or port)
        _adopt_key(data.get("key"))
        return info

    def _hb_loop() -> None:
        """周期心跳：上报状态摘要、回读浏览器在线；协调中心失联后退避重连并重新注册"""
        nonlocal pushed_password
        backoff = 1.0
        while True:
            if st.hb_stop.wait(HUB_HEARTBEAT if st.hub is not None else backoff):
                return
            info = st.hub
            if info is None:
                if st.httpd is not None and _hub_join() is not None:
                    backoff = 1.0
                else:
                    backoff = min(backoff * 2.0, 15.0)
                continue
            code, data = hubmod.heartbeat(info, st.instance_id, _hub_status())
            if code == 200 and data.get("ok"):
                backoff = 1.0
                st.hub_online = bool(data.get("online"))
                st.hub_viewers = int(data.get("viewers") or 0)
                st.hub_browsers = int(data.get("browsers") or 0)
                st.hub_presence_at = time.monotonic()
                _adopt_key(data.get("key"))
                current = _login_password()
                if current != pushed_password:
                    pushed_password = current
                    hubmod.set_password(info, current)
                continue
            st.hub, st.hub_online = None, False
            backoff = 1.0

    def _start_server() -> str:
        nonlocal port
        if st.httpd is not None:
            return "远程控制服务已在运行"
        if multi_instance:
            try:
                _listen("127.0.0.1", 0)
            except OSError as e:
                ctx.log.warn("实例服务启动失败: %s", e)
            if st.httpd is not None:
                joined = _hub_join()
                if joined is not None:
                    st.hb_stop.clear()
                    st.hb_thread = threading.Thread(target=_hb_loop, daemon=True, name="remote-control-hub")
                    st.hb_thread.start()
                    ctx.log.info("已接入远程控制协调中心 %s:%s", joined.get("bind") or bind, port)
                    return _status_line()
                ctx.log.warn("协调中心不可用，remote-control 回退单实例直连模式")
                _stop_server()
        httpd = None
        last_err: Optional[Exception] = None
        for candidate in range(port, port + 10):
            try:
                httpd = _Server((bind, candidate), _make_handler(), ctx.log)
                if candidate != port:
                    ctx.log.info("端口 %s 被占用，远程控制改用 %s", port, candidate)
                    port = candidate
                break
            except OSError as e:
                last_err = e
                continue
        if httpd is None:
            st.httpd = None
            ctx.log.warn("HTTP 服务启动失败: %s", last_err)
            return f"远程控制服务启动失败: {last_err}（端口 %s-%s 均被占用）" % (port, port + 9)
        st.httpd = httpd
        st.shutdown_flag.clear()
        st.thread = threading.Thread(
            target=st.httpd.serve_forever, kwargs={"poll_interval": 0.5},
            daemon=True, name="remote-control-http",
        )
        st.thread.start()
        ctx.log.info("HTTP 服务已启动 %s:%s", bind, port)
        return _status_line()

    def _stop_server() -> str:
        httpd, thread = st.httpd, st.thread
        if httpd is None:
            return "远程控制服务未在运行"
        st.hb_stop.set()
        if st.hub is not None:
            hubmod.unregister(st.hub, st.instance_id)
            st.hub = None
            st.hub_online, st.hub_viewers, st.hub_browsers = False, 0, 0
        st.httpd = None
        st.thread = None
        st.shutdown_flag.set()
        _broadcast({"t": "bye"})  # 唤醒 SSE 等待，令其立刻退出
        try:
            httpd.shutdown()      # serve_forever 在独立线程，此处可安全阻塞等待
            httpd.server_close()
        except OSError as e:
            ctx.log.warn("HTTP 服务关闭异常: %s", e)
        if thread is not None:
            thread.join(timeout=3)
        ctx.log.info("HTTP 服务已停止")
        return "远程控制服务已停止"

    ctx.register_teardown(_stop_server)

    # ---- 斜杠命令 ----

    def _remote_list() -> str:
        if st.hub is None:
            return "当前为单实例直连模式，未接入协调中心。\n" + _status_line()
        code, data = hubmod.instances(st.hub)
        if code != 200 or not data.get("ok"):
            return "协调中心暂无响应（正在自动重连），稍后重试。"
        rows = ["  实例             PID     状态      当前会话",
                "  " + "-" * 62]
        for item in data.get("instances") or []:
            if not item.get("online"):
                state = "离线"
            elif item.get("pending") or item.get("asks"):
                state = "等待处理"
            elif item.get("busy"):
                state = "执行中"
            else:
                state = "空闲"
            mark = "*" if item.get("id") == st.instance_id else " "
            rows.append(f"{mark} {str(item.get('name') or '')[:16]:<16} "
                        f"{str(item.get('pid')):<7} {state:<8} {item.get('session_title') or '—'}")
        online = sum(1 for item in data.get("instances") or [] if item.get("online"))
        rows.append(f"\n共 {online} 个在线实例 · 协调中心 pid {st.hub.get('pid')} · "
                    f"浏览器{'在线' if st.hub_online else '不在线'}（* 为本实例）")
        return "\n".join(rows)

    def _cmd_remote(cctx, args):
        arg = (args or "").strip().lower()
        if arg == "on":
            return _start_server()
        if arg == "off":
            return _stop_server()
        if arg == "list":
            return _remote_list()
        if arg == "revoke":
            if st.hub is not None:
                code, data = hubmod.revoke(st.hub)
                if code != 200 or not data.get("ok"):
                    return "协调中心暂无响应，密钥未重置（稍后重试）"
                _adopt_key(data.get("key"))
            else:
                st.key_data = _load_or_create_key(revoke=True)
                st.key_epoch += 1
                _broadcast({"t": "kick"})  # 旧密钥连接将被断开，重连时 403
            ctx.notify("[远程控制] 密钥已重置，旧链接全部失效，新链接:")
            return _status_line()
        return _status_line()

    def _complete_remote(config, arg):
        items = [
            {"name": "/remote revoke", "hint": "重置密钥并使旧链接失效", "source": "arg", "callable": True},
            {"name": "/remote on", "hint": "启动远程控制服务", "source": "arg", "callable": True},
            {"name": "/remote off", "hint": "停止远程控制服务", "source": "arg", "callable": True},
            {"name": "/remote list", "hint": "查看同机全部 BAWCode 实例", "source": "arg", "callable": True},
        ]
        return [i for i in items if i["name"].lower().endswith((arg or "").lower())] or items

    ctx.register_command(
        "/remote",
        hint="远程控制：显示链接 / 同机实例列表 / 重置密钥 / 启停服务",
        usage="/remote [revoke|on|off|list]",
        handler=_cmd_remote,
        completer=_complete_remote,
    )

    # ---- 启动 ----

    if ctx.settings.get("enabled", True):
        result = _start_server()
        # 日志不落完整链接：首行含 ?key= 明文密钥，日志文件/终端回卷即长期泄漏面
        if st.httpd is not None:
            ctx.log.info("remote-control 装载完成: 服务 %s:%s 已启动（完整链接用 /remote 查看）", bind, port)
        else:
            ctx.log.info("remote-control 装载完成: %s", result.splitlines()[0] if result else "")
    else:
        ctx.log.info("remote-control 服务按配置关闭（enabled=false），/remote on 可手动启动")
