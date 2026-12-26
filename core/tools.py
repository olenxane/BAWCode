#工具的具体实现：文件读写与编辑、终端命令与程序调用、内容搜索、网页抓取、计划与步骤、关键词记忆、技能加载、computer-use 外部接口
import base64
import difflib
import glob as glob_lib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import List, Optional, Tuple, Union

from core import hooks
from core import memory as memory_mod
from core import policy
from core import proc
from core import register
from core import scheduler as scheduler_mod
from core import shells
from core import snapshot
from core import toolstore
from core.log import get_logger

log = get_logger("tools")

# 子进程默认超时
DEFAULT_TIMEOUT = 320
MAX_TIMEOUT = 3200


class CommandOutput(str):
    """命令文本及执行元数据。

    保持 str 接口，已有工具调用方仍可直接显示、判断或序列化返回文本；
    消息入库前另外读取真实退出码和原始输出，避免从输出中的任意数字猜测执行状态。
    """

    exit_code: int | None
    output_text: str
    exit_status: str

    def __new__(cls, text: str, exit_code=None, output_text=None, exit_status="未知"):
        result = super().__new__(cls, text)
        result.exit_code = exit_code
        result.output_text = text if output_text is None else output_text
        result.exit_status = exit_status
        return result


# 文件工具输出防护参数
_READ_MAX_LINES = 2200       # read 单次返回行数上限，防大文件拖爆上下文，续读用 offset 分页
_READ_MAX_LINE_CHARS = 1600  # read 单行字符上限，防超长单行炸上下文


def _max_tool_timeout() -> int:
    """超时上限"""
    try:
        session = memory_mod.get_session()
        data = getattr(getattr(session, "config", None), "data", None) or {}
        value = int((data.get("tools") or {}).get("max_timeout") or 0)
        return value if value >= 1 else MAX_TIMEOUT
    except Exception:
        return MAX_TIMEOUT


def _clamp_timeout(value) -> int:
    """超时参数钳制到 [1, 上限]，非法值回退默认"""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(1, min(seconds, _max_tool_timeout()))


def _console_output_encoding() -> str:
    """控制台输出代码页"""
    if sys.platform == "win32":
        try:
            import ctypes

            cp = ctypes.windll.kernel32.GetConsoleOutputCP()
            if cp:
                return f"cp{cp}"
        except Exception:
            pass
    return "utf-8"


def _session():
    return memory_mod.get_session()


def _covers_trash(path: Path, trash: Path) -> bool:
    """目标包含回收站目录时不可搬移，否则会自我嵌套"""
    try:
        path, trash = path.resolve(), trash.resolve()
    except OSError:
        pass
    if path == trash:
        return True
    try:
        trash.relative_to(path)
        return True
    except ValueError:
        return False


def _trash_result_text(moved, missing, skipped, failed, trash) -> str:
    """删除命令拦截结果：告知模型文件未真正删除，需用户 /clear-trash"""
    lines = [
        "删除命令已被安全策略拦截，文件没有真正删除，已移入项目回收站；"
        "用户需手动执行 /clear-trash 才会彻底删除。原命令未执行。",
        f"项目回收站: {trash}",
    ]
    for src, dest in moved:
        lines.append(f"- 已移入回收站: {src} -> {dest}")
    for path in missing:
        lines.append(f"- 未找到，跳过: {path}")
    for path in skipped:
        lines.append(f"- 跳过，该目标包含回收站目录: {path}")
    for path, err in failed:
        lines.append(f"- 移入回收站失败: {path}: {err}")
    if not moved and not skipped and not failed:
        lines.append("- 未解析出可删除的目标")
    lines.append("删除文件请尽量使用 delete_file 工具")
    return "\n".join(lines)


def _join_argv(parts: List[str]) -> str:
    """按 shell 习惯拼接参数：含空白的参数加引号，保住删除目标边界"""
    return " ".join(f'"{p}"' if any(c.isspace() for c in p) else p for p in parts)


def _trash_delete_command(command: str, cwd: Optional[str], tool: str = "execute_command", shell: str = "") -> Optional[str]:
    """护栏开启时把删除命令的目标移入回收站；非删除类命令返回 None"""
    session = _session()
    config = getattr(session, "config", None)
    safety_cfg = (getattr(config, "data", None) or {}).get("security") or {}
    if not safety_cfg.get("delete_guard", True):
        return None
    shell_name = shells.resolve_name(shell)
    check = policy.analyze_delete(command, shell_name, strict=bool(safety_cfg.get("strict_delete_guard", True)))
    if check is None:
        return None
    if check.block:
        log.info("删除命令被拦截: %s", command)
        return check.block
    targets = check.targets
    log.info("删除命令被拦截，改为移入回收站: %s", command)
    base = Path(cwd) if cwd else Path.cwd()
    trash = snapshot.trash_base()
    moved, missing, skipped, failed = [], [], [], []
    seen = set()
    for raw in targets:
        pattern = str(raw).strip()
        if not pattern:
            continue
        literal = base / pattern
        matches = glob_lib.glob(str(literal))
        if not matches and not any(ch in pattern for ch in "*?["):
            matches = [str(literal)]
        for item in matches:
            try:
                path = Path(item).resolve()
            except OSError:
                continue
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            if not path.exists():
                missing.append(path)
                continue
            if _covers_trash(path, trash):
                skipped.append(path)
                continue
            snapshot.capture_before(path, tool=tool)
            try:
                dest = snapshot.move_to_trash(path)
            except (OSError, shutil.Error) as e:
                log.error("删除命令移入回收站失败 %s: %s", path, e)
                failed.append((path, e))
                continue
            moved.append((path, dest))
    return _trash_result_text(moved, missing, skipped, failed, trash)


def shell_syntax_issue(command: str, shell: str = "") -> str:
    """命令在当前执行器下不能安全执行的语法问题，返回可操作的提示；无问题返回空串"""
    name, _notice, error = _resolve_shell(shell)
    if error:
        return error
    return shells.syntax_issue(command, name)


def _with_notice(text: str, notice: str) -> str:
    """回退提示随结果回给模型：与结果同一条消息，避免模型误判命令没跑"""
    return f"{notice}\n{text}" if notice else text


_PS_ROUTE_NOTICE = (
    "注意：检测到 powershell 子调用，为避免 cmd.exe 解析嵌套引号破坏脚本，本次已改用 PowerShell 执行器直接执行。"
)


def _resolve_shell(shell: str) -> Tuple[str, str, str]:
    """解析执行器：返回 (执行器, 回退提示, 错误文本)

    未知名称是参数错误；已知执行器不可用时回退到 cmd.exe 并给出提示"""
    name = shells.resolve_name(shell)
    if not shells.is_valid(name):
        return name, "", (
            f"参数错误: shell 必须是 {'/'.join(shells.SHELL_NAMES)} 之一（当前: {shell}）"
        )
    if shells.available(name):
        return name, "", ""
    fallback = shells.CMD
    if not shells.available(fallback):
        return name, "", shells.unavailable_message(name)
    shown = shells.label(name)
    return fallback, (f"注意：执行器 {shown} 在本机不可用，本次命令已回退到 {shells.label(fallback)} 执行；"), ""


@register.register(
    name="execute_command",
    description=(
        "Run a shell command through the configured shell executor; stdout and "
        "stderr are merged in the result, and a non-zero exit code is reported "
        "with the output. The default executor is the session setting (cmd.exe "
        "unless the user changed it): write commands in that shell's syntax — "
        "check the session's shell note before using ';', '&&' or quoting. Pass shell="
        "'git_bash'|'powershell'|'cmd' for one call when another executor is "
        "needed. Use mode='background' for long-running commands. Prefer "
        "dedicated tools over shell commands "),
    usage="execute_command <command>",
    schema={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The command to execute, written in the selected shell's syntax",
            },
            "cwd": {
                "type": "string",
                "description": "Working directory, optional",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds, foreground mode only",
            },
            "mode": {
                "type": "string",
                "enum": ["foreground", "background"],
                "description": (
                    "foreground = wait for completion and return output directly; "
                    "background = return immediately, output goes to a file on disk "
                    "and the system notifies on completion (timeout is ignored)"
                ),
            },
            "shell": {
                "type": "string",
                "enum": list(shells.SHELL_NAMES),
                "description": (
                    "Executor for this call: git_bash (bash syntax), powershell "
                    "(Windows PowerShell 5.1), cmd (cmd.exe). Omit to use the "
                    "session default"
                ),
            },
        },
        "required": ["command"],
    },
)
def execute_command(
    command: str,
    cwd: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
    mode: str = "foreground",
    shell: str = "",
) -> str:
    """终端命令调用：前台阻塞收输出，后台落盘+完成通知；按选定执行器直接启动"""
    shell_name, fallback_notice, shell_error = _resolve_shell(shell)
    if shell_error:
        return shell_error
    # powershell 子调用改道：候选脚本先按 PowerShell 预检，通过才换执行器，未过按 cmd 原样执行
    routed = False
    if shell_name == shells.CMD:
        script = shells.extract_embedded_powershell(command)
        if script is not None:
            gate = shells.syntax_issue(script, shells.POWERSHELL)
            if gate:
                log.warn("powershell 子调用预检未过，交 cmd 原样执行: %s", command)
            else:
                log.info("powershell 子调用改道 PowerShell 执行器直跑: %s", command)
                command = script
                shell_name = shells.POWERSHELL
                fallback_notice = "\n".join(n for n in (fallback_notice, _PS_ROUTE_NOTICE) if n)
                routed = True
    # 语法预检必须按回退后的执行器做：否则会用 bash 规则检查将交给 cmd 的命令；改道时已按 PowerShell 预检过
    issue = "" if routed else shells.syntax_issue(command, shell_name)
    if issue:
        log.warn("命令语法与执行器 %s 不匹配，已拦下: %s", shell_name, command)
        return f"{fallback_notice}\n{issue}".strip() if fallback_notice else issue
    nested_issue = "" if routed else shells.nested_execution_issue(command, shell_name)
    if nested_issue:
        log.warn("命令嵌套解释器结构存在外层展开风险，已拦下: %s", command)
        return f"{fallback_notice}\n{nested_issue}".strip() if fallback_notice else nested_issue
    trash_result = _trash_delete_command(command, cwd, shell=shell_name)
    if trash_result is not None:
        return f"{fallback_notice}\n{trash_result}".strip() if fallback_notice else trash_result
    argv, stdin_text, use_shell = shells.build_command(command, shell_name)
    if argv is None:
        return stdin_text
    timeout = _clamp_timeout(timeout)
    if str(mode or "").strip().lower() == "background":
        return _execute_command_background(command, cwd, argv, stdin_text, use_shell, shell_name, fallback_notice)
    log.info("执行命令[%s]: %s（cwd=%s timeout=%ds）", shell_name, command, cwd or "-", timeout)
    try:
        status, code, output = proc.run_capture(
            argv,
            cwd=cwd,
            env=shells.build_env(shell_name),
            use_shell=use_shell,
            stdin_text=stdin_text or "",
            timeout=timeout,
            cancel=proc.cancel_event(),
            encoding=_console_output_encoding(),
        )
    except OSError as e:
        log.error("命令执行失败: %s（%s）", e, command)
        return _with_notice(f"执行失败: {e}", fallback_notice)
    if status == "cancelled":
        log.warn("命令被回合中断: %s", command)
        return CommandOutput(
            _with_notice("命令已被中断（进程树已终止）", fallback_notice),
            output_text=output or "", exit_status="已中断",
        )
    if status == "timeout":
        log.warn("命令超时（>%ds）: %s", timeout, command)
        return CommandOutput(
            _with_notice(f"命令超时（>{timeout}s）", fallback_notice),
            output_text=output or "", exit_status="超时",
        )
    if code != 0:
        log.warn("命令退出码 %d: %s", code, command)
        return CommandOutput(
            _with_notice(f"命令退出码 {code}\n{output or ''}".strip(), fallback_notice), code, output or "",
        )
    log.debug("命令完成，输出 %d 字符", len(output or ""))
    # 无输出也要明说，便于模型与真失败（退出码非 0）区分
    text = _with_notice((output or "").strip() or "命令完成，无输出（退出码 0）。", fallback_notice)
    return CommandOutput(text, code, output or "")


# execute_command 后台执行：监视线程在进程退出后经 main 注册的 runner.notify 发起新回合通知

_bg_notifier = None  # Callable[[str], None]：main.py 启动 _AgentRunner 后注册 runner.notify
_bg_origin = threading.local()


def set_background_origin(turn_id: Optional[str]) -> None:
    """设置当前工具执行线程的回合来源，后台命令完成通知沿用该标识。"""
    _bg_origin.turn_id = turn_id


def set_background_notifier(fn) -> None:
    """注册后台任务完成通知通道"""
    global _bg_notifier
    _bg_notifier = fn


def _bg_output_file() -> Path:
    """后台输出文件：沿用外置存储目录 data/toolcalls/{project}/{session}/，无会话退项目根 data/bgtasks

    同秒多次后台调用会撞名：加进程内自增序号，保证每个任务独占输出文件。"""
    session = memory_mod.get_session()
    if session is not None:
        d = toolstore.store_dir(session.config, session.project_id, session.session_id)
    else:
        d = Path(__file__).resolve().parent.parent / "data" / "bgtasks"
    d.mkdir(parents=True, exist_ok=True)
    with _BG_SEQ_LOCK:
        _BG_SEQ[0] += 1
        seq = _BG_SEQ[0]
    return d / f"bg_{time.strftime('%H%M%S')}_{os.getpid()}_{threading.get_ident() % 10000}_{seq}.log"


_BG_SEQ = [0]
_BG_SEQ_LOCK = threading.Lock()


def _execute_command_background(command: str, cwd: Optional[str], argv, stdin_text: str, use_shell: bool, shell_name: str, notice: str = "") -> str:
    out_file = _bg_output_file()
    try:
        fh = open(out_file, "w", encoding=_console_output_encoding(), errors="replace")
    except OSError as e:
        return _with_notice(f"后台启动失败（输出文件不可写）: {e}", notice)
    started = time.monotonic()
    origin_turn_id = getattr(_bg_origin, "turn_id", None)
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            shell=use_shell,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            env=shells.build_env(shell_name),
        )
        if stdin_text and proc.stdin is not None:
            os.write(proc.stdin.fileno(), stdin_text.encode("utf-8", errors="replace"))
            proc.stdin.close()
    except OSError as e:
        if proc is not None and proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        fh.close()
        log.error("后台启动失败: %s（%s）", e, command)
        return _with_notice(f"后台启动失败: {e}", notice)
    task_id = out_file.stem
    threading.Thread(
        target=_bg_watch,
        args=(proc, fh, command, str(out_file), task_id, started, origin_turn_id),
        daemon=True,
        name=f"bawcode-bg-{task_id}",
    ).start()
    log.info("后台任务启动 id=%s pid=%s 执行器=%s 输出=%s", task_id, proc.pid, shell_name, out_file)
    text = _with_notice(
        f"已在后台启动（id={task_id} pid={proc.pid}，cwd={cwd or '当前目录'}）\n"
        f"输出文件: {out_file}\n"
        f"完成后系统会自动通知；期间也可随时用 read 查看该文件获取当前输出。",
        notice,
    )
    # 启动回执不代表执行完成，不能预填退出码 0。
    return CommandOutput(text, exit_status="尚未完成")


def _bg_watch(proc: subprocess.Popen, fh, command: str, out_file: str, task_id: str, started: float,
              origin_turn_id: Optional[str] = None) -> None:
    """后台监视线程：进程退出后关文件句柄并通知，无通道时仅落日志"""
    try:
        code = proc.wait()
    except Exception as exc:
        log.error("后台任务等待异常 id=%s: %r", task_id, exc)
        code = -1
    finally:
        try:
            fh.close()
        except Exception:
            pass
    elapsed = time.monotonic() - started
    note = (
        f"[后台任务完成] id={task_id}\n命令: {command}\n退出码: {code}（耗时 {elapsed:.1f}s）\n"
        f"输出文件: {out_file}\n请用 read 工具读取输出文件查看执行结果。"
    )
    fn = _bg_notifier
    if fn is None:
        log.info("后台任务完成（无通知通道，未投递）: id=%s 退出码=%s", task_id, code)
        return
    try:
        fn(note, origin_turn_id)
    except TypeError:
        # 兼容历史的一参通知回调。
        try:
            fn(note)
        except Exception as exc:
            log.error("后台任务通知投递失败 id=%s: %r", task_id, exc)
    except Exception as exc:
        log.error("后台任务通知投递失败 id=%s: %r", task_id, exc)


# ask_user：询问用户意见
# 交互经UI请求桥main._agent_turn_impl回合内绑定，回合末解绑；
# 后台线程（工作流实例/子代理）经 bind_thread_ask_bridge 绑线程级桥，互不覆盖

_ask_bridge = None  # Callable[[dict], dict]
_ask_bridge_local = threading.local()  # 线程级桥：仅后台实例线程可见

# 自动超时秒数：开关型配置，开启即固定 5 分钟
ASK_USER_TIMEOUT = 300


def set_ask_user_bridge(fn) -> None:
    """注册 ask_user 的 UI 交互桥"""
    global _ask_bridge
    _ask_bridge = fn


@contextmanager
def bind_thread_ask_bridge(fn):
    """ask_user桥：后台实例线程绑定自己的桥（捕获自身取消信号），退出恢复原值，不动全局绑定"""
    previous = getattr(_ask_bridge_local, "fn", None)
    _ask_bridge_local.fn = fn
    try:
        yield
    finally:
        _ask_bridge_local.fn = previous


def _current_ask_bridge():
    """ask_user 桥查找：线程绑定优先，未绑定的线程（主回合）读全局"""
    return getattr(_ask_bridge_local, "fn", None) or _ask_bridge


def _ask_user_timeout() -> int:
    """自动超时秒数：开关开启固定 5 分钟，数字配置 >0 视为开，关=0 禁用"""
    try:
        session = memory_mod.get_session()
        data = getattr(getattr(session, "config", None), "data", None) or {}
        raw = (data.get("tools") or {}).get("ask_user_timeout", True)
        if isinstance(raw, str):
            raw = raw.strip().lower() in ("true", "1", "on")
        return ASK_USER_TIMEOUT if raw else 0
    except Exception:
        return ASK_USER_TIMEOUT


@register.register(
    name="ask_user",
    description=(
        "Ask the user a clarifying question with selectable options; use when "
        "requirements are ambiguous or an approach needs confirmation. The user "
        "may also type a free-form answer"
    ),
    usage="ask_user <question> <options...>",
    schema={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to ask, one sentence",
            },
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short option label"},
                        "description": {"type": "string", "description": "What the option does, its consequence or rationale"},
                    },
                    "required": ["title"],
                },
                "description": "Candidate options, 2-4 recommended",
            },
        },
        "required": ["question", "options"],
    },
)
def ask_user(question: str, options: Optional[List[dict]] = None) -> str:
    """询问用户意见：弹概述+描述选项交互框，末位自由输入，超时自动跳过"""
    if not isinstance(question, str) or not question.strip():
        return "参数错误: question 不能为空"
    opts = []
    for o in options or []:
        if isinstance(o, dict) and str(o.get("title") or "").strip():
            opts.append({"title": str(o["title"]).strip(), "description": str(o.get("description") or "").strip()})
    if not opts:
        return "参数错误: options 至少需要一项（含 title）"
    bridge = _current_ask_bridge()
    if bridge is None:
        return "当前环境无交互通道，无法询问用户；请基于现有信息自行决策。"
    payload = {"question": question.strip(), "options": opts, "timeout": _ask_user_timeout()}
    try:
        result = bridge(payload)
    except Exception as exc:
        log.error("ask_user 交互桥异常: %r", exc)
        return f"询问用户失败: {exc}"
    if not isinstance(result, dict):
        return "用户未作出选择（交互中断），请基于现有信息继续。"
    status = str(result.get("status") or "")
    if status == "timeout":
        secs = int(result.get("timeout") or payload["timeout"] or 0)
        return f"超时：{secs}秒内用户未作出选择，已自动跳过。请基于现有信息继续推进。"
    if status == "declined":
        return "用户未作出选择，请基于现有信息继续推进。"
    if status == "cancelled":
        return "询问被取消（回合中断）。"
    answer = str(result.get("answer") or "").strip()
    if not answer:
        return "用户未提供有效选择，请基于现有信息继续。"
    idx = result.get("index")
    if isinstance(idx, int):
        return f"用户选择了: {answer}"
    return f"用户自行输入: {answer}"


# schedule：待机巡检（登记一个到点触发的任务，一次性或周期，时间满足时唤起回合）
# 单例——同时只允许一个巡检；内存态不持久化（实例重启即丢、不补触发）；
# 任务绑定创建时会话，会话切换自销。适合"后台下载/编译等长任务，Agent 待机后到点查看"

@register.register(
    name="schedule",
    description=(
        "Arm a single standby check-in: when a long-running background job "
        "is in flight, register a wake-up so you can go idle and get a "
        "turn injected at fire time to inspect progress. action='create' registers a "
        "one-shot (delay_minutes or run_at) or recurring (every_minutes) check-in; "
        "only ONE inspection may exist — a second create is rejected until you cancel "
        "the current one. action='list' shows it; action='cancel' "
        "removes it (id optional). Memory-only: lost on process restart, never "
        "replayed, bound to the current session"
    ),
    usage="schedule <action> [text] [delay_minutes|run_at|every_minutes|id]",
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "list", "cancel"],
                "description": "create=登记巡检; list=查看本会话巡检; cancel=取消（id 可省）",
            },
            "text": {
                "type": "string",
                "description": "Task content injected as the new turn's instruction when it fires (create only)",
            },
            "delay_minutes": {
                "type": "number",
                "description": "One-shot: fire after N minutes (mutually exclusive)",
            },
            "run_at": {
                "type": "string",
                "description": "One-shot: absolute local time 'YYYY-MM-DD HH:MM' (mutually exclusive)",
            },
            "every_minutes": {
                "type": "number",
                "description": "Recurring: fire every N minutes (mutually exclusive)",
            },
            "id": {
                "type": "string",
                "description": "Task id for cancel (optional, single slot)",
            },
        },
        "required": ["action"],
    },
)
def schedule(
    action: str,
    text: str = "",
    delay_minutes: float = 0,
    run_at: str = "",
    every_minutes: float = 0,
    id: str = "",
) -> str:
    """巡检入口：create 登记、list 查看、cancel 取消，委托 core.scheduler"""
    action = str(action or "").strip().lower()
    if action == "create":
        return scheduler_mod.create(text, run_at=run_at, delay_minutes=delay_minutes, every_minutes=every_minutes)
    if action == "list":
        return scheduler_mod.list_tasks()
    if action == "cancel":
        return scheduler_mod.cancel(id)
    return "参数错误: action 必须是 create/list/cancel"


# request_mode_switch：申请切换访问模式（纯交互，切换由用户面板批准）
# 主代理回合经 set_mode_bridge 绑全局桥，后台子代理任务线程经 bind_thread_mode_bridge 绑线程级桥，互不覆盖

_mode_bridge = None  # Callable[[dict], dict]
_bridge_local = threading.local()  # 线程级桥：仅后台子代理任务线程可见


def set_mode_bridge(fn) -> None:
    """注册模式切换申请桥：payload 进，result dict 出（主回合全局绑定）"""
    global _mode_bridge
    _mode_bridge = fn


@contextmanager
def bind_thread_mode_bridge(fn):
    """线程级模式切换桥：后台子代理在任务线程内申请切模式，退出恢复原值，不动全局绑定"""
    previous = getattr(_bridge_local, "fn", None)
    _bridge_local.fn = fn
    try:
        yield
    finally:
        _bridge_local.fn = previous


@register.register(
    name="request_mode_switch",
    description=(
        "Request the user to switch the session access mode (confirm/edit/auto/full) "
        "when the current mode blocks a command you deem necessary for the task. The "
        "user decides; on approval the mode takes effect immediately and you may retry the blocked call"
    ),
    usage="request_mode_switch <mode> <reason>",
    schema={
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": list(policy.MODES),
                "description": "Target access mode to switch to",
            },
            "reason": {
                "type": "string",
                "description": "Why the current mode blocks your work; one or two concrete sentences",
            },
        },
        "required": ["mode", "reason"],
    },
)
def request_mode_switch(mode: str, reason: str = "") -> str:
    """申请切换访问模式：经模式桥请用户裁决，批准后切换并落盘"""
    target = str(mode or "").strip().lower()
    if target == "manual":
        target = policy.MODE_CONFIRM
    if target not in policy.MODES:
        return f"参数错误: mode 必须是 {'/'.join(policy.MODES)}"
    note = " ".join(str(reason or "").split())
    if not note:
        return "参数错误: reason 不能为空（说明为何需要切换模式）"
    bridge = getattr(_bridge_local, "fn", None) or _mode_bridge
    if bridge is None:
        return "当前环境无交互通道，无法申请切换模式；请在现有权限内继续，并向用户说明所需模式。"
    try:
        result = bridge({"mode": target, "reason": note})
    except Exception as exc:
        log.error("模式切换申请桥异常: %r", exc)
        return f"申请切换模式失败: {exc}"
    if not isinstance(result, dict):
        return "模式切换申请未获处理（交互中断），当前模式不变。"
    detail = str(result.get("detail") or "")
    if result.get("approved"):
        label = policy.MODE_LABELS.get(target, target)
        return f"用户已批准切换到「{label}」模式，立即生效。{detail}可重试此前被拒的操作。"
    return f"用户未批准模式切换申请，当前模式不变；不要在本次任务中重复申请，改用其他可行方案或说明受阻原因。{detail}"


@register.register(
    name="read",
    description=(
        "Read a file. Text files come back with line-number prefixes; use the "
        "numbers to anchor edit_file. For large files, do NOT pull the whole file "
        "at once: read the first 100-200 lines to grasp the structure, then use "
        "offset/limit to read only the specific sections you need (80-200 lines "
        "at a time) - full-file reads are truncated and waste context. Each read "
        "registers the file baseline required before edit_file or positional "
        "write. Image files (png/jpg/jpeg/gif/webp/bmp) are returned as pictures "
        "you can see"
    ),
    usage="read <file_path> [offset] [limit]",
    schema={
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path of the file to read (image paths return the picture itself)",
            },
            "offset": {
                "type": "integer",
                "description": "1-based start line; omit to read from the beginning (text files only)",
            },
            "limit": {
                "type": "integer",
                "description": "Max number of lines to return; prefer 80-200 for targeted section reads instead of whole-file reads (text files only)",
            },
        },
        "required": ["file_path"],
    },
)
def read(file_path: str, offset: int = 0, limit: int = 0) -> Union[str, dict]:
    """读取文件内容，带行号前缀供 edit_file 锚定；offset/limit 可选按行分页；图片/音频按后缀分派回注多模态"""
    path = Path(file_path)
    suffix = path.suffix.lower()
    if suffix in memory_mod.IMAGE_SUFFIXES:
        return _read_image(path)
    if suffix in memory_mod.AUDIO_SUFFIXES:
        return _read_audio(path)
    log.debug("读取文件: %s offset=%s limit=%s", path, offset or "-", limit or "-")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        log.warn("读取失败，文件不存在: %s", path)
        return "找不到文件"
    except OSError as e:
        log.error("读取失败 %s: %s", path, e)
        return f"读取失败，发生错误: {e}"
    if b"\x00" in raw[:512]:
        log.warn("读取拒绝，二进制文件: %s", path)
        return "二进制文件，read 工具不适用"
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        log.warn("读取拒绝，UTF-32 编码文件: %s", path)
        return "二进制文件，read 工具不适用（检测到 UTF-32 编码标记）"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        log.warn("读取拒绝，UTF-16 编码文件: %s", path)
        return "二进制文件，read 工具不适用（检测到 UTF-16 编码标记）"
    text, _enc, _ok = _decode_best_effort(raw)
    toolstore.ledger_register(path, text, source="read")
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return "（空文件）"
    start = max(int(offset or 0), 1) - 1
    if start >= total:
        return f"offset 超出范围：文件共 {total} 行"
    end = start + int(limit) if int(limit or 0) > 0 else total
    capped = end - start > _READ_MAX_LINES
    if capped:
        end = start + _READ_MAX_LINES
    page_lines = []
    for t in lines[start:end]:
        if len(t) > _READ_MAX_LINE_CHARS:
            t = t[:_READ_MAX_LINE_CHARS] + f"…（本行超 {_READ_MAX_LINE_CHARS} 字符已截断）"
        page_lines.append(t)
    page = "\n".join(f"{n:>5}| {t}" for n, t in enumerate(page_lines, start=start + 1))
    if capped:
        return (
            f"[已截断：共 {total} 行，本次显示第 {start + 1}-{end} 行，"
            f"继续读取用 offset={end + 1}]\n{page}"
        )
    if start > 0 or end < total:
        return f"[第 {start + 1}-{min(end, total)} 行 / 共 {total} 行]\n{page}"
    return page


def _read_image(path: Path) -> Union[str, dict]:
    """read 的图片分支：返回 {"content", "images"}，执行层摘出 images 落为 API 数组形态 content"""
    sess = _session()
    cfg = getattr(sess, "config", None) if sess is not None else None
    if cfg is not None and not cfg.supports_vision:
        return "当前模型不支持视觉输入，图片内容无法查看"
    if not path.is_file():
        return f"图片不存在: {path}"
    size = path.stat().st_size
    if size > memory_mod._IMAGE_MAX_BYTES:
        return f"图片超过 {memory_mod._IMAGE_MAX_BYTES // (1024 * 1024)}MB 上限（当前 {size // 1024}KB）：请压缩后重试"
    kb = max(size // 1024, 1)
    log.info("读取图片: %s（%dKB）", path, kb)
    return {"content": f"已加载图片: {path}（{kb}KB），图片内容已随本结果提供", "images": [str(path)]}


def _read_audio(path: Path) -> Union[str, dict]:
    """read 的音频分支：返回 {"content", "audios"}，执行层摘出 audios 落为 API 数组形态 content"""
    sess = _session()
    cfg = getattr(sess, "config", None) if sess is not None else None
    if cfg is not None and not getattr(cfg, "supports_audio", False):
        return "当前模型不支持音频输入，音频内容无法读取"
    if not path.is_file():
        return f"音频不存在: {path}"
    ctx_cfg = (getattr(cfg, "data", {}) or {}).get("context", {}) if cfg is not None else {}
    max_mb = max(1, int(ctx_cfg.get("audio_max_mb", memory_mod._AUDIO_MAX_MB_DEFAULT) or memory_mod._AUDIO_MAX_MB_DEFAULT))
    max_bytes = max_mb * 1024 * 1024
    size = path.stat().st_size
    if size > max_bytes:
        return f"音频超过 {max_mb}MB 上限（当前 {size // 1024}KB）：请压缩或分段后重试"
    kb = max(size // 1024, 1)
    log.info("读取音频: %s（%dKB）", path, kb)
    return {"content": f"已加载音频: {path}（{kb}KB），音频内容已随本结果提供", "audios": [str(path)]}


@register.register(
    name="write",
    description=(
        "Write content to a file. With optional start_line: positional write that "
        "overwrites line-by-line starting at that line and keeps all other lines "
        "(appends when start_line is past EOF); positional writes require a prior "
        "read of the file, full overwrite does not. Parent directories are "
        "created as needed"
    ),
    usage="write <file_path> <content> [start_line]",
    schema={
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path of the file to write",
            },
            "content": {
                "type": "string",
                "description": "Content to write to the file",
            },
            "start_line": {
                "type": "integer",
                "description": (
                    "1-based line number; omit or 0 = overwrite the whole file. "
                    "When set, content overwrites lines from here (same line count as "
                    "content), all other lines are kept, and writing past EOF appends"
                ),
            },
        },
        "required": ["file_path", "content"],
    },
)
def write(file_path: str, content: str, start_line: int = 0) -> str:
    """写入文件；缺省整文件覆盖；start_line≥1 为位置写入，同 edit 门禁，其余行保留，越界追加"""
    path = Path(file_path)
    start_line = int(start_line or 0)
    if start_line < 0:
        return "start_line 须 ≥0（0/缺省=整文件覆盖，≥1=自该行起位置写入）"
    if start_line == 0:
        snapshot.capture_before(path, tool="write")
        if path.exists():
            if path.is_dir():
                return f"写入失败：{path} 是目录，不是文件"
            try:
                _old, is_crlf, enc, err, bom = _load_editable(path)
            except OSError as e:
                return f"读取失败，发生错误: {e}"
            if err:
                log.warn("写入中止: %s（%s）", path, err)
                return (
                    f"拒绝写入：{path} 含非文本字节（可能是二进制或 UTF-16/32 编码），已保持原文件不变；"
                    "如确需替换，请先 delete_file 再用 write 新建（新文件将使用 UTF-8）"
                )
            _written, serr = _save_editable_msg(path, content, is_crlf, enc, bom)
            if serr:
                return serr
            toolstore.ledger_register(path, content, source="write")
            log.info("写入文件: %s（%d字符，覆盖，编码 %s）", path, len(content), enc)
            suffix = f"（原编码 {enc} 已保留）" if enc != "utf-8" else ""
            return f"写入成功: {path}（{len(content)} 字符）{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        _written, serr = _save_editable_msg(path, content, os.linesep != "\n", "utf-8", False)
        if serr:
            return serr
        toolstore.ledger_register(path, content, source="write")
        log.info("写入文件: %s（%d字符，新建）", path, len(content))
        return f"写入成功: {path}（{len(content)} 字符）"
    if not content:
        return "位置写入的 content 不能为空"
    if not path.exists():
        return "找不到文件"
    refusal = toolstore.ledger_check(path)
    if refusal:
        log.warn("位置写入门禁拦截: %s", path)
        return refusal
    try:
        old_content, is_crlf, enc, err, _bom = _load_editable(path)
    except OSError as e:
        return f"读取失败，发生错误: {e}"
    if err:
        log.warn("写入中止: %s（%s）", path, err)
        return err
    lines = old_content.splitlines()
    new_lines = content.splitlines()
    idx = start_line - 1
    if idx > len(lines):
        return f"start_line 超出范围：文件共 {len(lines)} 行；从末尾追加请用 start_line={len(lines) + 1}"
    merged = lines[:idx] + new_lines + lines[idx + len(new_lines):]
    new_content = "\n".join(merged)
    if old_content.endswith("\n") or content.endswith("\n"):
        new_content += "\n"
    snapshot.capture_before(path, tool="write")
    _written, serr = _save_editable_msg(path, new_content, is_crlf, enc, _bom)
    if serr:
        return serr
    toolstore.ledger_register(path, new_content, source="write")
    total = len(new_content.splitlines())
    log.info("位置写入: %s 自第%d行起写入%d行（现%d行）", path, start_line, len(new_lines), total)
    return f"位置写入成功：自第 {start_line} 行起写入 {len(new_lines)} 行（文件现 {total} 行）"


@register.register(
    name="edit_file",
    description=(
        "Edit a file by replacing old_str with new_str. old_str must be copied "
        "verbatim from the file (exact indentation and whitespace) and be unique "
        "unless replace_all is true; include surrounding lines for context when needed. "
        "If no exact match exists, a line-anchored match tolerant of trailing "
        "whitespace is attempted automatically (leading indentation is never "
        "relaxed) and the success message says so; full-width punctuation "
        "variants are only hinted at on failure, never auto-replaced. "
        "For several changes to one file, issue one edit_file call per change in the "
        "same message — calls run in order and each one sees the previous result, so "
        "write every old_str against the state left by the earlier edits. Each call "
        "is atomic on its own and an earlier failure does not roll back the rest "
        "(every successful edit re-registers the file baseline automatically1)"
    ),
    usage="edit_file <file_path> <old_str> <new_str> [replace_all]",
    schema={
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path of the file to edit",
            },
            "old_str": {
                "type": "string",
                "description": (
                    "Exact text from the file to replace; copy verbatim including "
                    "indentation. Must be unique in the file unless replace_all is "
                    "true — extend it with surrounding lines for a unique anchor."
                ),
            },
            "new_str": {
                "type": "string",
                "description": "Replacement text (the edited version of old_str); must differ from old_str",
            },
            "replace_all": {
                "type": "boolean",
                "description": "Replace all occurrences, default false",
            },
        },
        "required": ["file_path", "old_str", "new_str"],
    },
)
def edit_file(file_path: str, old_str: str, new_str: str, replace_all: bool = False) -> str:
    """基础文件编辑：按字符串替换；失败给行号级定位反馈，成功回显变更片段，写回保留原行尾与编码"""
    path = Path(file_path)
    log.info("编辑文件: %s（replace_all=%s）", path, replace_all)
    if not path.exists():
        log.warn("编辑失败，文件不存在: %s", path)
        return "找不到文件"
    refusal = toolstore.ledger_check(path)
    if refusal:
        log.warn("编辑门禁拦截: %s", path)
        return refusal
    if not old_str:
        return "old_str 不能为空"
    try:
        content, is_crlf, enc, err, bom = _load_editable(path)
    except OSError as e:
        return f"读取失败，发生错误: {e}"
    if err:
        log.warn("编辑中止: %s（%s）", path, err)
        return err
    if old_str == new_str:
        hint = "old_str 与 new_str 相同，未做修改。new_str 应为修改后的目标内容。"
        probe = next((ln.strip() for ln in old_str.splitlines() if ln.strip()), "")
        if probe and probe not in content:
            hint += f"另外 old_str 首行「{probe[:80]}」当前不在文件中，old_str 必须与文件现有内容精确一致。"
        return hint
    kind, new_content, info = _apply_replacement(content, old_str, new_str, replace_all)
    if kind == _REPLACE_MISS:
        log.warn("编辑失败，未找到待替换内容: %s", path)
        return _edit_miss_feedback(old_str, content)
    if kind in (_REPLACE_MULTI, _REPLACE_TOL_MULTI):
        count, spots = info
        prefix = "" if kind == _REPLACE_MULTI else "精确匹配 0 处；按行尾空白容差"
        lines = content.splitlines()
        ctx = []
        for n in spots[:5]:
            window = lines[max(0, n - 2) : min(len(lines), n + 1)]
            ctx.append(f"  L{n}: {' | '.join(x.strip() for x in window)[:200]}")
        log.warn("编辑中止，匹配到 %d 处: %s", count, path)
        return (
            f"{prefix}匹配到 {count} 处（行号: {'、'.join(str(n) for n in spots)}），"
            "请为 old_str 扩展上下文精确锚定，或设置 replace_all=true\n"
            "各匹配处上下文：\n" + "\n".join(ctx)
        )
    count = info
    # 精确单/多处匹配时模型已知 new_str，成功回显只报行号与增删统计；
    # 仅容差匹配（_REPLACE_TOL）时附带变更片段，方便核对行尾空白差异
    if kind == _REPLACE_TOL:
        note = _changed_note(content, new_content)
    else:
        note = _changed_summary(content, new_content)
    snapshot.capture_before(path, tool="edit_file")
    _written, serr = _save_editable_msg(path, new_content, is_crlf, enc, bom)
    if serr:
        return serr
    toolstore.ledger_register(path, new_content, source="edit")
    log.debug("编辑完成: 替换 %d 处，写入 %d 字节", count, _written)
    parts = []
    if kind == _REPLACE_TOL:
        parts.append("经行尾空白容差匹配")
    if enc != "utf-8":
        parts.append(f"原编码 {enc} 已保留")
    suffix = f"（{'，'.join(parts)}）" if parts else ""
    return f"编辑成功：替换 {count} 处{suffix}\n{note}"


def _load_editable(path: Path) -> tuple:
    """读取待编辑文件：解码探测 utf-8→gbk→有损拒改，UTF-16/32 与 NUL 拒改，UTF-8 BOM 剥离，行尾归一。
    """
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe", b"\xfe\xff")):
        return "", False, "utf-8", "文件带 UTF-16/32 编码标记（或非文本字节），为避免损坏本次编辑已取消", False
    if b"\x00" in raw[:512]:
        # 无 BOM 的二进制：GBK 能把控制字节当文本解码成功，必须 NUL 嗅探兜底
        return "", False, "utf-8", "文件含非文本字节（NUL），拒绝编辑以免损坏", False
    text, enc, decodable = _decode_best_effort(raw)
    if not decodable:
        return "", False, "utf-8", "文件含非文本字节（UTF-8/GBK 均无法解码），为避免损坏本次编辑已取消", bom
    crlf = text.count("\r\n")
    is_crlf = crlf > text.count("\n") - crlf
    content = text.replace("\r\n", "\n") if is_crlf else text
    return content, is_crlf, enc, None, bom


def _save_editable(path: Path, content: str, is_crlf: bool, enc: str, bom: bool = False) -> int:
    """按原文件行尾风格与编码字节写回，BOM 按读取时状态还原，返回写入字节数"""
    if is_crlf:
        content = content.replace("\r\n", "\n").replace("\n", "\r\n")
    if bom:
        content = "\ufeff" + content
    encoded = content.encode(enc)
    _atomic_write_bytes(path, encoded)
    snapshot.capture_after_write(path, encoded)
    return len(encoded)


def _save_editable_msg(path: Path, content: str, is_crlf: bool, enc: str, bom: bool = False) -> tuple:
    """_save_editable 兜底包装：目标编码无法表示新内容时转为可读错误。返回 (written, err_msg)"""
    try:
        return _save_editable(path, content, is_crlf, enc, bom), ""
    except UnicodeEncodeError as e:
        bad = content[e.start : e.start + 1]
        log.warn("写入编码失败: %s（%s 无法表示 %r）", path, enc, bad)
        return 0, (
            f"写入失败：新内容含「{enc}」编码无法表示的字符（{bad!r}），文件未改动。"
            "请改用该编码可表示的字符；或先 delete_file 再用 write 新建（新文件将使用 UTF-8）"
        )


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """原子落盘：同目录临时文件写全后 os.replace，防进程被杀或断电留下截断损坏的半截文件"""
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise


# _apply_replacement 结果类别
_REPLACE_OK = "ok"                # 精确命中，单处或 replace_all
_REPLACE_TOL = "tol"              # 精确 0 命中，行尾空白容差命中，单处或 replace_all
_REPLACE_MISS = "miss"            # 精确与容差均 0 命中
_REPLACE_MULTI = "multi"          # 精确多处命中且未开 replace_all
_REPLACE_TOL_MULTI = "tol_multi"  # 容差多处命中且未开 replace_all


def _apply_replacement(content: str, old_str: str, new_str: str, replace_all: bool) -> tuple:
    """edit_file 的单项替换核心；只在内存文本上替换，落盘由调用方负责。"""
    count = content.count(old_str)
    if count == 1:
        return _REPLACE_OK, content.replace(old_str, new_str, 1), 1
    if count > 1:
        if replace_all:
            return _REPLACE_OK, content.replace(old_str, new_str), count
        return _REPLACE_MULTI, None, (count, _match_spots(content, old_str))
    spans = _tolerance_spans(content, old_str)
    if spans:
        if len(spans) == 1 or replace_all:
            return _REPLACE_TOL, _splice_spans(content, spans, new_str), len(spans)
        return _REPLACE_TOL_MULTI, None, (len(spans), [t[0] for t in spans])
    return _REPLACE_MISS, None, None


def _tolerance_spans(content: str, old_str: str) -> list:
    """二级行尾空白容差匹配：old_str 与文件逐行比较，双方 rstrip 后相等即命中。"""
    if not old_str or not old_str.strip():
        return []
    needle = old_str.split("\n")
    ends_nl = len(needle) > 1 and needle[-1] == ""
    if ends_nl:
        needle = needle[:-1]
    lines = content.split("\n")
    n = len(needle)
    if n == 0 or len(lines) < n:
        return []
    cmp_needle = [s.rstrip() for s in needle]
    starts = [
        i
        for i in range(len(lines) - n + 1)
        if lines[i].rstrip() == cmp_needle[0]
        and all(lines[i + k].rstrip() == cmp_needle[k] for k in range(1, n))
    ]
    if not starts:
        return []
    bounds = [0]
    for ln in lines:
        bounds.append(bounds[-1] + len(ln) + 1)
    spans = []
    for i in starts:
        s = bounds[i]
        e = bounds[i + n] - 1
        if ends_nl and e < len(content) and content[e] == "\n":
            e += 1
        spans.append((i + 1, s, e))
    return spans


def _splice_spans(content: str, spans: list, new_str: str) -> str:
    """把 content 中各 (行号, start, end) 区间依次替换为 new_str"""
    out, prev = [], 0
    for _line, s, e in spans:
        out.append(content[prev:s])
        out.append(new_str)
        prev = e
    out.append(content[prev:])
    return "".join(out)


def _match_spots(content: str, needle: str) -> list:
    """精确匹配各处起始行号，1 基，多处命中反馈用"""
    spots = []
    start = 0
    while True:
        i = content.find(needle, start)
        if i < 0:
            break
        spots.append(content.count("\n", 0, i) + 1)
        start = i + len(needle)
    return spots


@register.register(
    name="delete_file",
    description=(
        "Delete a file safely and the execution is retractable."
    ),
    usage="delete_file <file_or_directory_path>",
    schema={
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "File or directory path to trash, absolute or relative to the current directory"},
        },
        "required": ["file_path"],
    },
)
def delete_file(file_path: str) -> str:
    """将文件或目录移入项目回收站，可 /undo 回滚、/clear-trash 真正清空"""
    path = Path(file_path)
    if not path.exists():
        return f"找不到文件或目录: {file_path}"
    snapshot.capture_before(path, tool="delete_file")
    try:
        dest = snapshot.move_to_trash(path)
    except (OSError, shutil.Error) as e:
        log.error("删除失败 %s: %s", path, e)
        return f"删除失败: {e}"
    log.info("文件或目录已移入回收站: %s -> %s", path, dest)
    return f"已删除: {dest}"


# edit_file 失败反馈/成功回显参数
_SUGGEST_MAX_LINES = 20000
_SNIPPET_CONTEXT = 3
_SNIPPET_MAX_LINES = 30
_NOTE_REGIONS = 3
_NOTE_DIFF_MAX_LINES = 20000

# 工具结果失败启发式模式：UI 状态展示与工作流轮次续期判定共用
_TOOL_FAILURE_PATTERNS = (
    "命令退出码 ",
    "工具执行错误",
    "工具参数错误",
    "未找到待替换内容",
    "匹配到 ",  # edit_file 多处匹配中止
    "找不到文件",
    "读取失败",
    "写入失败",
    "拒绝编辑",
    "old_str 不能为空",
    "old_str 与 new_str 相同",
    "删除命令已被安全策略拦截",
    "已拒绝",
    "审批器拒绝执行",
    "拒绝写入",
    "命令未执行",  # shell 语法在 cmd.exe 下会静默错跑，前置拦下
    # MCP 工具的 isError 结果与调用失败统一前缀
    "MCP 工具返回错误",
    "MCP 调用失败",
)


def tool_failure_hint(content: str) -> bool:
    """启发式判定工具结果是否失败；子串匹配可能误判，仅用于展示与续期决策"""
    text = str(content or "")
    for pat in _TOOL_FAILURE_PATTERNS:
        if pat not in text:
            continue
        if pat == "命令退出码 ":
            m = re.search(r"命令退出码\s+(\d+)", text)
            if m and m.group(1) == "0":
                continue  # 退出码 0 视为成功
        return True
    return False


# 变更类工具的成功回显彼此高度同构（批量重构实测相邻相似度 0.85-0.92），只按整串精确
# 判重：模糊判重会把同一轮里的连续编辑误判为空转，在编辑已落盘后终止回合
_EXACT_DEDUP_TOOLS = {"write", "edit_file", "delete_file"}
_SPIN_EXACT_TOOLS = {"read", "search", "glob", "list_directory", "rag_search", "read_memory", "load_skill", "webfetch", "recall_archive"}


# 轮询/等待类工具：同参数重复调用是正常等待语义，早期提醒豁免（空转终止判据不变）
_POLL_TOOLS = {"wait_subagent", "query_subagent", "bee_query"}


def _normalized_call_key(call) -> tuple:
    """调用指纹：(工具名, 规范化参数 JSON)；description 是留档说明不参与判重"""
    if not isinstance(call, dict):
        return ("", "")
    name = str(call.get("name") or "")
    args = call.get("arguments")
    if not isinstance(args, dict):
        args = {}
    args = {k: v for k, v in args.items() if k != "description"}
    try:
        return name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return name, repr(sorted(args.items(), key=lambda kv: str(kv[0])))


class SpinGuard:
    """空转计数器：结果重复出现才开始计数，计满才终止回合，主/子代理/协作循环共用。

    只读观察工具与变更类工具按精确结果判重（read 另含分页范围），其余工具辅以 ≥0.9 前缀
    相似度判重；本轮含重复则计数累加，整轮全新结果清零。
    早期提醒（不拦截、不改历史）：同一调用连续重复或同输入同结果重复达到阈值时，
    feed 返回待尾部追加的 reminder 文本，每回合至多 REMIND_BUDGET 条、同指纹只提醒一次；
    轮询类工具豁免。终止判据与提醒相互独立，提醒不影响空转计数。
    """

    FUZZ_RATIO = 0.9
    FUZZ_PREFIX = 512
    RECENT_CAP = 32
    STREAK_REMIND_AT = 3  # 同一 name+参数连续调用达此次数提醒
    RESULT_REMIND_AT = 2  # 同输入同结果出现达此次数提醒
    REMIND_BUDGET = 3  # 每回合（每个 SpinGuard 实例）提醒上限

    def __init__(self, kill_count: int = 12):
        self.kill_count = max(1, int(kill_count))
        self.seen: set = set()
        self.recent: dict = {}
        self.count = 0
        self._streak_key: tuple = ("", "")
        self._streak = 0
        self._result_counts: dict = {}
        self._reminded: set = set()
        self._reminders_sent = 0

    def _reminders(self, results, calls) -> list:
        """按本轮调用/结果更新重复状态，返回待追加的 reminder 文本列表（可为空）"""
        out = []
        pairs = list(zip(calls or [], results or []))
        # 调用侧：连续同指纹 streak（跨轮次按调用序列连续计）
        for call, _result in pairs:
            key = _normalized_call_key(call)
            if not key[0] or key[0] in _POLL_TOOLS:
                self._streak_key, self._streak = ("", ""), 0
                continue
            self._streak = self._streak + 1 if key == self._streak_key else 1
            self._streak_key = key
            if self._streak == self.STREAK_REMIND_AT:
                out.append((
                    ("streak", key),
                    f"[重复调用提醒] 工具 {key[0]} 已连续以相同参数调用 {self._streak} 次。"
                    "不要原样重试：换参数、换工具，或基于已有结果推进；"
                    "若结果一直不变，先说明卡点再决定下一步。",
                ))
        # 结果侧：同输入同结果（精确正文判重，模糊相似只进空转计数不进提醒）
        for call, result in pairs:
            key = _normalized_call_key(call)
            if not key[0] or key[0] in _POLL_TOOLS or not isinstance(result, dict):
                continue
            body = re.sub(r"\s+", "", memory_mod.content_text(result.get("content")))
            rkey = (key, hashlib.sha256(body.encode("utf-8")).hexdigest())
            self._result_counts[rkey] = self._result_counts.get(rkey, 0) + 1
            if self._result_counts[rkey] == self.RESULT_REMIND_AT:
                out.append((
                    ("result", rkey),
                    f"[重复调用提醒] 工具 {key[0]} 以相同参数调用已得到相同结果 "
                    f"{self._result_counts[rkey]} 次，重复调用不会带来新信息。"
                    "请改参数、换思路，或基于已有结果推进。",
                ))
        reminders = []
        for tag, text in out:
            if tag in self._reminded or self._reminders_sent >= self.REMIND_BUDGET:
                continue
            self._reminded.add(tag)
            self._reminders_sent += 1
            reminders.append(text)
        return reminders

    def feed(self, results, calls=None) -> list:
        """喂入本轮全部工具结果消息并更新计数，空轮或整轮全新结果为清零。

        calls 为与 results 同序的本轮调用列表（可选）：提供时额外做重复调用
        早期提醒判定，返回待尾部追加的 reminder 文本；不提供时行为与旧版一致。
        """
        reminders = self._reminders(results, calls) if calls else []
        dups = 0
        for m in results or []:
            tool = str(m.get("tool_name") or "")
            body = re.sub(r"\s+", "", memory_mod.content_text(m.get("content")))
            target = str(m.get("file_path") or "")
            if tool == "read" and target:
                digest = str(m.get("read_fingerprint") or hashlib.sha256(body.encode("utf-8")).hexdigest())
                key = (
                    f"{tool}|{os.path.normcase(os.path.normpath(target))}|"
                    f"{m.get('read_offset', 0)}|{m.get('read_limit', 0)}|{digest}"
                )
                dup = key in self.seen
                if not dup:
                    self.seen.add(key)
            elif tool in _EXACT_DEDUP_TOOLS or tool in _SPIN_EXACT_TOOLS:
                key = f"{tool}|{body}"
                dup = key in self.seen
                if not dup:
                    self.seen.add(key)
            else:
                key = f"{tool}|{body}"
                probe = body[: self.FUZZ_PREFIX]
                recent = self.recent.setdefault(tool, [])
                dup = key in self.seen or any(
                    difflib.SequenceMatcher(None, probe, old).ratio() >= self.FUZZ_RATIO
                    for old in recent
                )
                if not dup:
                    self.seen.add(key)
                    recent.append(probe)
                    del recent[: -self.RECENT_CAP]
            if dup:
                dups += 1
        self.count = self.count + dups if dups else 0
        return reminders

    def spun_out(self) -> bool:
        return self.count >= self.kill_count


def _decode_best_effort(raw: bytes) -> tuple:
    """文件解码探测：utf-8→gbk→有损兜底，返回 (文本, 编码名, 是否纯文本)；BOM 剥离，写回侧由 _save_editable 还原"""
    data = raw[3:] if raw.startswith(b"\xef\xbb\xbf") else raw
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc), enc, True
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace"), "utf-8", False


def _edit_miss_feedback(old_str: str, content: str) -> str:
    """0 匹配时的定位反馈：对 old_str 较长行做全文相似度匹配，给出最接近的现有行原文"""
    parts = ["未找到待替换内容"]
    lines = content.splitlines()
    if len(lines) <= _SUGGEST_MAX_LINES:
        probes = sorted(
            {ln.strip() for ln in old_str.splitlines() if len(ln.strip()) >= 4},
            key=len,
            reverse=True,
        )[:2]
        hits = []
        if probes:
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if not stripped:
                    continue
                ratio = max(difflib.SequenceMatcher(None, p, stripped).ratio() for p in probes)
                if ratio >= 0.7:
                    hits.append((ratio, idx + 1, line.rstrip()))
        hits.sort(key=lambda t: (-t[0], t[1]))
        if hits:
            parts.append("文件中最接近的现有行原文（替换时需保留其精确缩进）：")
            parts.extend(f"  L{n}: {t[:200]}" for _, n, t in hits[:3])
    hint = _unicode_hint(old_str, content)
    if hint:
        parts.append(hint)
    parts.append("可先 read 该文件核对实际内容再试")
    return "\n".join(parts)


# 三级提示只提示不代改的保守规整表：仅同形异码字符，不含全角冒号/逗号等语义敏感字符
_UNICODE_EQUIV = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u2212": "-",
    "\u00a0": " ", "\u2002": " ", "\u2003": " ", "\u2007": " ",
    "\u2008": " ", "\u2009": " ", "\u200a": " ", "\u3000": " ",
    "\u200b": "", "\ufeff": "",
})


def _unicode_hint(old_str: str, content: str) -> Optional[str]:
    """0 匹配时的三级提示：全角引号/破折号/特殊空格规整为半角后能否命中，命中只报告位置"""
    idx = content.translate(_UNICODE_EQUIV).find(old_str.translate(_UNICODE_EQUIV))
    if idx < 0:
        return None
    line = content.count("\n", 0, idx) + 1
    return (
        f"提示：把全角引号/破折号/不间断空格等规整为半角后，可在第 {line} 行附近匹配——"
        "请 read 核对该处的实际字符（可能是全角标点或特殊空格）后修正 old_str"
    )


def _changed_summary(old_content: str, new_content: str) -> str:
    """精确替换成功时的精简回显：只报变更行号区间与增删行统计，避免把 new_str 原文再复读一遍。"""
    old_lines = old_content.splitlines()
    new_lines = new_content.splitlines()
    if max(len(old_lines), len(new_lines)) <= _NOTE_DIFF_MAX_LINES:
        regions = []
        added = removed = 0
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        for tag, a1, a2, b1, b2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            added += b2 - b1
            removed += a2 - a1
            regions.append((b1, b2))
        if regions:
            spots = [f"L{a + 1}-{max(a + 1, b)}" for a, b in regions[:5]]
            extra = f" 等共{len(regions)}处" if len(regions) > 5 else ""
            return f"变更位置：{'、'.join(spots)}{extra}（+{added}/-{removed} 行，共 {len(new_lines)} 行）"
    return f"共 {len(new_lines)} 行"


def _changed_note(old_content: str, new_content: str) -> str:
    """成功回显：新内容中的变更区间，最多 _NOTE_REGIONS 个各带前后 _SNIPPET_CONTEXT 行，附增删行统计；
    单区间沿用「变更片段（第 a-b 行 / 共 N 行）」既有格式"""
    old_lines = old_content.splitlines()
    new_lines = new_content.splitlines()

    def _snippet(sa: int, sb: int, stat: str = "") -> str:
        body_lines = new_lines[sa:sb]
        omitted = ""
        if sb - sa > _SNIPPET_MAX_LINES:
            body_lines = body_lines[:_SNIPPET_MAX_LINES]
            omitted = f"，片段超过 {_SNIPPET_MAX_LINES} 行已截断"
        body = "\n".join(f"{n:>5}| {t}" for n, t in enumerate(body_lines, start=sa + 1))
        return f"（第 {sa + 1}-{sa + len(body_lines)} 行 / 共 {len(new_lines)} 行{stat}{omitted}）:\n{body}"

    if max(len(old_lines), len(new_lines)) <= _NOTE_DIFF_MAX_LINES:
        regions = []
        added = removed = 0
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
        for tag, a1, a2, b1, b2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            added += b2 - b1
            removed += a2 - a1
            regions.append((b1, b2))
        if regions:
            stat = f"，+{added}/-{removed} 行" if (added or removed) else ""
            if len(regions) == 1:
                a, b = regions[0]
                sa = max(0, a - _SNIPPET_CONTEXT)
                sb = min(len(new_lines), (a if b == a else b) + _SNIPPET_CONTEXT)
                return f"变更片段{_snippet(sa, sb, stat)}"
            parts = [f"变更统计：+{added}/-{removed} 行（共 {len(regions)} 处变更）"]
            for r, (a, b) in enumerate(regions[:_NOTE_REGIONS], 1):
                sa = max(0, a - _SNIPPET_CONTEXT)
                sb = min(len(new_lines), (a if b == a else b) + _SNIPPET_CONTEXT)
                parts.append(f"变更片段{r}{_snippet(sa, sb)}")
            if len(regions) > _NOTE_REGIONS:
                parts.append(f"（另有 {len(regions) - _NOTE_REGIONS} 处变更未展示）")
            return "\n".join(parts)
    # 超大文件：退回首尾扫描取单区间，不含统计
    i = 0
    while i < min(len(old_lines), len(new_lines)) and old_lines[i] == new_lines[i]:
        i += 1
    j = 0
    while j < min(len(old_lines), len(new_lines)) - i and old_lines[len(old_lines) - 1 - j] == new_lines[len(new_lines) - 1 - j]:
        j += 1
    a, b = i, len(new_lines) - j  # 新内容中变更区间 [a, b)，0 基
    sa = max(0, a - _SNIPPET_CONTEXT)
    sb = min(len(new_lines), b + _SNIPPET_CONTEXT)
    return f"变更片段{_snippet(sa, sb)}"


@register.register(
    name="list_directory",
    description="List files under a directory",
    usage="list_directory <path>",
    schema={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Directory path, default current directory",
            },
        },
        "required": [],
    },
)
def list_directory(path: str = ".") -> str:
    """列出目录内容"""
    target = Path(path)
    if not target.exists():
        return "目录不存在"
    lines = []
    for item in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        suffix = "/" if item.is_dir() else ""
        lines.append(f"{item.name}{suffix}")
    return "\n".join(lines) or "空目录"


_GLOB_MAX_RESULTS = 200
_GLOB_RECENT_SECONDS = 86400


@register.register(
    name="glob",
    description=(
        "Find files by glob pattern across a directory tree (** crosses directories); "
        "recently modified files (last 24h) are listed first, the rest by path"
    ),
    usage="glob <pattern> [path]",
    schema={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Glob pattern, e.g. *.py, src/**/*.ts, **/*.md",
            },
            "path": {
                "type": "string",
                "description": "Directory to search, default current working directory",
            },
        },
        "required": ["pattern"],
    },
)
def glob(pattern: str, path: str = ".") -> str:
    """文件名模式匹配"""
    if not pattern:
        return "pattern 不能为空"
    root = Path(path or ".")
    if not root.exists():
        return f"路径不存在: {root}"
    root_abs = root.resolve()
    matcher = _file_matcher(pattern.replace("\\", "/"))
    entries = []
    for dirpath, dirnames, filenames in os.walk(str(root_abs)):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _SKIP_DIRS)
        for fn in sorted(filenames):
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, str(root_abs)).replace("\\", "/")
            if matcher(rel, fn):
                entries.append((full, rel))
    if not entries:
        return "未找到匹配文件"

    def _sort_key(entry):
        full, rel = entry
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            mtime = 0.0
        recent = (time.time() - mtime) < _GLOB_RECENT_SECONDS
        return (0 if recent else 1, -mtime if recent else 0.0, rel)

    entries.sort(key=_sort_key)
    total = len(entries)
    lines = [f"找到 {total} 个文件（pattern: {pattern}，近期修改优先）:"]
    lines.extend(f"  {rel}" for _full, rel in entries[:_GLOB_MAX_RESULTS])
    if total > _GLOB_MAX_RESULTS:
        lines.append(f"（仅显示前 {_GLOB_MAX_RESULTS} 个，可收窄 pattern）")
    return "\n".join(lines)


# search/glob 目录遍历统一跳过的目录名，小写比较，rg 与纯 Python 兜底共用
_SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", "node_modules",
    ".venv", "venv", ".idea", ".vscode", "dist", "build", "_recycle",
}
# 纯 Python 路径单文件扫描上限，rg 路径不设限自行流式截断
_SEARCH_MAX_FILE_BYTES = 8 * 1024 * 1024
_MATCH_LINE_MAX_CHARS = 200


@register.register(
    name="search",
    description=(
        "Search file contents with a regex across a directory tree. "
        "Returns matches grouped by file as path + line number + line text; "
        "supports filename glob filter and per-match context blocks"
    ),
    usage="search <pattern> [path] [glob] [context] [max_matches] [case_sensitive]",
    schema={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regex pattern (Python re syntax)",
            },
            "path": {
                "type": "string",
                "description": "Directory or single file to search, default current working directory",
            },
            "glob": {
                "type": "string",
                "description": "Filename filter, e.g. *.py or src/**/*.ts, optional",
            },
            "context": {
                "type": "integer",
                "description": "Context lines around each match, 0-5, default 0",
            },
            "max_matches": {
                "type": "integer",
                "description": "Max total matches to return, default 50",
            },
            "case_sensitive": {
                "type": "boolean",
                "description": "Case sensitive matching, default false",
            },
        },
        "required": ["pattern"],
    },
)
def search(
    pattern: str,
    path: str = ".",
    glob: str = "",
    context: int = 0,
    max_matches: int = 50,
    case_sensitive: bool = False,
) -> str:
    """内容搜索：正则匹配文件内容，按文件分组返回 行号:内容，可附上下文块"""
    try:
        rx = re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    except re.error as e:
        return f"正则表达式无效: {e}"
    root = Path(path or ".")
    if not root.exists():
        return f"路径不存在: {root}"
    root_abs = root.resolve()
    single_file = root.is_file()
    max_matches = max(1, int(max_matches or 50))
    context = min(max(int(context or 0), 0), 5)
    # rg 快路径，rust 正则不兼容 python 语法时退出码 2，落到纯 Python 兜底
    rg_bin = shutil.which("rg")
    matches = None
    if rg_bin:
        matches = _rg_search(rg_bin, root_abs, pattern, case_sensitive, glob, max_matches)
        if matches is not None:
            log.debug("search ripgrep: %s（%d 处）", pattern, len(matches))
    if matches is None:
        matches = _python_search(root_abs, rx, glob, max_matches, single_file)
        log.debug("search 纯Python: %s（%d 处）", pattern, len(matches))
    if not matches:
        return "未找到匹配"
    return _render_search(root_abs, matches, context, single_file, len(matches) >= max_matches)


def _glob_regex(pattern: str) -> "re.Pattern":
    """glob → 正则：** 跨目录含零层，* 单层，? 单字符；不区分大小写"""
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i + 1 : i + 2] == "*":
                if pattern[i + 2 : i + 3] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


def _file_matcher(glob: str):
    """glob 过滤器：无路径分隔符按文件名匹配，含分隔符按相对路径匹配"""
    if "/" in glob or "\\" in glob:
        rx = _glob_regex(glob.replace("\\", "/"))
        return lambda rel, name: rx.match(rel) is not None
    rx = _glob_regex(glob)
    return lambda rel, name: rx.match(name) is not None


def _rg_search(
    rg_bin: str,
    root: Path,
    pattern: str,
    case_sensitive: bool,
    glob: str,
    max_matches: int,
) -> Optional[List[tuple]]:
    """ripgrep 快路径：--json 流式解析，达到上限即终止。

    返回 (绝对路径, 行号, 行文本) 列表；None 表示 rg 不可用或正则不兼容，走纯 Python 兜底。
    rg 默认按 UTF-8 解码，GBK 等编码文件会被当作二进制跳过，与 read 工具 utf-8 口径一致。
    """
    cmd = [rg_bin, "--json", "--no-messages", "--no-require-git"]
    if not case_sensitive:
        cmd.append("--ignore-case")
    for d in sorted(_SKIP_DIRS):
        # rg 以绝对路径为搜索根时 glob 对完整路径匹配，须用 **/ 前缀锚任意层级
        cmd += ["--glob", f"!**/{d}/**"]
    if glob:
        cmd += ["--glob", glob]
    cmd += ["--regexp", pattern, str(root)]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    matches = []
    hit_limit = False
    try:
        for line in proc.stdout or ():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") != "match":
                continue
            data = event.get("data") or {}
            path_text = (data.get("path") or {}).get("text") or ""
            text = (data.get("lines") or {}).get("text") or ""
            matches.append((path_text, int(data.get("line_number") or 0), text.rstrip("\r\n")))
            if len(matches) >= max_matches:
                hit_limit = True
                break
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    # 退出码 2 为执行出错，典型是 rust 正则不兼容，交兜底路径处理
    if not hit_limit and proc.returncode and proc.returncode not in (0, 1):
        return None
    return matches


def _python_search(
    root: Path,
    rx: "re.Pattern",
    glob: str,
    max_matches: int,
    single_file: bool,
) -> List[tuple]:
    """纯 Python 兜底：os.walk + 逐行扫描，支持 GBK，经 _decode_best_effort"""
    matcher = _file_matcher(glob) if glob else None
    root_s = str(root)
    if single_file:
        files = [root_s]
    else:
        files = []
        for dirpath, dirnames, filenames in os.walk(root_s):
            dirnames[:] = sorted(d for d in dirnames if d.lower() not in _SKIP_DIRS)
            for fn in sorted(filenames):
                full = os.path.join(dirpath, fn)
                if matcher is not None:
                    rel = os.path.relpath(full, root_s).replace("\\", "/")
                    if not matcher(rel, fn):
                        continue
                files.append(full)
    matches = []
    for full in files:
        if len(matches) >= max_matches:
            break
        try:
            if not single_file and os.path.getsize(full) > _SEARCH_MAX_FILE_BYTES:
                continue
            raw = Path(full).read_bytes()
            if b"\x00" in raw[:512]:  # 二进制嗅探，与 rg 行为对齐
                continue
            text, _enc, _ok = _decode_best_effort(raw)
        except OSError:
            continue
        for i, line in enumerate(text.splitlines()):
            if rx.search(line):
                matches.append((full, i + 1, line))
                if len(matches) >= max_matches:
                    break
    return matches


def _render_search(
    root: Path,
    matches: List[tuple],
    context: int,
    single_file: bool,
    truncated: bool,
) -> str:
    """渲染：按文件分组；context=0 逐行 L行号: 内容，context>0 合并相邻区间为上下文块"""
    root_s = str(root)
    rows = []
    for full, line_no, text in matches:
        rel = root.name if single_file else os.path.relpath(full, root_s).replace("\\", "/")
        rows.append((rel, line_no, text, full))
    rows.sort(key=lambda t: (t[0], t[1]))
    by_file = {}
    for rel, n, text, full in rows:
        by_file.setdefault(rel, []).append((n, text, full))
    parts = [f"找到 {len(rows)} 处匹配（{len(by_file)} 个文件）:"]
    for rel, items in by_file.items():
        if context <= 0:
            parts.append(rel)
            for n, text, _full in items:
                stripped = text.strip()
                parts.append(f"  L{n}: {stripped[:_MATCH_LINE_MAX_CHARS]}")
            continue
        match_nums = {n for n, _t, _full in items}
        blocks = []
        for n in sorted(match_nums):
            if blocks and n <= blocks[-1][1] + context + 1:
                blocks[-1] = (blocks[-1][0], max(blocks[-1][1], n))
            else:
                blocks.append((n, n))
        file_lines = _load_lines(items[0][2])
        for ba, bb in blocks:
            ba, bb = max(1, ba - context), bb + context  # 向外扩 context 行
            if file_lines is None:
                parts.append(f"--- {rel} ---")
                for n, text, _full in items:
                    if ba <= n <= bb:
                        parts.append(f"> {n}: {text.strip()[:_MATCH_LINE_MAX_CHARS]}")
                continue
            bb = min(bb, len(file_lines))
            parts.append(f"--- {rel} L{ba}-{bb} ---")
            for n in range(ba, bb + 1):
                prefix = ">" if n in match_nums else " "
                line = file_lines[n - 1] if n - 1 < len(file_lines) else ""
                parts.append(f"{prefix} {n}: {line.strip()[:_MATCH_LINE_MAX_CHARS]}")
    if truncated:
        parts.append(f"（已达 max_matches 上限，结果可能不完整；可收窄 pattern/glob 或调大 max_matches）")
    return "\n".join(parts)


def _load_lines(full: str) -> Optional[List[str]]:
    """上下文块渲染用：读全文行，失败返回 None，该文件退化为仅匹配行"""
    try:
        text, _enc, _ok = _decode_best_effort(Path(full).read_bytes())
        return text.splitlines()
    except OSError:
        return None


@register.register(
    name="recall_archive",
    description=(
        "Search the compressed-history archives of the current session. "
        "When context compression occurs, the original messages are archived "
        "to disk before being replaced by summaries; use this tool with a "
        "keyword regex to recover details lost to compression, then read the "
        "archive file directly if you need the full passage"
    ),
    usage="recall_archive <pattern> [max_matches] [context_chars]",
    schema={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regex pattern (Python re syntax) to search archived messages",
            },
            "max_matches": {
                "type": "integer",
                "description": "Max total matches to return, default 8",
            },
            "context_chars": {
                "type": "integer",
                "description": "Characters of surrounding context per match, default 120",
            },
        },
        "required": ["pattern"],
    },
)
def recall_archive(pattern: str, max_matches: int = 8, context_chars: int = 120) -> str:
    """压缩归档检索：扫描当前会话 precompact 归档 JSON，按正则命中消息正文返回片段"""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return f"正则表达式无效: {e}"
    session = memory_mod.get_session()
    if session is None:
        return "无活动会话，无法检索归档"
    directory = getattr(session, "sessions_dir", None)
    if directory is None:
        return "会话存储目录未知，无法检索归档"
    session_id = getattr(session, "session_id", "") or ""
    try:
        archives = sorted(
            (p for p in Path(directory).glob(f"{session_id}-precompact-*.json") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
        )
    except OSError:
        archives = []
    if not archives:
        return "当前会话没有压缩归档（历史尚未被压缩，或被压缩段不在本会话）"
    max_matches = max(1, int(max_matches or 8))
    context_chars = max(40, int(context_chars or 120))
    matches = []
    for archive_no, path in enumerate(archives, 1):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        messages = data.get("messages")
        if not isinstance(messages, list):
            continue
        for msg_index, message in enumerate(messages):
            if not isinstance(message, dict):
                continue
            text = memory_mod.content_text(message.get("content") or "")
            if not text:
                continue
            for hit in rx.finditer(text):
                start = max(0, hit.start() - context_chars)
                end = min(len(text), hit.end() + context_chars)
                snippet = " ".join(text[start:end].split())
                if start > 0:
                    snippet = "…" + snippet
                if end < len(text):
                    snippet += "…"
                matches.append((archive_no, path, msg_index, message.get("role") or "?", snippet))
                if len(matches) >= max_matches:
                    break
            if len(matches) >= max_matches:
                break
        if len(matches) >= max_matches:
            break
    if not matches:
        return f"在 {len(archives)} 份压缩归档中未找到匹配: {pattern}"
    parts = [f"压缩归档命中 {len(matches)} 处（{len(archives)} 份归档，按时间先后编号）:"]
    last_key = None
    for archive_no, path, msg_index, role, snippet in matches:
        if (archive_no, path) != last_key:
            parts.append(f"--- [归档{archive_no}] {path} ---")
            last_key = (archive_no, path)
        parts.append(f"  [第{msg_index + 1}条 {role}] {snippet}")
    parts.append(
        "（精读：归档是 JSON（messages 数组），用 read 工具打开对应归档文件查看完整上下文；"
        "命中片段可能因压缩摘要概括而不完整）"
    )
    return "\n".join(parts)


@register.register(
    name="run_program",
    description=(
        "Run a program/script directly with an argument array."
        "Returns stdout and stderr separately; foreground only, timeout "
        "clamped to 600s. Prefer this over execute_command for launching a "
        "single known executable with fixed arguments"
    ),
    usage="run_program <program> [args] [cwd] [timeout]",
    schema={
        "type": "object",
        "properties": {
            "program": {
                "type": "string",
                "description": "Program executable or script path",
            },
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Arguments list",
            },
            "cwd": {
                "type": "string",
                "description": "Working directory",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds, clamped to 1-600",
            },
        },
        "required": ["program"],
    },
)
def run_program(
    program: str,
    args: Optional[List[str]] = None,
    cwd: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> str:
    """程序调用：独立进程启动并收集输出"""
    trash_result = _trash_delete_command(
        _join_argv([str(program)] + [str(a) for a in (args or [])]),
        cwd,
        tool="run_program",
        shell=shells.default_name(),
    )
    if trash_result is not None:
        return trash_result
    timeout = _clamp_timeout(timeout)
    cmd = [program] + list(args or [])
    log.info("运行程序: %s（cwd=%s timeout=%ds）", " ".join(cmd), cwd or "-", timeout)
    try:
        status, code, output = proc.run_capture(
            cmd,
            cwd=cwd,
            env=shells.build_env(),
            timeout=timeout,
            cancel=proc.cancel_event(),
            merge_stderr=False,
            encoding=_console_output_encoding(),
        )
    except OSError as e:
        log.error("程序启动失败: %s（%s）", e, " ".join(cmd))
        return f"启动失败: {e}"
    if status == "cancelled":
        log.warn("程序被回合中断: %s", " ".join(cmd))
        return CommandOutput("程序已被中断（进程树已终止）", output_text=output or "", exit_status="已中断")
    if status == "timeout":
        log.warn("程序超时（>%ds）: %s", timeout, " ".join(cmd))
        return CommandOutput(f"程序超时（>{timeout}s）", output_text=output or "", exit_status="超时")
    if code != 0:
        log.warn("程序退出码 %d: %s", code, " ".join(cmd))
        # 退出码进返回值：与 execute_command 同口径，供失败启发式与模型感知
        return CommandOutput(f"命令退出码 {code}\n{output}".strip(), code, output or "")
    return CommandOutput(output.strip() or "命令退出码 0", code, output or "")


# ----- webfetch：以真实浏览器头抓取页面，剥离脚本/导航/广告等噪音，
# 块级结构转 markdown 文本返回；bs4+lxml 缺失时优雅降级为依赖提示 -----

_WEBFETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}
_WEBFETCH_MAX_BYTES = 5 * 1024 * 1024  # 响应体上限，防超大页面
_WEBFETCH_MAX_CHARS = 50000            # 返回文本硬顶，webfetch 无外置兜底，防撑爆上下文
_WEBFETCH_DROP_TAGS = frozenset({
    "script", "style", "noscript", "template", "svg", "iframe", "object", "embed",
    "link", "meta", "head", "nav", "header", "footer", "aside", "form", "button",
    "select", "option", "input", "textarea", "label", "dialog",
})
_WEBFETCH_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary", "search"})
_WEBFETCH_NOISE_HINTS = (
    "advert", "sponsor", "promo", "cookie", "consent", "gdpr", "newsletter",
    "subscribe", "breadcrumb", "social-share", "share-bar", "popup", "banner",
)
_WEBFETCH_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_WEBFETCH_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "i",
    "kbd", "mark", "q", "s", "samp", "small", "span", "strong", "sub", "sup",
    "time", "u", "var", "wbr", "font", "big", "strike", "del", "ins",
})
# 正文图片保留：下载落盘并原位标注路径，供多模态模型读取理解
_WEBFETCH_MAX_IMAGES = 20              # 单页保留上限，防图片瀑布页
_WEBFETCH_IMG_MAX_BYTES = 10 * 1024 * 1024
_WEBFETCH_IMG_TIMEOUT = 10             # 单图下载超时
_WEBFETCH_IMG_WORKERS = 8
# 图片生命周期跟随所属会话活跃度，启动时探测会话文件 mtime：
# 会话 1 天无更新或已不存在则整目录回收，活跃会话的单图按 mtime 封顶 30 天
_WEBFETCH_SESSION_IDLE = 86400
_WEBFETCH_IMG_MAX_AGE = 30 * 86400
_WEBFETCH_IMG_SKIP_HINTS = (           # 装饰图 URL 启发式：icon/logo/头像/占位
    "icon", "favicon", "logo", "sprite", "avatar", "emoji", "spacer",
    "pixel", "blank", "badge", "rating",
)
_WEBFETCH_IMG_LAZY_ATTRS = ("src", "data-src", "data-original", "data-lazy-src", "data-srcset")

# 不可信网页文本净化：剥 C0/C1/DEL 控制字符（含 ESC，防终端注入）但放行 \n，
# tab 是 C0 之一同时被剥——终端按 8 列制表位展开而 wcwidth 记 1 列，
# 放行会破坏 inline 渲染的行宽记账；\r 只作行尾归一（\r\n/\r → \n）。
# markdown 结构（换行）保留，与 web-search 插件整行拍平的策略不同：webfetch 返回结构化正文
_WEBFETCH_CTRL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")


def _webfetch_sanitize(text: str) -> str:
    """网页文本进上下文/渲染前的净化：行尾归一 + 剥控制字符（换行保留）"""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return _WEBFETCH_CTRL_RE.sub("", text)


def _webfetch_deps():
    """webfetch 依赖 requests/bs4/lxml，缺失返回 None 由调用方给依赖提示"""
    try:
        import requests
        from bs4 import BeautifulSoup, NavigableString, Tag
        return requests, BeautifulSoup, NavigableString, Tag
    except ImportError as e:
        log.warn("webfetch 依赖缺失: %s", e)
        return None


def _webfetch_is_noise(node) -> bool:
    """噪音节点：hidden/aria/role 装饰件、内联隐藏或明显广告追踪 class/id"""
    if node.get("aria-hidden") == "true" or node.get("hidden") is not None:
        return True
    if str(node.get("role") or "").lower() in _WEBFETCH_ROLES:
        return True
    style = str(node.get("style") or "").replace(" ", "").lower()
    if "display:none" in style or "visibility:hidden" in style:
        return True
    sig = " ".join([" ".join(node.get("class") or []), str(node.get("id") or "")]).lower()
    return any(h in sig for h in _WEBFETCH_NOISE_HINTS)


def _webfetch_clean(root) -> None:
    """整棵摘除噪音标签与启发式噪音节点，先收集后摘除，避免遍历中改树"""
    from bs4 import Comment
    doomed = [
        node
        for node in root.find_all(True)
        if node.name.lower() in _WEBFETCH_DROP_TAGS or _webfetch_is_noise(node)
    ]
    for node in doomed:
        node.decompose()
    for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()


def _webfetch_img_dir() -> Path:
    """图片临时保存目录：外置存储下 webfetch_imgs/，无会话退项目根 data/webfetch_imgs，锚定绝对路径防 cwd 漂移"""
    session = memory_mod.get_session()
    if session is not None:
        d = toolstore.store_dir(session.config, session.project_id, session.session_id) / "webfetch_imgs"
    else:
        d = Path(__file__).resolve().parent.parent / "data" / "webfetch_imgs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def webfetch_gc() -> None:
    """启动时图片回收：遍历各会话的 webfetch_imgs，会话文件 1 天无更新或不存在则整目录释放，
    活跃会话内单图 mtime 超 30 天封顶删除；异常不阻塞启动。"""
    try:
        session = memory_mod.get_session()
        config = getattr(session, "config", None) if session is not None else None
        data = (getattr(config, "data", None) or {}) if config is not None else {}
        ctx_cfg = data.get("context") or {}
        base_raw = ctx_cfg.get("persist_dir") or "data/toolcalls"
        root = Path(base_raw)
        if not root.is_absolute():
            root = Path(__file__).resolve().parent.parent / base_raw
        sessions_root = Path(__file__).resolve().parent.parent / "data" / "sessions"
        if not root.is_dir():
            return
        now = time.time()
        freed = 0
        for project_dir in root.iterdir():
            if not project_dir.is_dir():
                continue
            for sid_dir in project_dir.iterdir():
                imgs_dir = sid_dir / "webfetch_imgs"
                if not imgs_dir.is_dir():
                    continue
                session_file = sessions_root / project_dir.name / f"{sid_dir.name}.json"
                if not session_file.exists() or now - session_file.stat().st_mtime > _WEBFETCH_SESSION_IDLE:
                    shutil.rmtree(imgs_dir, ignore_errors=True)
                    freed += 1
                    log.info("webfetch 回收：会话 %s/%s 已闲置，释放图片目录", project_dir.name, sid_dir.name)
                    continue
                for img in list(imgs_dir.iterdir()):
                    try:
                        if img.is_file() and now - img.stat().st_mtime > _WEBFETCH_IMG_MAX_AGE:
                            img.unlink()
                    except OSError as exc:
                        log.warn("webfetch 图片清理失败 %s: %s", img, exc)
        if freed:
            log.info("webfetch 启动回收完成：%d 个闲置会话图片目录已释放", freed)
    except Exception as exc:
        log.warn("webfetch 图片回收异常（忽略）: %r", exc)


def _webfetch_img_src(img) -> str:
    """取图片地址：src 优先，依次回退常见懒加载属性；srcset 取首个 URL"""
    for attr in _WEBFETCH_IMG_LAZY_ATTRS:
        raw = str(img.get(attr) or "").strip()
        if raw:
            return raw.split(",")[0].strip().split(" ")[0] if attr == "data-srcset" else raw
    return ""


def _webfetch_img_rejected(src: str, img) -> bool:
    """装饰图判定：URL 含 icon/logo/头像等提示词，或声明确尺寸小于 64px"""
    low = src.lower()
    if any(h in low for h in _WEBFETCH_IMG_SKIP_HINTS):
        return True
    for dim in ("width", "height"):
        m = re.search(r"\d+", str(img.get(dim) or ""))
        if m and int(m.group()) < 64:
            return True
    return False


def _webfetch_collect_images(root, Tag) -> list:
    """收集正文根内有效图片：[(img_tag, key, alt, raw_src)]；key=绝对 URL 或 data URI 的 sha1"""
    from urllib.parse import urljoin
    targets, seen = [], set()
    for img in root.find_all("img"):
        raw = _webfetch_img_src(img)
        if not raw or _webfetch_img_rejected(raw, img):
            continue
        if raw.startswith("data:image/"):
            key = "data:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
        else:
            key = urljoin(_webfetch_page_url[0], raw) if _webfetch_page_url[0] else raw
        if key in seen:
            continue
        seen.add(key)
        targets.append((img, key, str(img.get("alt") or "").strip(), raw))
    return targets[:_WEBFETCH_MAX_IMAGES]


_webfetch_page_url = [""]  # 当前抓取页面 URL，相对图片地址拼接用


def _webfetch_save_image(key: str, content: bytes, mime: str) -> Path:
    """图片落盘：文件名=sha1 前 12 位+扩展名，扩展名按 mime→URL 后缀→.img 兜底"""
    ext = {
        "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
        "image/webp": ".webp", "image/svg+xml": ".svg", "image/bmp": ".bmp",
        "image/x-icon": ".ico", "image/avif": ".avif",
    }.get(mime.split(";")[0].strip().lower())
    if not ext:
        m = re.search(r"\.(\w{2,5})(?:[?#]|$)", key)
        ext = f".{m.group(1).lower()}" if m else ".img"
    path = _webfetch_img_dir() / f"img_{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}{ext}"
    if not path.exists():
        path.write_bytes(content)
    return path


def _webfetch_download_images(targets: list) -> dict:
    """并发下载图片 → {key: 原位标注文本}；失败单图标注不阻塞正文"""
    deps = _webfetch_deps()
    if deps is None:
        return {}
    requests = deps[0]
    from urllib.parse import urljoin
    from concurrent.futures import ThreadPoolExecutor

    def fetch_one(item: tuple):
        _, key, _, raw = item
        try:
            if raw.startswith("data:image/"):
                head, _, b64 = raw.partition(",")
                mime = head[5:].split(";")[0] or "image/png"
                content = base64.b64decode(b64, validate=False)
            else:
                headers = dict(_WEBFETCH_HEADERS)
                headers["Accept"] = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
                headers["Referer"] = _webfetch_page_url[0]
                headers["Sec-Fetch-Dest"] = "image"
                headers["Sec-Fetch-Mode"] = "no-cors"
                headers["Sec-Fetch-Site"] = "cross-site"
                headers["Cache-Control"] = ""
                with requests.get(key, headers=headers, timeout=_WEBFETCH_IMG_TIMEOUT, stream=True) as r:
                    r.raise_for_status()
                    mime = (r.headers.get("Content-Type") or "").lower()
                    buf = []
                    total = 0
                    for chunk in r.iter_content(65536):
                        buf.append(chunk)
                        total += len(chunk)
                        if total > _WEBFETCH_IMG_MAX_BYTES:
                            return key, "超限未保存"
                    content = b"".join(buf)
            path = _webfetch_save_image(key, content, mime)
            return key, f"已保存: {path}"
        except Exception as exc:
            log.debug("webfetch 图片下载失败 %s: %s", key[:120], exc)
            return key, "下载失败"

    with ThreadPoolExecutor(max_workers=_WEBFETCH_IMG_WORKERS) as pool:
        results = dict(pool.map(fetch_one, targets))
    return {key: f"[图: {alt} | {results[key]} | read 可查看]" if alt else f"[图 | {results[key]} | read 可查看]"
            for _, key, alt, _raw in targets}


def _webfetch_inline(node, Tag, img_map: dict) -> str:
    """行内聚合并保留结构：链接 [text](href)、图片原位标注保存路径；块级/列表文本交给 block 层"""
    parts = []
    for child in node.children:
        if isinstance(child, Tag):
            name = child.name.lower()
            if name == "br":
                parts.append("\n")
            elif name in ("ul", "ol"):
                continue  # 嵌套列表由 block 层负责，避免重复渲染
            elif name == "a":
                text = _webfetch_inline(child, Tag, img_map).strip()
                href = str(child.get("href") or "").strip()
                if text and href and not href.startswith(("javascript:", "#")):
                    parts.append(f"[{text}]({href})" if href != text else text)
                else:
                    parts.append(text)
            elif name == "img":
                src = _webfetch_img_src(child)
                key = None
                if src:
                    if src.startswith("data:image/"):
                        key = "data:" + hashlib.sha1(src.encode("utf-8")).hexdigest()[:12]
                    else:
                        from urllib.parse import urljoin
                        key = urljoin(_webfetch_page_url[0], src) if _webfetch_page_url[0] else src
                parts.append(img_map.get(key, "") if key else "")
            elif name in _WEBFETCH_INLINE_TAGS:
                parts.append(_webfetch_inline(child, Tag, img_map))
            else:
                parts.append(_webfetch_inline(child, Tag, img_map))
        else:
            parts.append(str(child))
    return "".join(parts)


def _webfetch_blocks(node, Tag, NavigableString, lines: list, img_map: dict, indent: int = 0) -> None:
    """块级渲染：标题/段落/列表/表格/代码块各自成行，容器递归、行内子聚合成分段"""
    name = (node.name or "").lower()

    def push(text: str) -> None:
        text = re.sub(r"[ \t\r\xa0]+", " ", text).strip()
        if text:
            lines.append(("    " * indent + text) if indent else text)
            lines.append("")

    if name in _WEBFETCH_HEADINGS:
        push("#" * int(name[1]) + " " + _webfetch_inline(node, Tag, img_map))
    elif name == "pre":
        text = node.get_text().strip("\n")
        if text.strip():
            lines.append("```")
            lines.extend(text.splitlines())
            lines.append("```")
            lines.append("")
    elif name in ("ul", "ol"):
        for i, li in enumerate(node.find_all("li", recursive=False), 1):
            marker = f"{i}. " if name == "ol" else "- "
            lines.append("    " * indent + marker + re.sub(r"\s+", " ", _webfetch_inline(li, Tag, img_map)).strip())
            for sub in li.find_all(["ul", "ol"], recursive=False):
                _webfetch_blocks(sub, Tag, NavigableString, lines, img_map, indent + 1)
        lines.append("")
    elif name == "table":
        for tr in node.find_all("tr"):
            cells = [re.sub(r"\s+", " ", _webfetch_inline(c, Tag, img_map)).strip() for c in tr.find_all(["td", "th"], recursive=False)]
            if any(cells):
                lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
    elif name in ("p", "blockquote", "figcaption", "dt", "dd", "summary", "dl"):
        push(_webfetch_inline(node, Tag, img_map))
    else:
        buf = []
        for child in node.children:
            if isinstance(child, Tag):
                cname = child.name.lower()
                if cname == "br":
                    buf.append("\n")
                elif cname in _WEBFETCH_INLINE_TAGS or cname == "a" or cname == "img":
                    buf.append(_webfetch_inline(child, Tag, img_map))
                else:
                    push(" ".join(buf))
                    buf = []
                    _webfetch_blocks(child, Tag, NavigableString, lines, img_map, indent)
            else:
                buf.append(str(child))
        push(" ".join(buf))


def _webfetch_render(soup, page_url: str) -> tuple:
    from bs4 import NavigableString, Tag
    title = str(soup.title.string).strip() if soup.title and soup.title.string else ""  # head 剥离前取
    _webfetch_page_url[0] = page_url
    _webfetch_clean(soup)
    candidates = list(soup.find_all(["main", "article"]))
    candidates += list(soup.find_all(attrs={"role": "main"}))
    candidates += list(soup.find_all(attrs={"itemprop": "articleBody"}))
    root = max(candidates, key=lambda c: len(c.get_text()), default=None) or soup.body or soup
    targets = _webfetch_collect_images(root, Tag)
    img_map = _webfetch_download_images(targets) if targets else {}
    lines: list = []
    _webfetch_blocks(root, Tag, NavigableString, lines, img_map)
    return title, "\n".join(lines)


@register.register(
    name="webfetch",
    description=(
        "Fetch a web page with real-browser headers and return the cleaned main "
        "text as markdown (scripts/nav/ads stripped). Content images are saved "
        "to disk and annotated in place with their paths — use read to "
        "view them. Use this instead of curl/wget in execute_command"),
    usage="webfetch <url> [timeout]",
    schema={
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Full URL, must start with http(s)://",
            },
            "timeout": {
                "type": "integer",
                "description": "Request timeout in seconds, optional, default 30, clamped to 1-120",
            },
        },
        "required": ["url"],
    },
)
def webfetch(url: str, timeout: int = 30) -> str:
    """网页抓取：真实浏览器行为+噪音剥离+正文提取；正文图片下载落盘并原位标注路径供多模态读取"""
    deps = _webfetch_deps()
    if deps is None:
        return "webfetch 依赖缺失（requests/beautifulsoup4/lxml），请 pip install -r requirements.txt"
    requests, BeautifulSoup, _, Tag = deps

    url = str(url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        return f"URL 需以 http(s):// 开头: {url}"
    try:
        seconds = int(timeout)
    except (TypeError, ValueError):
        seconds = 30
    seconds = max(1, min(seconds, 120))

    log.info("webfetch: %s（timeout=%ds）", url, seconds)
    try:
        with requests.get(
            url,
            headers=_WEBFETCH_HEADERS,
            timeout=seconds,
            allow_redirects=True,
            stream=True,
        ) as resp:
            resp.raise_for_status()
            chunks = []
            total = 0
            for chunk in resp.iter_content(chunk_size=65536):
                chunks.append(chunk)
                total += len(chunk)
                if total > _WEBFETCH_MAX_BYTES:
                    log.warn("webfetch 响应超限截断: %s（>%d bytes）", url, _WEBFETCH_MAX_BYTES)
                    break
            content = b"".join(chunks)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            final_url = str(resp.url)
    except requests.exceptions.Timeout:
        return f"抓取超时（>{seconds}s）: {url}"
    except requests.exceptions.SSLError as e:
        return f"SSL 错误: {e}"
    except requests.exceptions.RequestException as e:
        log.warn("webfetch 失败: %s（%s）", url, e)
        return f"抓取失败: {e}"

    if "application/json" in ctype:
        text = content.decode("utf-8", errors="replace")
    elif "html" in ctype or "xml" in ctype or "text" in ctype or not ctype:
        soup = BeautifulSoup(content, "lxml")  # type: ignore[arg-type]
        if soup.find("html") is None and b"<html" not in content[:2048].lower():
            # 非 HTML 响应如 text/plain 纯文本，按文本直出
            text = content.decode("utf-8", errors="replace")
        else:
            title, body = _webfetch_render(soup, final_url)
            meta = "\n".join(filter(None, [title and f"# {title}", f"来源: {final_url}"]))
            text = (meta + "\n\n" + body) if meta else body
    else:
        return f"不支持的内容类型: {ctype or '未知'}（仅支持 html/xml/json/text）"

    # 不可信外部内容统一净化：剥控制字符（含 ESC 终端注入面）、行尾归一；
    # 三条内容路径（html/json/text）的产出都要过，防裸字节混进上下文与渲染层
    text = _webfetch_sanitize(text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > _WEBFETCH_MAX_CHARS:
        text = text[:_WEBFETCH_MAX_CHARS] + f"\n\n[内容已截断：原始 {len(text)} 字符，上限 {_WEBFETCH_MAX_CHARS}]"
    log.debug("webfetch 完成: %s（%d 字符）", final_url, len(text))
    return text or "（页面无有效正文）"


@register.register(
    name="write_plan",
    description="Write or replace the current task plan",
    usage="write_plan <title> <content> [complexity]",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Plan title"},
            "content": {"type": "string", "description": "Plan body in markdown"},
            "complexity": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "Task complexity",
            },
        },
        "required": ["title", "content"],
    },
)
def write_plan(title: str, content: str, complexity: str = "medium", external_handler=None) -> str:
    """计划编写；用户参与型，预留外部 API 接口"""
    session = _session()
    if session is None:
        log.warn("write_plan 失败：记忆会话未初始化")
        return "记忆会话未初始化"
    plan = session.set_plan(title, content, complexity=complexity)
    hooks.call_user_participating(
        "plan_generate",
        {"plan": plan, "mode": "write"},
        handler=external_handler,
    )
    return json.dumps(plan, ensure_ascii=False)


@register.register(
    name="update_plan",
    description="Update fields of the current task plan",
    usage="update_plan [title] [content] [complexity] [status]",
    schema={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "New plan title"},
            "content": {"type": "string", "description": "New plan body"},
            "complexity": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "New complexity",
            },
            "status": {
                "type": "string",
                "enum": ["draft", "confirmed", "executing", "done"],
                "description": "Plan status",
            },
        },
        "required": [],
    },
)
def update_plan(
    title: Optional[str] = None,
    content: Optional[str] = None,
    complexity: Optional[str] = None,
    status: Optional[str] = None,
    external_handler=None,
) -> str:
    """计划更新；用户参与型，预留外部 API 接口"""
    session = _session()
    if session is None:
        return "记忆会话未初始化"
    if title is not None:
        session.plan["title"] = title
    if content is not None:
        session.plan["content"] = content
    if complexity is not None:
        session.plan["complexity"] = complexity
    if status is not None:
        session.plan["status"] = status
    hooks.call_user_participating(
        "plan_generate",
        {"plan": session.plan, "mode": "update"},
        handler=external_handler,
    )
    return json.dumps(session.plan, ensure_ascii=False)


@register.register(
    name="generate_steps",
    description="Generate execution steps for the current task",
    usage="generate_steps <steps>",
    schema={
        "type": "object",
        "properties": {
            "steps": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Ordered step titles",
            },
        },
        "required": ["steps"],
    },
)
def generate_steps(steps: List[str], external_handler=None) -> str:
    """步骤生成，用户参与型预留外部 API；步骤由主 LLM 结构化传入，清洗空行并钳制数量，超限报错交模型自纠"""
    session = _session()
    if session is None:
        return "记忆会话未初始化"
    if isinstance(steps, str):
        steps = steps.splitlines()  # 弱模型可能传单个字符串而非数组：按行容错
    cleaned = [str(s).strip() for s in (steps or []) if str(s).strip()]
    if not cleaned:
        return "步骤列表为空：请提供可执行步骤"
    if len(cleaned) > 15:
        return f"步骤过多（{len(cleaned)} 条）：请合并为3-8条关键步骤后重新调用"
    payload = {"steps": cleaned}
    external_result = hooks.call_user_participating(
        "step_generate",
        payload,
        handler=external_handler,
        default=None,
    )
    steps = external_result["steps"] if isinstance(external_result, dict) else cleaned
    if not isinstance(steps, list):
        steps = cleaned
    session.set_steps(list(steps))
    if session.plan.get("status") in ("draft", "confirmed"):
        session.update_plan_status("executing")
    return json.dumps(session.steps, ensure_ascii=False)


@register.register(
    name="update_step_status",
    description="Update status of one execution step",
    usage="update_step_status <step_id> <status> [detail]",
    schema={
        "type": "object",
        "properties": {
            "step_id": {"type": "integer", "description": "Step id"},
            "status": {
                "type": "string",
                "enum": ["pending", "running", "done", "failed"],
                "description": "New step status",
            },
            "detail": {"type": "string", "description": "Optional detail"},
        },
        "required": ["step_id", "status"],
    },
)
def update_step_status(step_id: int, status: str, detail: str = "", external_handler=None) -> str:
    """步骤状态更新；用户参与型，预留外部 API 接口"""
    session = _session()
    if session is None:
        log.warn("update_step_status 失败：记忆会话未初始化")
        return "记忆会话未初始化"
    target = session.update_step_status(step_id, status, detail=detail)
    if target is None:
        return f"步骤不存在: {step_id}"
    if external_handler is not None:
        hooks.call_user_participating("step_update", {"step": target}, handler=external_handler)
    return json.dumps(target, ensure_ascii=False)


@register.register(
    name="computer_use",
    description=(
        "External computer-use interface for native GUI operations such as "
        "screenshot, click and type. Requires an external handler configured "
        "via config.external_apis.computer_use or a runtime hook (the bundled "
        "computer-use plugin installs one1); without one the call returns a "
        "setup hint"
    ),
    usage="computer_use <action> [params]",
    schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": "Action name, e.g. click, type, screenshot",
            },
            "params": {
                "type": "object",
                "description": "Action parameters",
            },
        },
        "required": ["action"],
    },
)
def computer_use(action: str, params: Optional[dict] = None, external_handler=None) -> str:
    """computer-use 能力，必须经外部 API 接入；处理器返回 dict 可携带 images 本地图片路径列表，
    执行层摘出随工具结果回注，多模态约定同 read 的图片分支"""
    log.info("computer_use: %s params=%s", action, sorted((params or {}).keys()))
    result = hooks.call_user_participating(
        "computer_use",
        {"action": action, "params": params or {}},
        handler=external_handler,
        default=None,
    )
    if result is None:
        log.warn("computer_use 未配置外部接口: action=%s", action)
        return json.dumps(
            {
                "ok": False,
                "message": "未配置 computer_use 外部接口",
                "hint": "在 config.external_apis.computer_use 填入 URL 或运行时 register_hook",
            },
            ensure_ascii=False,
        )
    if isinstance(result, str):
        return result
    return json.dumps(result, ensure_ascii=False)


@register.register(
    name="write_memory",
    description="Write a memory entry to a function-named global Markdown file, or create a project keyword memory file",
    usage="write_memory <function_or_keyword> <content> <type>",
    schema={
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "Global: function/category file name such as Agent; project: memory keyword"},
            "content": {"type": "string", "description": "Memory body in markdown"},
            "type": {
                "type": "string",
                "enum": ["global", "project"],
                "description": "global = applies to all projects, body injected into every turn's context; project = current project only, only the keyword enters the index and the body must be read via read_memory",
            },
        },
        "required": ["keyword", "content", "type"],
    },
)
def write_memory(keyword: str, content: str, type: str = "project") -> str:
    """写入全局功能记忆或新建项目关键词记忆"""
    session = memory_mod.get_memory_session()
    if session is None:
        return "记忆会话未初始化"
    if type not in ("global", "project"):
        return "参数错误: type 必须为 global 或 project"
    status, key = session.write_memory_file(type, keyword, content)
    if status == "readonly":
        return "写入失败: 当前为隔离会话（后台工作流实例），不能修改长期记忆；请把结论写进最终输出"
    if status == "exists":
        return f"写入失败: 项目关键词「{key}」的记忆已存在，请改用 update_memory 更新内容"
    if status == "invalid":
        return "写入失败: keyword 清洗后为空（含非法字符或过长），请换一个简短关键词"
    if status == "error":
        return "写入失败: 文件系统错误，详见日志"
    scope_name = "全局" if type == "global" else "项目"
    action = "已追加到" if status == "appended" else "已写入"
    tip = "该功能文件随每轮上下文常驻注入。" if type == "global" else "关键词已入索引，正文需 read_memory 按需读取。"
    return f"{action}{scope_name}记忆「{key}」。{tip}"


@register.register(
    name="update_memory",
    description="Update a memory file (optional rename via new_keyword1): project keyword memories are fully replaced, global function files merge by '## section' keeping unmentioned sections",
    usage="update_memory <keyword> <content> <type> [new_keyword]",
    schema={
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "Keyword of the memory to update"},
            "content": {
                "type": "string",
                "description": "New memory body; for global files only the '## sections' present here are replaced and the rest are kept, project files are replaced as a whole",
            },
            "type": {
                "type": "string",
                "enum": ["global", "project"],
                "description": "Memory scope, global or project",
            },
            "new_keyword": {"type": "string", "description": "Optional new keyword; renaming moves the file"},
        },
        "required": ["keyword", "content", "type"],
    },
)
def update_memory(keyword: str, content: str, type: str = "project", new_keyword: str = "") -> str:
    session = memory_mod.get_memory_session()
    if session is None:
        return "记忆会话未初始化"
    if type not in ("global", "project"):
        return "参数错误: type 必须为 global 或 project"
    status, key = session.update_memory_file(type, keyword, content, new_keyword)
    if status == "readonly":
        return "更新失败: 当前为隔离会话（后台工作流实例），不能修改长期记忆"
    if status == "missing":
        return f"更新失败: 关键词「{key}」的记忆不存在，可先用 write_memory 新建"
    if status == "conflict":
        return f"更新失败: 新关键词「{key}」已存在，请换一个或先删除"
    if status == "invalid":
        return "更新失败: 关键词清洗后为空，请检查 keyword/new_keyword"
    if status == "error":
        return "更新失败: 文件系统错误，详见日志"
    return f"已更新记忆「{key}」内容" if key == keyword else f"已更新并改名: 「{keyword}」->「{key}」"


@register.register(
    name="read_memory",
    description="Read one or more project memory files by keyword (results are kept across turns, not stripped; multiple keywords return concatenated bodies1)",
    usage="read_memory <keywords...>",
    schema={
        "type": "object",
        "properties": {
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Project memory keywords to read, see the [项目记忆索引] section; global memory bodies are already injected into context and need no read",
            },
        },
        "required": ["keywords"],
    },
)
def read_memory(keywords: Optional[List[str]] = None) -> str:
    """按关键词读取项目记忆正文；结果入工具白名单，跨回合保留不被剥离"""
    session = memory_mod.get_memory_session()
    if session is None:
        return "记忆会话未初始化"
    keys = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not keys:
        return "参数错误: keywords 至少提供一个关键词"
    found, missing = [], []
    for k in keys:
        text = session.read_memory_file("project", k)
        if text is None:
            missing.append(k)
        else:
            key = session.sanitize_keyword(k)
            found.append(f"## {key}\n{text.strip()}")
    parts = []
    if found:
        parts.append("\n\n".join(found))
    if missing:
        parts.append("未找到的关键词: " + "、".join(missing) + "（当前项目记忆索引见 [项目记忆索引]）")
    return "\n\n".join(parts)


@register.register(
    name="delete_memory",
    description="Delete a function-named global memory file or project keyword memory file",
    usage="delete_memory <keyword> <type>",
    schema={
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "Keyword of the memory to delete"},
            "type": {
                "type": "string",
                "enum": ["global", "project"],
                "description": "Memory scope, global or project",
            },
        },
        "required": ["keyword", "type"],
    },
)
def delete_memory(keyword: str, type: str = "project") -> str:
    session = memory_mod.get_memory_session()
    if session is None:
        return "记忆会话未初始化"
    if type not in ("global", "project"):
        return "参数错误: type 必须为 global 或 project"
    status, key = session.delete_memory_file(type, keyword)
    if status == "readonly":
        return "删除失败: 当前为隔离会话（后台工作流实例），不能修改长期记忆"
    if status == "missing":
        return f"删除失败: 关键词「{key}」的记忆不存在"
    if status == "invalid":
        return "删除失败: 关键词清洗后为空"
    if status == "error":
        return "删除失败: 文件系统错误，详见日志"
    return f"已删除{('全局' if type == 'global' else '项目')}记忆「{key}」"


@register.register(
    name="load_skill",
    description="Load the full SKILL.md guide of a skill listed in [可用技能]; call it when the task matches a listed skill, then follow its instructions",
    usage="load_skill <skill>",
    schema={
        "type": "object",
        "properties": {
            "skill": {"type": "string", "description": "Skill name, see the [可用技能] list"},
        },
        "required": ["skill"],
    },
)
def load_skill(skill: str) -> str:
    """技能正文按需加载，渐进式披露第二层；超限由 add_tool_result 行内限额统一外置"""
    from core import skills as skills_mod

    session = _session()
    loader = skills_mod.get_loader(session.config if session is not None else None)
    if loader is None:
        return "技能系统未启用（config.skills.enabled 或缺少 pyyaml）"
    loaded = loader.load(skill)
    if loaded is None:
        names = ", ".join(loader.list_names()) or "（无）"
        return f"技能不存在: {skill}。可用技能: {names}"
    parts = [f"[技能: {loaded.name}] 来源 {loaded.path}", "", loaded.body]
    extras = loaded.scripts + loaded.references
    if extras:
        lines = "\n".join(f"- {p}" for p in extras)
        parts.append(f"\n[配套资源（按需用 read 工具查看；脚本经 run_command 执行）]\n{lines}")
    return "\n".join(parts)


@register.register(
    name="tool_search",
    description=(
        "Search tools whose definitions are not loaded by default (rarely used built-ins and MCP tools) "
        "and activate the matches so they can be called from the next turn on. Pass keywords, or "
        "'select:name1,name2' to activate exact tools; an empty query lists every deferred tool"
    ),
    usage="tool_search [query] [max_results]",
    schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keywords describing the capability needed, or 'select:name1,name2'; empty lists all deferred tools",
            },
            "max_results": {
                "type": "integer",
                "description": "Max number of tools to activate for a keyword query (default 5)",
            },
        },
        "required": [],
    },
)
def tool_search(query: str = "", max_results: int = 0) -> str:
    """延迟工具检索与激活：写入当前回合绑定的激活集合，下一轮请求的工具清单即包含命中项"""
    from core import toolsearch

    activated, config = toolsearch.current_scope()
    if activated is None:
        return "当前运行环境不支持工具检索"
    return toolsearch.search(query, config, activated, int(max_results or 0) or None)
