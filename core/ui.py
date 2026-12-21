import difflib
import functools
import json
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import unquote, urlparse
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.text import Text

    HAS_RICH = True
except ImportError:
    HAS_RICH = False
    Console = None  # type: ignore

from core import commands as cmdsys
from core import file as file_mod
from core import hooks as hooks_mod
from core import keymap as keymap_mod
from core import mcp as mcp_mod
from core import memory as memory_mod
from core import pasteboard
from core import plugins as plugins_mod
from core import policy
from core import snapshot as snapshot_mod
from core import subagent as subagent_mod
from core import toolstore as toolstore_mod
from core import tokens as tokenmod
from core.tools import tool_failure_hint
from core.keymap import Action, Context, Keymap
from core.textbuf import TextBuffer
from wcwidth import wcwidth
from core.config import (
    THEME_DIR,
    THINKING_OPTIONS,
    make_model_name,
)
from core.log import get_logger, init as init_logging
from core.settings import SettingsPanelMixin
from core.inline_render import InlineRenderer
# 渲染器已独立到 core/render.py：此处完整回导其模块级名字，保持 ui 对外命名空间
# 与拆分前一致（core/settings.py 等仍按 ui._clip / ui._pad … 访问）。
from core.render import (
    DEFAULT_COLORS,
    Layout,
    RenderMixin,
    TIPS,
    TreeNode,
    _ANSI_RE,
    _DIFF_ADD_BG,
    _DIFF_DEL_BG,
    _HINT_ROTATE_SECONDS,
    _MOUSE_Y_OFFSET,
    _PHASE_POOLS,
    _SPINNER_FRAMES,
    _STATUS_ICON,
    _STREAM_THINKING_LINES,
    _THINKING_PHRASES,
    _TOOL_CMD,
    _TOOL_EDIT,
    _TOOL_WRITE,
    _TREE_FOLD_KINDS,
    _TREE_INLINE_CAP,
    _bg,
    _char_width,
    _clip,
    _clip_keep_ansi,
    _command_head,
    _copy_to_clipboard,
    _diff_wrapped,
    _display_width,
    _enable_windows_ansi,
    _fg,
    _git_branch,
    _hex_rgb,
    _hl_rows_wrapped,
    _lexer_for,
    _logo_frames,
    _mix,
    _oneline,
    _pad,
    _scrollbar_geometry,
    _term_size,
    _wrap,
    _wrap_keep_ansi,
    _wrap_line,
    load_theme,
    split_at_cells,
)

log = get_logger("ui")

# open_link 拒绝直接执行的高危扩展（消息内链接可被注入，Ctrl+单击不得运行程序）
_EXECUTABLE_EXTS = {
    ".exe", ".bat", ".cmd", ".com", ".scr", ".pif", ".msi", ".lnk",
    ".ps1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh", ".hta", ".jar",
}


def open_link(url: str) -> bool:
    """打开链接：http(s) 走浏览器；本地文件（相对 cwd/绝对路径/file://）走系统默认程序；
    可执行类扩展一律拒绝（消息正文可被注入链接，Ctrl+单击不得直接运行程序）"""
    u = str(url or "").strip()
    if not u:
        return False
    low = u.lower()
    try:
        if low.startswith(("http://", "https://")):
            return bool(webbrowser.open(u))
        if low.startswith("file://"):
            path = unquote(urlparse(u).path)
            if len(path) > 2 and path[0] == "/" and path[2] == ":":
                path = path[1:]  # "/D:/x" → "D:/x"
            u = path
        p = Path(u)
        if not p.is_absolute():
            p = Path.cwd() / p
        if p.suffix.lower() in _EXECUTABLE_EXTS:
            log.warn("open_link 拒绝可执行文件: %s", p)
            return False
        if p.exists() and hasattr(os, "startfile"):
            os.startfile(str(p))  # noqa: S606 - 用户显式 Ctrl+单击触发
            return True
        return False
    except Exception as exc:
        log.debug("open_link 失败: %r (%r)", u, exc)
        return False

from core.llm import CANCELLED as CANCEL_RESULT

_CONSOLE = Console(soft_wrap=True, force_terminal=True) if (HAS_RICH and Console is not None) else None
_app: Optional["TuiApp"] = None

# 对话框串行锁：UI 请求槽（app._ui_req）同一时刻只服务一个请求，并发申请排队弹面板（否则先到的永远等不到应答）
DIALOG_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# UI 请求桥工厂：回合线程与后台线程（工作流实例/子代理/远控）弹交互面板的统一
# 通道。一律走请求槽（app.request_ui/wait_ui）：TUI 由 read_line 命令 handler 直接
# 弹面板的场景不经本工厂（走槽会无人服务而死锁）；等待循环退出条件：槽位被
# 后到请求顶掉 / 取消探针命中（ask 面板自带的超时在面板内处理）


def _request_ui_wait(app, kind: str, payload: dict, cancelled=None):
    """统一请求槽交互：持 DIALOG_LOCK 覆盖 request→wait 整个周期（并发申请串行弹窗），
    写槽后自旋等待应答；槽位被顶掉或取消命中即返回取消哨兵"""
    if threading.current_thread() is threading.main_thread() and hasattr(app, "_serve_ui_request"):
        # 死锁仅当请求需主线程 read_line 帧循环服务（交互式 TuiApp）：帧循环正被本调用
        # 占住，请求永远等不到应答。无头/桩 app（同步作答或无帧循环）无此问题，放行。
        raise RuntimeError(f"UI 桥({kind})不可在主线程调用：请直调 show_*_form/choose/read_line 阻塞表单")
    # 锁等待本身可被外部取消：否则队列里的后台任务在持锁者面板结束/取消前
    # 永远停在排队态（cancel 只置事件，这里吃不到）
    while not DIALOG_LOCK.acquire(timeout=0.05):
        if cancelled is not None and cancelled():
            return CANCEL_RESULT
    try:
        req = app.request_ui(kind, payload)
        while not req["event"].wait(0.05):
            if app._ui_req is not req:
                return CANCEL_RESULT
            if cancelled is not None and cancelled():
                req["result"] = CANCEL_RESULT
                req["event"].set()
        return req["result"]
    finally:
        DIALOG_LOCK.release()


def make_ask_bridge(app, cancelled=None):
    """ask_user 弹窗桥工厂：payload 进，结果 dict 出（捕获 cancelled 作为取消探针）"""
    def bridge(payload: dict):
        return _request_ui_wait(app, "ask", payload or {}, cancelled)
    return bridge


def make_choose_bridge(app, cancelled=None):
    """choose 选择菜单桥工厂：options[(key, label)] 进，所选 key 出"""
    def bridge(options, prompt: str = ""):
        return _request_ui_wait(app, "choose", {"options": list(options), "prompt": str(prompt or "")}, cancelled)
    return bridge


def make_line_bridge(app, config=None, cancelled=None):
    """单行输入桥工厂：prompt 进，输入行出（config 供 read_line 渲染）"""
    def bridge(prompt: str):
        return _request_ui_wait(app, "line", {"prompt": str(prompt or ""), "config": config}, cancelled)
    return bridge


class _LlmRetryGate:
    """LLM 错误手动重试闸：agent 线程在 wait 上阻塞，主线程按键/插件置位放行"""

    __slots__ = ("error", "retry", "give_up")

    def __init__(self, error: str):
        self.error = error
        self.retry = threading.Event()
        self.give_up = threading.Event()


class TuiApp(SettingsPanelMixin, RenderMixin):
    def __init__(self):
        _enable_windows_ansi()
        self.theme = load_theme("dark")
        self.colors = self.theme["colors"]
        self.RESET = "\033[0m"
        self.C = {k: _fg(v) for k, v in self.colors.items()}
        self.C_HL = _bg(self.colors["highlight_bg"]) + _fg(self.colors["ink"])
        self.project_name = "BAWCode"
        self.git_branch = _git_branch()
        self.model_name = "deepseek-deepseek-chat"
        self.mode = policy.MODE_AUTO
        self.api_key_set = False
        self.messages: List[dict] = []
        self.plan: Dict[str, Any] = {}
        self.steps: List[dict] = []
        self.task = ""
        self.status = "就绪"
        self.tool_count = 0
        self.focus = "input"
        # 粘贴占位机制（core/pasteboard.py）：判定与登记在 PasteBuffer；
        # pending_images 由 _dispatch_key 提交时入队、_agent_turn 逐回合出队编码
        self.paste = pasteboard.PasteBuffer()
        self.pending_images: List[str] = []
        self.config = None  # bind_config 时填充；粘贴 gate 提前读
        # _paste_async：后台图片落盘单槽（后台线程单写、帧尾 _tick_paste_async 取回清空）
        self._paste_async: Optional[Tuple[bool, Any]] = None
        self._paste_async_busy = False
        self._paste_window = 0
        self._paste_key_down = False
        self._paste_image_time = 0.0
        # LLM 错误手动重试闸（agent 线程等待、主线程按键/插件放行；None=非等待态）
        self._llm_retry_gate: Optional[_LlmRetryGate] = None
        self.scroll = 0
        self.input_scroll = 0
        self.cand_scroll = 0
        self.tree_cursor = 0
        # 会话树是否贴底：新消息/内容变长时自动下滑到最新行
        self._tree_follow_tail = True
        self._tree_last_msg_n = 0
        self._tree_generation = 0
        self._tree_archive_cache_key = None
        self._tree_archive_signature = ()
        self._tree_archive_messages = []
        self._tree_session = None
        self._tree_archive_session_id = ""
        self._tree_last_state = None
        self.expanded: Set[str] = set()
        self.collapse_done = True
        self.buffer = TextBuffer()
        self.input_history: List[str] = []
        self.hist_index = -1
        # 历史浏览前的草稿暂存：浏览中 ↓ 回到底部时还原，避免误清空当前输入
        self._hist_draft = ""
        self.candidates: List[dict] = []
        self.candidate_index = 0
        # 文件候选后台扫描：输入停止 SCAN_INTERVAL 后扫第一层，之后每 interval 下钻一层
        self.file_scan = file_mod.CandidateScanner()
        self._file_query: Optional[str] = None
        self._scan_items: Optional[list] = None
        self._cand_text: Optional[str] = None
        self._cand_cursor: int = -1
        self._cand_config = None
        self._init_settings_state()
        self.pending_tool: Optional[dict] = None
        self.token_meter = tokenmod.TokenMeter()
        # 外部装配（main）：使用统计收集器与回合调度器
        self.usage_statistics: Any = None
        self.agent_runner: Any = None
        # 回合末捕获的错误文本（无头 --json 消费；交互模式仅诊断）
        self.last_turn_error: Optional[str] = None
        # 回合内插话/后台调用捕获槽：agent 线程写、回合末读
        self._turn_injected_users: list = []
        self._turn_injected_background_calls: list = []
        # 流式树尾直播状态（agent 线程单写者、帧循环只读，与 app.status 同模式）：
        # streaming_msg 为 {"role","content","thinking","type":"streaming"} dict，不进 session.messages
        self.streaming_msg = None
        # 子代理直播槽：{"id","role","phase","text","tools":[]}，agent 线程经
        # core/subagent.py 单写者写入；与 streaming_msg 分离，避免语义混叠
        self.subagent_stream = None
        self.phase_hint = ""  # 树底阶段提示：思考中/工具调用中/空（完成）
        # 回合进行中标志（main._AgentRunner 镜像写入，跨线程只读）：树回退等操作据此拒绝
        self.busy = False
        # 回合计时与本轮 token 基线：agent 线程回合起始写入，帧循环只读
        self.turn_start_time = 0.0
        self.turn_user_text = ""
        # 流式 token 本地分词的 2 秒节流缓存：(时间戳, token 数)
        self._turn_tok_cache = None
        # Esc 打断回滚后的输入回填单槽：agent 线程写、帧尾取回
        self.restore_input: Optional[str] = None
        # 请求失败回滚后的重发候选（用户原话）：空闲态 Ctrl+Y 直接重发，回合成功后清除
        self.last_failed_text: Optional[str] = None
        # 主循环注册的 Esc 打断回调，返回是否已触发；None=未注册
        self.interrupt_turn_handler: Optional[Callable[[], bool]] = None
        # 回合中插话队列（普通 Enter 提交）：主线程入队、回合循环取走并入当前回合
        self.inject_queue: List[dict] = []
        self.inject_lock = threading.Lock()
        # Ctrl+Q 排队提交标记：read_line 返回后由主循环取回（排队=当前回合结束后新回合）
        self._submit_queued = False
        # 本次提交是否含图片：含图片的提交不插话，排队为新回合（图片按回合起始消费）
        self._submit_has_images = False
        # 树回退（Ctrl+Z）的取消暂存：{"cut","messages","session_id"}；末条 _rollback_note 标记配合校验
        self._conv_stash: Optional[dict] = None
        self.logo_enabled = True
        self.sessions_mode = False
        # 协作模式（/bee）面板组：视图本身与按键解释在 core/bee_view.py，
        # 此处只做帧循环转发；面板组激活即协作激活，不存在"退出视图"状态
        self.bee_view = None  # core.bee_view.BeeView，bind_config 后惰性创建
        self.sessions_items: List[dict] = []
        self.sessions_index = 0
        self._sessions_scroll = 0
        self._sessions_current_id = ""
        self._sessions_confirm_delete = False
        self.sessions_notice = ""
        # markdown 链接命中表（Ctrl+单击打开）：doc 行号 → [(列0, 列1, url)]，随树行重建刷新
        self._frame_links: Dict[int, List[Tuple[int, int, str]]] = {}
        # 工具确认面板：取代输入框位置，↑↓ 选择 · Enter 确认 · 可输入拒绝原因
        self.confirm_mode = False
        # 树底阶段提示的隐藏信号：confirm/ask/choose/line 弹窗执行期间为 True（_serve_ui_request 维护）
        self._dialog_active = False
        self.confirm_tool: dict = {}
        self.confirm_index = 0
        self.confirm_reason_mode = False
        self._confirm_buf = TextBuffer()
        # 询问用户面板（ask_user 工具）：同位置渲染，选项+末位自由输入+可选倒计时
        self.ask_mode = False
        self.ask_spec: dict = {}
        self.ask_index = 0
        self.ask_input_mode = False
        self.ask_multiline = False  # 多行模式：Enter 换行、Ctrl+Enter 提交、粘贴保换行
        self._ask_buf = TextBuffer()
        self.ask_deadline: Optional[float] = None
        self._ask_last_sec = -1
        # UI 请求桥：agent 线程的交互弹窗移交主线程执行（单读者保证）
        self._ui_req: Optional[dict] = None
        self._input_prompt = "> "
        # 渲染接管：rich Live（enter() 时启动）；_frame_time 为固定帧周期（TMP 同款 20fps）
        self._live: Optional["Live"] = None  # 保留字段兼容 leave()；渲染走行级 diff 直写
        self._last_lines: Optional[list] = None
        self._last_w = 0
        self._frame_time = 1.0 / 20
        self._row_meta: Dict[str, int] = {}
        self.keymap = Keymap()
        self.keymap.compile()
        self.keys = {
            "send": "ctrl+enter",
            "newline": "shift+enter",
            "switch_focus": "tab",
            "switch_mode": "shift+tab",
            "complete": "tab",
            "scroll_up": "pageup",
            "scroll_down": "pagedown",
            "expand": ["right", "l"],
            "collapse": ["left", "h"],
            "rollback": "ctrl+z",
            "scroll_v0": 1.0,
            "scroll_hold_ms": 150,
            "scroll_max_step": 20,
            "tip_interval": 5,
        }
        self._entered = False
        self.render_mode = "fullscreen"
        self._inline: Optional[InlineRenderer] = None
        self._flat_nodes: List[Tuple[TreeNode, int, bool, str]] = []
        self._tree_nodes: Optional[List[TreeNode]] = None
        self._tree_sig: Optional[tuple] = None
        self._tree_rows_key: Optional[tuple] = None
        self._tree_rows_cache: Optional[List[str]] = None
        # 节点号 → 渲染行区间 (start, count)：树光标（节点空间）与滚动（行空间）的唯一换算表
        self._node_spans: List[Tuple[int, int]] = []
        self._input_layout = Layout("", width=40)
        self._input_layout_width = 0
        self._cursor_row_key: Optional[tuple] = None
        self._cursor_row_val: Optional[int] = None
        self._cursor_seg_w: int = 0
        self._cursor_col: int = 0
        self._cursor_rel_row: int = 0
        self._hold_dir = ""
        self._hold_start = 0.0
        self._hold_last = 0.0
        self._scroll_drag_grab: Optional[int] = None
        # 自绘选区（文档坐标：_tree_rows 缓存行号 + 单元格）；锚点/焦点 None=无选区
        self._sel_anchor: Optional[Tuple[int, int]] = None
        self._sel_focus: Optional[Tuple[int, int]] = None
        self._sel_dragging = False
        self._sel_sig: Optional[tuple] = None
        self._sel_edge = 0  # 拖拽选区越界方向：-1 顶缘 / +1 底缘 / 0 在树体内

    @property
    def cursor(self) -> int:
        return self.buffer.cursor

    @cursor.setter
    def cursor(self, value: int) -> None:
        self.buffer.set_cursor(value)


    def bind_config(self, config) -> None:
        log.debug(
            "绑定配置: model=%s mode=%s theme=%s",
            getattr(config, "model_name", "-"),
            getattr(config, "mode", "-"),
            getattr(config, "theme", "-"),
        )
        self.config = config
        self.model_name = config.model_name
        self.api_key_set = bool(config.api_key)
        ui_cfg = (config.data or {}).get("ui") or {}
        self.mode = config.mode
        self.load_theme(ui_cfg.get("theme", "dark"))
        # 快捷键（shift+tab 始终可用；switch_mode 为额外可配置键）
        for k in (
            "send",
            "newline",
            "switch_focus",
            "switch_mode",
            "complete",
            "scroll_up",
            "scroll_down",
            "expand",
            "collapse",
            "rollback",
        ):
            if k in ui_cfg and ui_cfg[k] not in (None, ""):
                val = ui_cfg[k]
                if isinstance(val, (list, tuple)):
                    # 多绑定保留整组（expand/collapse 等）
                    self.keys[k] = [str(x).lower() for x in val if x not in (None, "")]
                else:
                    self.keys[k] = str(val).lower()
        if not self.keys.get("switch_mode"):
            self.keys["switch_mode"] = "shift+tab"
        if not self.keys.get("newline"):
            self.keys["newline"] = "shift+enter"
        self.keymap = Keymap()
        self._sync_keymap()
        self.keys["scroll_v0"] = float(ui_cfg.get("scroll_v0", 1.0))
        self.keys["scroll_hold_ms"] = int(ui_cfg.get("scroll_hold_ms", 150))
        self.keys["scroll_max_step"] = int(ui_cfg.get("scroll_max_step", 20))
        self.keys["tip_interval"] = float(ui_cfg.get("tip_interval", 5))
        self.token_meter.set_model(config.model_name, getattr(config, "context_window", 0) or 0)
        self.token_meter.context_window = getattr(config, "context_window", 0) or 0
        self.logo_enabled = bool(ui_cfg.get("logo", True))
        mode = str(ui_cfg.get("render_mode") or "fullscreen").strip().lower()
        self._apply_render_mode(mode if mode in ("fullscreen", "inline") else "fullscreen")

    def _mouse_seq(self) -> str:
        """鼠标：1000h 普通 + 1002h 按钮事件 + 1006h SGR 编码。

        WT/ConPTY 实测：仅 1000h+1006h 时终端不转发滚轮加 1002h 后以 MOUSE_EVENT 记录到达。
        开启鼠标捕获后，终端内文本选择需 Shift+拖拽。关闭用 BAW_MOUSE=0；
        inline 模式不捕获鼠标，滚动与选字交给终端。"""
        if self.render_mode == "inline" or os.environ.get("BAW_MOUSE", "1") == "0":
            return ""
        return "\033[?1000h\033[?1002h\033[?1006h"

    def _apply_render_mode(self, mode: str) -> None:
        """切换全屏/inline 渲染；运行中切换时收尾旧模式的屏幕状态"""
        want_inline = mode == "inline"
        if mode == self.render_mode and want_inline == (self._inline is not None):
            return
        old = self._inline
        self.render_mode = mode
        if mode == "inline":
            self._inline = InlineRenderer(self)
            self.focus = "input"
            self._sel_anchor = self._sel_focus = None
            self._sel_dragging = False
            if self._entered:
                sys.stdout.write("\033[?1000l\033[?1002l\033[?1006l")
                sys.stdout.flush()
                self._inline.request_reprint()
        else:
            self._inline = None
            if self._entered:
                tail = old.close() if old is not None else ""
                sys.stdout.write(tail + "\033[2J\033[3J\033[H" + self._mouse_seq())
                sys.stdout.flush()
            self._last_lines = None
        log.info("渲染模式: %s", mode)

    def enter(self) -> None:
        _enable_windows_ansi()
        if self._entered:
            return
        log.info("进入 TUI 界面")
        # bracketed-paste 默认关闭（见 docstring）；终端模式直接写 stdout
        _bp = os.environ.get("BAW_BRACKETED_PASTE", "")
        _paste_on = _bp == "1" or (_bp == "" and sys.platform != "win32")
        # inline 模式不清屏：历史接在 shell 已有输出之后打印
        clear = "" if self._inline is not None else "\033[2J\033[H"
        sys.stdout.write(clear + "\033[?25l" + ("\033[?2004h" if _paste_on else "") + self._mouse_seq())
        sys.stdout.flush()
        self._entered = True
        self._paste_window, self._paste_key_down = pasteboard.clipboard_paste_key_state()

    def leave(self) -> None:
        """退出 TUI：停 Live、关粘贴协议、清屏恢复。

        主屏模式退出时清屏（?2J?H）——本会话的绘制内容覆盖了 shell 提示符，
        清屏比留残屏干净；用户按回车即出新提示符。
        """
        if not self._entered:
            return
        log.info("离开 TUI 界面")
        self.file_scan.stop()
        try:
            if self._live is not None:
                self._live.stop()
                self._live = None
        except Exception:
            pass
        # inline 模式只擦掉动态区，scrollback 中的对话留在终端里
        clear = self._inline.close() if self._inline is not None else "\033[2J\033[H"
        sys.stdout.write(clear + "\033[?25h\033[0m\033[?2004l\033[?1000l\033[?1002l\033[?1006l")
        sys.stdout.flush()
        self._entered = False

    def _load_tree_archive_messages(self, session) -> None:
        directory = getattr(session, "sessions_dir", None)
        session_id = str(getattr(session, "session_id", "") or "")
        if directory is None or not session_id:
            self._tree_archive_cache_key = None
            self._tree_archive_signature = ()
            self._tree_archive_messages = []
            return
        directory = Path(directory)
        paths = sorted(directory.glob(f"{session_id}-precompact-*.json"))
        signature = []
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            signature.append((str(path), stat.st_mtime_ns, stat.st_size))
        cache_key = (str(directory), session_id, tuple(signature))
        if cache_key == self._tree_archive_cache_key:
            return
        archived = []
        for path, _, _ in signature:
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            for index, item in enumerate(data.get("messages") or []):
                if isinstance(item, dict) and item.get("type") != "summary":
                    archived.append((Path(path).stem, index, item))
        self._tree_archive_cache_key = cache_key
        self._tree_archive_signature = tuple(signature)
        self._tree_archive_messages = archived

    def refresh_from_session(self, session, task: Optional[str] = None, render: bool = True) -> None:
        self.messages = list(getattr(session, "messages", []) or [])
        self.plan = dict(getattr(session, "plan", {}) or {})
        self.steps = list(getattr(session, "steps", []) or [])
        self._tree_session = session
        # 仅当消息/计划/步骤内容确有变化才推进代数：状态行刷新不必重建整棵树
        session_id = str(getattr(session, "session_id", "") or "")
        content_total = 0
        for message in self.messages:
            content_total += len(memory_mod.content_text(message.get("content")))
        state = (
            session_id,
            len(self.messages),
            content_total,
            str(self.plan.get("status") or ""),
            str(self.plan.get("complexity") or ""),
            len(str(self.plan.get("title") or "")),
            len(str(self.plan.get("content") or "")),
            tuple(
                (str(s.get("id") or ""), str(s.get("status") or ""), len(str(s.get("title") or "")), len(str(s.get("detail") or "")))
                for s in self.steps
                if isinstance(s, dict)
            ),
        )
        if state != getattr(self, "_tree_last_state", None):
            self._tree_generation += 1
            self._tree_last_state = state
            self._tree_sig = None  # 内容确有变化才失效树缓存，状态行刷新复用上次结果
        # 归档只在首次 / 切换会话 / 消息数回落（压缩发生）时重扫，避免每次状态刷新都 glob+stat
        if (
            getattr(self, "_tree_archive_cache_key", None) is None
            or session_id != getattr(self, "_tree_archive_session_id", "")
            or len(self.messages) < self._tree_last_msg_n
        ):
            self._load_tree_archive_messages(session)
            self._tree_archive_session_id = session_id
        msg_n = len(self.messages)
        if msg_n > self._tree_last_msg_n and not self.confirm_mode and not self.busy:
            # 空闲时的新消息恢复贴底；回合中保留用户当前的滚动位置
            self._tree_follow_tail = True
        self._tree_last_msg_n = msg_n
        if task is not None:
            self.task = task
        elif self.plan.get("title"):
            self.task = self.plan.get("title")
        if render:
            # agent 线程传 render=False：渲染统一由主线程帧循环完成（线程安全）
            self.render()


    def cycle_mode(self) -> str:
        idx = policy.MODES.index(self.mode) if self.mode in policy.MODES else 0
        self.mode = policy.MODES[(idx + 1) % len(policy.MODES)]
        return self.mode


    # ----- 输入 / 补全 -----
    def _word_start(self) -> int:
        return self.buffer.word_start()

    def _buf_text(self) -> str:
        return self.buffer.to_text()

    def _buf_set(self, text: str, cursor: Optional[int] = None) -> None:
        self.buffer.set_text(text, cursor)

    def _buf_insert(self, s: str) -> None:
        self.buffer.insert(s)

    def _buf_backspace(self) -> None:
        self.buffer.backspace()

    def _buf_delete(self) -> None:
        self.buffer.delete()

    def _buf_clear(self) -> None:
        self.buffer.clear()
        self.cursor = 0

    def _buf_len(self) -> int:
        return self.buffer.length

    def _refresh_candidates(self, config=None) -> None:
        text = self._buf_text()
        # 输入循环每帧调用；缓冲与光标未变时跳过补全计算
        if text == self._cand_text and self.cursor == self._cand_cursor and config is self._cand_config:
            return
        self._cand_text = text
        self._cand_cursor = self.cursor
        self._cand_config = config
        # 传整段光标前文本：cmdsys.complete 依据空格区分命令名/参数补全，
        # 只传当前词会让 /model deep 之类的参数补全永远无法触发
        frag = text[: self.cursor]
        # @ 任意位置可触发：先查文件引用，/ 命令参数里的 @ 也走文件补全
        active = file_mod.active_reference(text, self.cursor)
        if active is not None:
            workspace = getattr(getattr(self, "config", None), "workspace", None)
            if workspace is None:
                session = memory_mod.get_session()
                workspace = getattr(session, "workspace", None) if session is not None else None
            # 分级扫描在后台按秒推进；结果由帧尾 _tick_file_candidates 取回
            self._file_query = active["query"]
            self.candidates = []
            self.file_scan.submit(active["query"], workspace)
        elif frag.startswith("/"):
            self._cancel_file_scan()
            self.candidates = cmdsys.complete(frag, config=config)
        else:
            self._cancel_file_scan()
        if self.candidate_index >= len(self.candidates):
            self.candidate_index = 0

    def _cancel_file_scan(self) -> None:
        """丢弃在途扫描与候选（离开 @ 引用或已提交时调用）"""
        self._file_query = None
        self._scan_items = None
        self.candidates = []
        self.file_scan.cancel()

    def _tick_file_candidates(self) -> None:
        """帧尾取回后台分级扫描结果；结果与当前 @ 查询不符时丢弃"""
        snap = self.file_scan.snapshot()
        if snap["items"] is self._scan_items:
            return
        self._scan_items = snap["items"]
        if self._file_query is None or snap["query"] != self._file_query:
            return
        active = file_mod.active_reference(self._buf_text(), self.cursor)
        if active is None:
            return
        self.candidates = [
            dict(item, _file_start=active["start"], _file_end=active["end"])
            for item in snap["items"]
        ]
        if self.candidate_index >= len(self.candidates):
            self.candidate_index = 0

    def _apply_completion(self) -> bool:
        if not self.candidates:
            return False
        name = self.candidates[self.candidate_index].get("name") or ""
        if not name:
            return False
        text = self._buf_text()
        is_file = bool(self.candidates[self.candidate_index].get("path"))
        if is_file:
            start = int(self.candidates[self.candidate_index].get("_file_start", self._word_start()))
            end = int(self.candidates[self.candidate_index].get("_file_end", self.cursor))
            new_text = text[:start] + name + text[end:]
            self._buf_set(new_text, start + len(name))
        else:
            start = 0 if name.startswith("/") else self._word_start()
            end = self.cursor
            while end < len(text) and not text[end].isspace():
                end += 1
            new_text = text[:start] + name + " " + text[end:]
            self._buf_set(new_text, start + len(name) + 1)
        self.candidates = []
        self.candidate_index = 0
        return True

    # ----- LLM 错误手动重试闸 -----

    def wait_llm_retry(self, error_text: str, cancelled) -> bool:
        """API 错误等待态（TurnIO 桥，agent 线程调用）：状态行显示错误与按键提示。
        返回 True=用户按 Ctrl+Y 重试；放弃方式=Esc 打断回合，或提交一条新对话
        消息（/ 命令与其他操作一律保留等待态）；llm.retry_wait_seconds 超时
        （0=无限等待）亦放弃。等待期间其余交互不受影响。"""
        gate = _LlmRetryGate(_oneline(str(error_text or ""), 200))
        self._llm_retry_gate = gate
        self.status = f"API 错误 · {gate.error} · Ctrl+Y 重试 / Esc 打断"
        timeout = 0.0
        cfg = getattr(self, "config", None)
        if cfg is not None:
            try:
                timeout = float((cfg.data or {}).get("llm", {}).get("retry_wait_seconds", 0) or 0)
            except (TypeError, ValueError):
                timeout = 0.0
        deadline = time.monotonic() + timeout if timeout > 0 else None
        try:
            while True:
                if gate.retry.wait(0.1):
                    return True
                if gate.give_up.is_set() or cancelled():
                    return False
                if deadline is not None and time.monotonic() >= deadline:
                    log.warn("LLM 重试等待超时（%.0fs），放弃", timeout)
                    return False
        finally:
            if self._llm_retry_gate is gate:
                self._llm_retry_gate = None

    def request_llm_retry(self) -> bool:
        """请求重试当前失败的 LLM 请求（插件接口同源）：仅错误等待态有效，返回是否触发"""
        gate = self._llm_retry_gate
        if gate is None:
            return False
        gate.retry.set()
        return True

    def _scroll_step(self, direction: str) -> int:
        """长按加速：v(t)=v0*(1+t^2)"""
        now = time.time()
        v0 = float(self.keys.get("scroll_v0") or 1.0)
        hold_ms = float(self.keys.get("scroll_hold_ms") or 150)
        max_step = int(self.keys.get("scroll_max_step") or 20)
        if direction != self._hold_dir or (now - self._hold_last) * 1000 > hold_ms * 1.6:
            self._hold_dir = direction
            self._hold_start = now
        t = max(0.0, now - self._hold_start)
        # 长按阈值后再加速
        if t * 1000 < hold_ms:
            step = 1
        else:
            step = int(round(v0 * (1.0 + t * t)))
        self._hold_last = now
        return max(1, min(max_step, step))

    def read_line(self, prompt: Optional[str] = None, config=None) -> str:
        """界面内输入框：Action 驱动主循环（Gap Buffer + Keymap O(1)）。"""
        self.settings_mode = False
        self.focus = "input"
        self._buf_clear()
        self.buffer = TextBuffer()
        self.cursor = 0
        self._cancel_file_scan()
        self.input_scroll = 0
        self._input_prompt = prompt or "> "
        self.render()
        frame_deadline = time.time()
        pending_events = getattr(self, "pending_key_events", [])
        self.pending_key_events = pending_events
        while True:
            self._poll_clipboard_paste()
            self._refresh_candidates(config=config)
            if not pending_events:
                pending_events.extend(_read_events(0.0))
            # 每帧分发本批全部事件：滚轮/按键高速到达（>20/秒）时若每帧只
            # 消费一个，积压线性增长，表现为滚动/删字明显滞后于手。
            while pending_events:
                key = pending_events.pop(0)
                kind, value = key
                if kind == "interrupt":
                    return "/exit"
                result = self._dispatch_key(kind, value, config)
                if result is not None:
                    return result

            # 帧尾：UI 请求桥 + 后台图片落盘结果 + 选区边缘自动滚动 + 无条件渲染 + 补足帧周期
            self._serve_ui_request()
            if _pump_dead():
                if self._dialog_active:
                    return ""
                raise KeyboardInterrupt("终端输入不可用")
            self._tick_paste_async()
            self._tick_file_candidates()
            self._tick_restore_input()
            self._selection_tick()
            if config is not None:
                try:
                    notices = plugins_mod.tick(config)
                    if notices:
                        self.status = notices[-1]
                except Exception as exc:  # 后台依赖安装收尾失败不应打断 TUI
                    log.debug("插件后台任务轮询失败: %r", exc)
            self.render()
            frame_deadline += self._frame_time
            sleep_left = frame_deadline - time.time()
            if sleep_left > 0:
                time.sleep(sleep_left)
            else:
                frame_deadline = time.time()

    def _ui_context(self) -> Context:
        if self.settings_mode:
            return Context.SETTINGS
        if self.focus == "tree":
            return Context.TREE
        return Context.INPUT

    # ----- 粘贴占位机制（判定/登记在 core/pasteboard.py，此处只做缓冲插入与状态行） -----

    def _handle_paste_text(self, text: str) -> None:
        """paste 事件载荷（终端字符流/括号粘贴）：按文本/路径规则登记后插入缓冲"""
        inserted = self.paste.accept_text(text)
        if inserted:
            self._buf_insert(inserted)

    def _poll_clipboard_paste(self) -> None:
        window, down = pasteboard.clipboard_paste_key_state()
        rising = down and not self._paste_key_down
        self._paste_key_down = down
        if not rising or not self._paste_window or window != self._paste_window:
            return
        if self._ui_context() != Context.INPUT or self.confirm_mode or self.ask_mode or self._dialog_active or self.sessions_mode:
            return
        data = pasteboard.read_clipboard()
        if data.get("kind") == "image":
            self._handle_clipboard_paste(data)

    def _handle_clipboard_paste(self, data=None) -> None:
        """应用侧读剪贴板（Ctrl+V 热键/输入框右键）：文件列表/文本同步插入；纯图片后台落盘
        （PowerShell 0.5~1s，不阻帧循环），完成结果经 _paste_async 单槽由帧尾取回；
        非视觉模型纯图片分支不落盘不插入（状态行提示）"""
        supports = bool(getattr(self.config, "supports_vision", True)) if self.config else True
        if self._paste_async_busy:
            self.status = "剪贴板图片正在处理…"
            return
        if data is None:
            data = pasteboard.read_clipboard()
        if (data or {}).get("kind") == "image" and supports:
            now = time.monotonic()
            if now - self._paste_image_time < 0.3:
                return
            self._paste_image_time = now
            self._paste_async_busy = True
            self.status = "正在读取剪贴板图片…"

            def _save_bg():
                # 单槽协议 (True, 路径|None)：成败都回填并复位 busy，防帧循环永久卡"正在处理"
                result = None
                try:
                    result = pasteboard.save_clipboard_image()
                except Exception as e:
                    log.warn("剪贴板图片落盘失败: %r", e)
                    result = None
                finally:
                    self._paste_async = (True, result)
                    self._paste_async_busy = False

            threading.Thread(target=_save_bg, daemon=True, name="bawcode-paste-img").start()
            self.render()
            return
        texts, status = self.paste.accept_clipboard(supports_vision=supports, data=data)
        for t in texts:
            if t:
                self._buf_insert(t)
        if status:
            self.status = status
        self.render()

    def _tick_paste_async(self) -> None:
        """帧尾检查后台图片落盘结果（单槽跨线程：后台线程单写、帧循环取回清空）"""
        if self._paste_async is None:
            return
        _, path = self._paste_async
        self._paste_async, self._paste_async_busy = None, False
        if path is not None:
            self._buf_insert(self.paste.accept_image(path))
            self.status = "剪贴板图片已插入（发送时随消息编码）"
        else:
            self.status = "剪贴板图片保存失败（详见日志）"
        self.render()

    def _paste_in_input_zone(self, y: int) -> bool:
        """鼠标右键粘贴：输入焦点下右键落在输入框行区间时走 Ctrl+V 同一条通路。

        行区间取每帧渲染快照（input_start 起 input_h 行）；确认/询问/对话框面板
        占用输入区时不触发，交回右键复制选区。返回是否已按粘贴处理。"""
        if self.focus != "input" or self.confirm_mode or self.ask_mode or self._dialog_active:
            return False
        meta = self._row_meta
        if "input_start" not in meta:
            return False
        top = int(meta["input_start"])
        if not top <= y < top + int(meta.get("input_h") or 0):
            return False
        self._handle_clipboard_paste()
        return True

    def _tick_restore_input(self) -> None:
        """帧尾取回 Esc 打断/失败回滚回填的单槽；输入框非空则不覆盖用户新输入"""
        text = self.restore_input
        if text is None:
            return
        self.restore_input = None
        if self._buf_text().strip():
            self.status = "已回滚到回合前（输入框已有内容，未回填原消息）"
            return
        self._buf_set(text, len(text))
        hint = " · Ctrl+Y 重发" if getattr(self, "last_failed_text", None) else ""
        self.status = f"已回滚到回合前，原消息已回到输入框{hint}"
        self.render()

    def take_injections(self) -> List[dict]:
        """取走并清空回合中插话队列（线程安全）：回合循环与主循环收尾共用"""
        with self.inject_lock:
            if not self.inject_queue:
                return []
            pending = list(self.inject_queue)
            self.inject_queue.clear()
            return pending

    def consume_queued_submit(self) -> bool:
        """取回并复位 Ctrl+Q 排队提交标记（主循环用）"""
        queued = self._submit_queued
        self._submit_queued = False
        return queued

    def consume_submit_images(self) -> bool:
        """取回并复位「本次提交含图片」标记（主循环用）：含图片的提交不插话，排队为新回合"""
        has = self._submit_has_images
        self._submit_has_images = False
        return has

    def take_submit_images(self) -> list:
        """取走本次输入框提交的附件。"""
        images = getattr(self, "submit_images", [])
        self.submit_images = []
        return images

    # ------------------------------------------------------------------
    # 协作模式（/bee）视图：接线 core/bee_view.py 的 BeeView

    def _bee_view_instance(self):
        """惰性创建 BeeView（依赖主题色板就绪）；会话级单例，跨回合保留页态"""
        if self.bee_view is None:
            from core.bee_view import BeeView

            self.bee_view = BeeView(self)
            # 面板切换是界面级跃迁：inline 模式必须整史重印才能冲掉旧面板残影。
            # 延迟查 _inline——渲染模式切换会重建 InlineRenderer，绑死旧实例会失效
            def _reprint_on_flip():
                inline = getattr(self, "_inline", None)
                if inline is not None:
                    inline.request_reprint()

            self.bee_view.on_page_flip = _reprint_on_flip
        return self.bee_view

    def _bee_active_session(self):
        """协作激活中的会话对象；未激活返回 None。
        TuiApp 不持 session 属性——refresh_from_session 时存于 _tree_session"""
        session = getattr(self, "_tree_session", None) or getattr(self, "session", None)
        if session is None:
            return None
        try:
            from core import bee as bee_mod

            return session if bee_mod.is_active(session) else None
        except Exception:
            return None

    def _bee_view_active(self) -> bool:
        """协作面板组激活：协作激活即显示（含会话树面板在内）。没有"退出视图"概念——
        退出协作模式只能在会话树面板输入 /bee 命令"""
        return self._bee_active_session() is not None

    def _bee_on_chat_page(self) -> bool:
        """当前面板是否为会话树面板"""
        if self.bee_view is None:
            return True
        from core.bee_view import PAGE_CHAT

        return self.bee_view.page == PAGE_CHAT

    def _bee_dispatch_key(self, kind: str, value: Any) -> Optional[str]:
        session = self._bee_active_session()
        if session is None:
            return None
        try:
            from core import bee as bee_mod

            snapshot = bee_mod.snapshot_for_ui(session) or {}
        except Exception:
            snapshot = {}
        return self._bee_view_instance().handle_key(kind, value, snapshot)

    def bee_reset_view(self) -> None:
        """协作激活/恢复时复位到会话树面板（用户主界面），并确保实例存在"""
        view = self._bee_view_instance()
        from core.bee_view import PAGE_CHAT

        view.page = PAGE_CHAT

    def _bee_toggle_pause(self) -> None:
        session = self._bee_active_session()
        if session is None:
            return
        try:
            from core import bee as bee_mod

            paused = not bool((bee_mod.snapshot_for_ui(session) or {}).get("paused"))
            bee_mod.set_paused(getattr(self, "config", None), session, paused)
            self.status = "协作已暂停" if paused else "协作已恢复"
        except Exception as e:
            log.warn("协作暂停切换失败: %s", e)

    def _submit_line(self) -> str:
        """提交输入框内容：展开粘贴占位、记录历史、清空缓冲，返回提交行"""
        line = self._buf_text()
        images = None
        if line.startswith("/"):
            # 命令行不展开粘贴占位（占位机制只服务对话消息）
            self.paste.reset()
        else:
            line, images = self.paste.expand(line)
        self.submit_images = list(images or [])
        self._submit_has_images = bool(images)
        if line.strip():
            self.input_history.append(line)
            # 等待重试时提交新对话消息自动放弃当前错误；/ 命令只是操作，不破坏等待态
            if self._llm_retry_gate is not None and not line.lstrip().startswith("/"):
                self._llm_retry_gate.give_up.set()
        self.hist_index = len(self.input_history)
        self._buf_clear()
        self._cancel_file_scan()
        return line

    def _dispatch_key(self, kind: str, value: Any, config=None) -> Optional[str]:
        """返回 None 表示继续循环；返回 str 为提交行。"""
        # 鼠标事件不走键表（也不必重编译键位表：拖拽中 move 事件高频）
        if kind in ("mouse_down", "mouse_move", "mouse_up"):
            self._on_mouse(kind, value)
            return None
        self._sync_keymap()
        ctx = self._ui_context()
        # 协作视图激活期间：先把浏览类按键交给 BeeView 解释（PgUp/Down 翻页、
        # F8 退出、F9 暂停、方向键移动光标等）；返回 None 表示视图不消费，继续常规分发。
        # 输入类按键（char/paste/submit 文本提交）不走视图：输入语义不变，仍是与 A 对话；
        # 弹窗/确认面板期间同样不拦截（输入焦点在弹窗上）。
        if (
            self._bee_view_active()
            and not self._dialog_active
            and not (self.confirm_mode or self.ask_mode)
            and kind not in ("char", "paste", "newline")
            and not (kind == "submit" and self.focus == "input")
        ):
            action = self._bee_dispatch_key(kind, value)
            if action is not None:
                if action == "toggle_pause":
                    self._bee_toggle_pause()
                self.render()
                return None
        # 模式切换始终优先
        if kind == "mode_switch" or self._is_mode_switch(kind, value):
            mode = self.cycle_mode()
            # 单一事实源同步：策略（config.mode，读 data.ui.mode）与持久化值跟随
            # UI 显示——否则页脚显示完全访问而策略仍按旧模式弹确认、重启后丢失
            config = getattr(self, "config", None)
            if config is not None:
                try:
                    config.mode = mode
                    config.save()
                except Exception as e:
                    log.warn("模式切换写配置失败: %s", e)
            self.status = f"{policy.MODE_LABELS.get(mode, mode)}"
            self.render()
            return None

        # Ctrl+V 热键（终端透传场景）：应用侧读剪贴板（文本/文件列表/纯图片）
        if kind == "hotkey" and str(value) == "ctrl+v" and self.focus == "input":
            self._handle_clipboard_paste()
            return None

        # Ctrl+Q：排队提交（当前回合结束后作为新回合发送）；空闲时等同普通提交
        # 弹窗（含嵌套 line 输入）期间不拦截，避免污染主循环的排队标记
        if kind == "hotkey" and str(value) == "ctrl+q" and self.focus == "input" and not self._dialog_active:
            if self._buf_text().strip():
                self._submit_queued = True
                return self._submit_line()
            return None

        # Alt+E/T/O：inline 模式分组展开/收起折叠节点（历史需重印，故由渲染器整体重画）
        _expand_keys = {
            "alt+e": ("toggle_expand_all", "已展开全部折叠节点（Alt+E 收起）"),
            "alt+t": ("toggle_expand_thinking", "已展开全部思维链（Alt+T 收起）"),
            "alt+o": ("toggle_expand_tools", "已展开全部工具调用（Alt+O 收起）"),
        }
        _expand_key = _expand_keys.get(str(value).lower()) if kind == "hotkey" else None
        if (
            _expand_key is not None
            and self._inline is not None
            and not self._dialog_active
            and not (self.settings_mode or self.sessions_mode)
        ):
            method, open_msg = _expand_key
            expanded = getattr(self._inline, method)()
            self.status = open_msg if expanded else "已恢复默认折叠"
            self.render()
            return None

        # Esc：活动回合打断并保留其已记录上下文（LLM 重试等待态同样打断——
        # 等待桥经 cancelled() 走打断收尾而非挂起）；挂起失败回合收束保留；
        # 没有回合时保持输入框清空语义。
        # 弹窗（含嵌套 line 输入）期间 _dialog_active 为真，Esc 语义交给弹窗自身。
        if kind == "escape" and not self._dialog_active:
            handler = self.interrupt_turn_handler
            if callable(handler) and handler():
                self.status = "正在打断回合…"
                self.render()
                return None

        # LLM 错误重试闸激活时：Ctrl+Y 放行重试；其余按键照常分发。
        # 放弃只发生在提交新对话消息（_submit_line），命令/按键操作均不破坏等待态。
        gate = self._llm_retry_gate
        if gate is not None and kind == "hotkey" and str(value) == "ctrl+y":
            gate.retry.set()
            return None

        # 空闲态 Ctrl+Y：重发上一条失败回合的用户消息（失败回合已整体回滚出上下文）
        if (
            kind == "hotkey"
            and str(value) == "ctrl+y"
            and not self.busy
            and not self._dialog_active
            and not (self.confirm_mode or self.ask_mode or self.sessions_mode)
            and self._ui_context() == Context.INPUT
        ):
            failed = str(getattr(self, "last_failed_text", "") or "")
            if failed:
                if self._buf_text().strip():
                    self.status = "输入框有未发送内容，未覆盖；发送或清空后可再按 Ctrl+Y"
                    self.render()
                    return None
                self.last_failed_text = None
                self._buf_set(failed, len(failed))
                return self._submit_line()

        act = self.keymap.resolve(ctx, kind, value)
        # 未绑定 hotkey 先发给插件（ui_hotkey 事件）：任一非 None 返回视为已消费；
        # 仅输入上下文分发，避免在树/设置/弹窗内抢占宿主语义
        if (
            act == Action.IGNORE
            and kind == "hotkey"
            and self.focus == "input"
            and not self._dialog_active
            and not (self.confirm_mode or self.ask_mode or self.sessions_mode)
        ):
            consumed = hooks_mod.collect_hook("ui_hotkey", {
                "key": str(value or "").lower(),
                "kind": kind,
                "value": value,
            })
            if any(x is not None for x in consumed):
                return None
        # 未绑定的 Alt+字母按普通字符输入：沿用旧版忽略 Alt 前缀的输入手感
        if act == Action.IGNORE and kind == "hotkey" and self.focus == "input":
            from core import keyinput as keyinput_mod

            ch = keyinput_mod.alt_char(kind, value)
            if ch:
                self._buf_insert(ch)
                return None
        # Tab：输入框 complete 优先，再 focus；树上 focus
        if kind == "tab" or act in (Action.COMPLETE, Action.FOCUS_NEXT):
            if self.candidates and (kind == "tab" or act == Action.COMPLETE):
                self._apply_completion()
                self.render()
                return None
            if ctx == Context.TREE or act == Action.FOCUS_NEXT or kind == "tab":
                self._toggle_focus()
                self.render()
                return None

        if act in (Action.NEWLINE,):
            if self.focus == "input":
                self._buf_insert("\n")
            return None

        if act in (Action.SUBMIT, Action.SEND):
            if act == Action.SUBMIT and self.focus == "tree":
                self.toggle_fold(self.tree_cursor)
                self.render()
                return None
            # SEND 在树上也提交
            return self._submit_line()

        if act == Action.INSERT:
            s = value if isinstance(value, str) else ""
            if s and all(ord(ch) >= 32 for ch in s):
                if self.focus == "input":
                    self._buf_insert(s)
                elif s == " ":
                    self.toggle_fold(self.tree_cursor)
                    self.render()
            return None

        if act == Action.BACKSPACE:
            if self.focus == "input":
                self._buf_backspace()
            return None

        if act == Action.DELETE:
            if self.focus == "input":
                self._buf_delete()
            return None

        if act == Action.CLEAR:
            self._buf_clear()
            self.paste.reset()
            self.render()
            return None

        if act == Action.ESCAPE:
            if self.candidates:
                self._cancel_file_scan()
                self.render()
            else:
                self._buf_clear()
                self.paste.reset()
            return None

        if act == Action.PASTE:
            if self.focus == "input" and value:
                self._handle_paste_text(str(value))
            return None

        if act == Action.EXPAND:
            self._tree_expand()
            self.render()
            return None
        if act == Action.COLLAPSE:
            self._tree_collapse_or_toggle()
            self.render()
            return None
        if act == Action.ROLLBACK:
            self._tree_rollback()
            self.render()
            return None

        if act == Action.CARET_UP:
            self._on_up()
            return None
        if act == Action.CARET_DOWN:
            self._on_down()
            return None
        if act == Action.CARET_LEFT:
            if self.focus == "input":
                self.cursor = max(0, self.cursor - 1)
            return None
        if act == Action.CARET_RIGHT:
            if self.focus == "input":
                self.cursor = min(self._buf_len(), self.cursor + 1)
            return None
        if act == Action.CARET_HOME:
            if self.focus == "input":
                self.buffer.move_home()
            return None
        if act == Action.CARET_END:
            if self.focus == "input":
                self.buffer.move_end()
            return None

        if act == Action.SCROLL_UP:
            self._scroll_tree_by(-self._scroll_delta(kind, value))
            return None
        if act == Action.SCROLL_DOWN:
            self._scroll_tree_by(self._scroll_delta(kind, value))
            return None

        # 方向键在树/历史的语义（keymap 已给 CARET_*，按焦点细分）
        dirn = _key_direction(kind, value)
        if dirn == "up":
            self._on_up()
        elif dirn == "down":
            self._on_down()
        return None

    def _scroll_delta(self, kind: str, value: Any) -> int:
        """鼠标滚轮固定 3 行；键盘滚动沿用长按加速。"""
        tok = keymap_mod.event_token(kind, value)
        if kind == "mouse_wheel" or tok in ("wheel_up", "wheel_down"):
            return 3
        direction = "pu" if tok == "pageup" else "pd"
        return self._scroll_step(direction)

    def _set_scroll(self, new_scroll: int) -> None:
        """设置会话区滚动并同步树光标进视口（滚轮/翻页/拖拽共用）。

        到底自动恢复贴底跟随；行数与视口取 _row_meta 快照（无则回退树行缓存）。
        不在此处渲染：read_line 帧尾统一渲染。"""
        meta = self._row_meta
        tree_h = int(meta.get("tree_h") or 4)
        total = int(meta.get("scroll_total") or 0)
        if total <= 0:
            total = len(self._tree_rows_cache or [])
        max_scroll = max(0, total - tree_h)
        self.scroll = max(0, min(int(new_scroll), max_scroll))
        self._tree_follow_tail = self.scroll >= max_scroll
        # 滚动后把光标同步回可见节点区间（行→节点换算，防止节点号被当行号错位）
        if self._node_spans and tree_h > 0:
            first_node = self._node_at_row(self.scroll)
            last_node = self._node_at_row(self.scroll + tree_h - 1)
            if self.tree_cursor < first_node:
                self.tree_cursor = first_node
            elif self.tree_cursor > last_node:
                self.tree_cursor = last_node

    def _scroll_tree_by(self, delta: int) -> None:
        """按步长调整会话区显示范围（滚轮/翻页/长按加速）。"""
        self._set_scroll(self.scroll + delta)

    def _on_mouse(self, kind: str, value: Any) -> None:
        """鼠标交互：滚动条拖拽/翻页 + 会话区自绘选区（左键拖拽选、右键复制）。

        坐标为控制台 0-based 单元格，几何换算基于 _row_meta 每帧快照；
        mouse_down 的 value 自 keyinput 起携带按键前缀（"left:x,y"/"right:x,y"）。
        右键在输入框行区间内且输入焦点时为粘贴（同 Ctrl+V），其余位置为复制选区。
        选区锚定文档行（_tree_rows 缓存行号），滚动时选区随内容移动；
        内容变化（签名改变）后选区自动失效。"""
        meta = self._row_meta
        text = str(value or "")
        btn, coord = "", text
        if kind == "mouse_down" and ":" in text:
            btn, coord = text.split(":", 1)
        ctrl = False
        if btn.startswith("ctrl+"):
            ctrl = True
            btn = btn[len("ctrl+"):]
        try:
            x_s, y_s = coord.split(",", 1)
            x, y = int(x_s), int(y_s) + _MOUSE_Y_OFFSET
        except (ValueError, IndexError):
            return
        if self.settings_mode or self.sessions_mode or self._inline is not None:
            return
        tree_h = int(meta.get("tree_h") or 4)
        body_top = int(meta.get("body_top") or 1)
        scrollbar_on = bool(meta.get("scrollbar_on"))
        scrollbar_x = int(meta.get("scrollbar_x") or -1)
        if kind == "mouse_down":
            if btn == "right":
                if not self._paste_in_input_zone(y):
                    self._copy_selection()
                return
            if scrollbar_on and x == scrollbar_x:
                y_rel = y - body_top
                if not (0 <= y_rel < tree_h):
                    return
                thumb_top = int(meta.get("thumb_top") or 0)
                thumb_h = int(meta.get("thumb_h") or 1)
                if thumb_top <= y_rel < thumb_top + thumb_h:
                    self._scroll_drag_grab = y_rel - thumb_top
                elif y_rel < thumb_top:
                    self._set_scroll(self.scroll - tree_h)  # 轨道上段：上翻页
                else:
                    self._set_scroll(self.scroll + tree_h)  # 轨道下段：下翻页
                return
            # Ctrl+左键：命中 markdown 链接则打开（不进入选区）；未命中回落普通单击行为
            if ctrl and btn == "left":
                y_rel = y - body_top
                if 0 <= y_rel < tree_h:
                    total = len(self._tree_rows_cache or [])
                    row = max(0, min(self.scroll + y_rel, max(0, total - 1)))
                    if self._open_link_at(row, x):
                        return
            # 会话区左键按下：开启/重开选区（文档坐标锚定）
            y_rel = y - body_top
            if not (0 <= y_rel < tree_h):
                return
            total = len(self._tree_rows_cache or [])
            row = max(0, min(self.scroll + y_rel, max(0, total - 1)))
            self._sel_anchor = (row, max(0, x))
            self._sel_focus = (row, max(0, x))
            self._sel_dragging = True
            self._sel_edge = 0
            self._sel_sig = self._tree_signature()
        elif kind == "mouse_move":
            if self._scroll_drag_grab is not None:
                thumb_h = int(meta.get("thumb_h") or 1)
                total = int(meta.get("scroll_total") or 0)
                if total <= 0:
                    return
                y_rel = y - body_top
                usable = max(1, tree_h - thumb_h)
                new_thumb = max(0, min(y_rel - self._scroll_drag_grab, usable))
                self._set_scroll(round(new_thumb * max(1, total - tree_h) / usable))
            elif self._sel_dragging and self._sel_anchor is not None:
                y_rel = y - body_top
                last = max(0, len(self._tree_rows_cache or []) - 1)
                # 越界方向：上缘（表头行以上，鼠标出不了窗口故最深 -1）/
                # 下缘（提示·输入区视作"向下继续选"）；滚动交给帧循环 tick
                if y_rel < 0:
                    self._sel_edge = -1
                    row = self.scroll
                elif y_rel >= tree_h:
                    self._sel_edge = 1
                    row = min(self.scroll + tree_h - 1, last)
                else:
                    self._sel_edge = 0
                    row = max(0, min(self.scroll + y_rel, last))
                self._sel_focus = (row, max(0, x))
        elif kind == "mouse_up":
            if self._sel_dragging:
                # 原地单击（未拖出）：清除选区
                if self._sel_focus == self._sel_anchor:
                    self._sel_anchor = None
                    self._sel_focus = None
                self._sel_dragging = False
            self._sel_edge = 0
            self._scroll_drag_grab = None

    def _open_link_at(self, row: int, x: int) -> bool:
        """Ctrl+单击命中 markdown 链接则打开（命中区随树行重建刷新）；成功返回 True"""
        for a, b, url in self._frame_links.get(row) or []:
            if a <= x < b and open_link(url):
                self.status = f"已打开: {url[:80]}"
                return True
        return False

    # ----- 自绘选区 -----


    def _toggle_focus(self) -> None:
        # inline 下历史已进 scrollback 只读，不提供树焦点
        if self._inline is not None:
            self.focus = "input"
            return
        if self.focus == "input":
            self.focus = "tree"
            flat = self._flatten_tree()
            # 光标落最后一个节点；scroll 交给帧循环 clamp（贴底后尾节点必然可见）
            self.tree_cursor = max(0, len(flat) - 1)
            self._tree_follow_tail = True
        else:
            self.focus = "input"

    def _tree_expand(self) -> None:
        """树焦点下展开↔收起双向切换（裸 Enter/l/→ 同义）；输入焦点为右移光标"""
        if self.focus == "tree" and self._flat_nodes and self.tree_cursor < len(self._flat_nodes):
            self.toggle_fold(self.tree_cursor)
        elif self.focus == "input":
            self.cursor = min(self._buf_len(), self.cursor + 1)

    def _tree_collapse_or_toggle(self) -> None:
        if self.focus == "tree" and self._flat_nodes and self.tree_cursor < len(self._flat_nodes):
            self.toggle_fold(self.tree_cursor)
        elif self.focus == "input":
            self.cursor = max(0, self.cursor - 1)

    def _tree_rollback(self) -> None:
        """树焦点 Ctrl+Z：回退到选中消息节点（节点保留为其后最后一条消息，其后移除）；
        再按一次取消（恢复被移除的尾段）。工具调用块原子处理（assistant(tool_calls)+
        连续 tool 结果不拆分）。被移除回合存在文件快照时经确认框决定是否联动回滚文件
        （快照按回合起始消息序号定位，md5 门禁照旧保护事后修改）"""
        if self.focus != "tree":
            return
        if getattr(self, "busy", False):
            self.status = "回合进行中，无法回退"
            self.render()
            return
        session = memory_mod.get_session()
        if session is None or not session.messages:
            self.status = "无会话内容"
            self.render()
            return

        # 防漂移：app.messages 是副本，可能落后 session.messages——先刷新并按节点 id 重钉光标
        pinned_id = None
        if self._flat_nodes and self.tree_cursor < len(self._flat_nodes):
            pinned_id = self._flat_nodes[self.tree_cursor][0].id
        self.refresh_from_session(session, render=False)
        flat = self._flatten_tree()
        if pinned_id is not None:
            for i, entry in enumerate(flat):
                if entry[0].id == pinned_id:
                    self.tree_cursor = i
                    break
        if not flat:
            return
        self.tree_cursor = max(0, min(self.tree_cursor, len(flat) - 1))
        node = flat[self.tree_cursor][0]

        # 再按 Ctrl+Z = 取消回退：仅当截断后无新消息（末条是我们的回退标记）
        stash = self._conv_stash
        if stash is not None:
            note = session.messages[-1] if session.messages else None
            valid = (
                stash.get("session_id") == session.session_id
                and note is not None
                and note.get("_rollback_note")
                and len(session.messages) - 1 == stash.get("cut")
            )
            if valid:
                session.messages.pop()
                session.messages.extend(stash["messages"])
                self._conv_stash = None
                self.refresh_from_session(session)
                self._tree_follow_tail = True
                self.status = "已取消回退"
                self.render()
                return
            self._conv_stash = None  # 失效（已有新消息/切换会话），静默丢弃

        # 当前上下文消息保留真实序号；归档历史节点只读，不作为回退锚点。
        if node.id.startswith("msg:") or node.id.startswith("call:"):
            try:
                idx = int(node.id.split(":")[1])
            except (IndexError, ValueError):
                self.status = "节点锚点解析失败"
                self.render()
                return
        else:
            self.status = "该节点不支持作为回退锚点（请选中消息节点）"
            self.render()
            return
        if idx >= len(session.messages):
            self.status = "锚点已失效（会话已变化），请重新选择"
            self.render()
            return
        _start, end = memory_mod.conv_block_bounds(session.messages, idx)
        cut = end + 1
        if cut >= len(session.messages):
            self.status = "该节点后无内容可回退"
            self.render()
            return

        # 文件快照联动：被移除回合存在快照时询问（无快照直接回退，不弹框）。
        # 打标消息按 turn_id 精确锚定（压缩原位替换后位置序号漂移，阈值匹配会误伤
        # 不相关回合）；全部被移除消息都无打标的纯旧会话才回落 msg_index 阈值匹配：
        # 混合态下宁缺毋滥——还原错文件比漏还原危害大
        removed_msgs = session.messages[cut:]
        affected: List[dict] = []
        try:
            stamped_ids = {
                str(m.get("turn_id")) for m in removed_msgs if m.get("turn_id")
            }
            if stamped_ids:
                affected = snapshot_mod.turns_from_ids(
                    session.config, session.project_id, session.session_id, stamped_ids
                )
            else:
                affected = snapshot_mod.turns_from_msg_index(
                    session.config, session.project_id, session.session_id, cut - 1
                )
        except Exception as exc:
            log.warn("快照联动查询失败: %r", exc)
        link_files = False
        if affected:
            choice = str(
                self.choose(
                    [("both", "对话+文件"), ("conv", "仅对话"), ("cancel", "取消")],
                    prompt=(
                        f"回退将移除其后 {len(session.messages) - cut} 条消息"
                        f"（{len(affected)} 个回合有文件改动）· 是否同时回滚文件？"
                    ),
                )
                or ""
            ).lower()
            if choice == "cancel":
                self.status = "已取消"
                self.render()
                return
            link_files = choice == "both"

        removed = session.messages[cut:]
        del session.messages[cut:]
        file_summary = ""
        if link_files and affected:
            restored_n = deleted_n = skipped_n = 0
            for turn in affected:  # seq 降序：后产生的先还原
                res = snapshot_mod.restore_turn(
                    session.config, session.project_id, session.session_id, turn["seq"]
                )
                if res:
                    restored_n += len(res["restored"])
                    deleted_n += len(res["deleted"])
                    skipped_n += len(res["skipped"])
            toolstore_mod.ledger_reset()  # 磁盘已变，强制模型重新 read
            file_summary = f" · 文件还原{restored_n} 删除{deleted_n} 跳过{skipped_n}"
        session.add_message(
            "system",
            f"[已回退到选中节点：移除其后 {len(removed)} 条消息{file_summary}；再按 Ctrl+Z 可取消（仅恢复对话）]",
            type="help",
            _rollback_note=True,
        )
        self._conv_stash = {"cut": cut, "messages": removed, "session_id": session.session_id}
        self.refresh_from_session(session)
        self._tree_follow_tail = True
        self.status = f"已回退（移除 {len(removed)} 条 · 再按 Ctrl+Z 取消）"
        self.render()

    def _on_up(self) -> None:
        if self.candidates:
            self.candidate_index = max(0, self.candidate_index - 1)
            self.render()
        elif self.focus == "tree":
            step = self._scroll_step("up")
            flat = self._flatten_tree()
            # 光标按节点移动；scroll 的可见性修正统一由帧循环 _clamp_tree_scroll 完成
            self.tree_cursor = max(0, min(len(flat) - 1, self.tree_cursor - step))
            self._tree_follow_tail = False
            self.render()
        elif self.focus == "input" and "\n" in self._buf_text():
            # 多行输入：↑ 在逻辑行间移动光标；已在首行则回落历史切换
            if not self.buffer.move_up():
                self._history_up()
            self.render()
        elif self.input_history:
            self._history_up()
            self.render()

    def _on_down(self) -> None:
        if self.candidates:
            self.candidate_index = min(len(self.candidates) - 1, self.candidate_index + 1)
            self.render()
        elif self.focus == "tree":
            step = self._scroll_step("down")
            flat = self._flatten_tree()
            last = max(0, len(flat) - 1)
            self.tree_cursor = min(last, self.tree_cursor + step)
            self._tree_follow_tail = self.tree_cursor >= last
            self.render()
        elif self.focus == "input" and "\n" in self._buf_text():
            # 多行输入：↓ 在逻辑行间移动光标；已在末行则回落历史切换
            if not self.buffer.move_down():
                self._history_down()
            self.render()
        else:
            self._history_down()
            self.render()

    def _history_up(self) -> None:
        """input 焦点、单行或已到首行顶时：↑ 上翻历史；首次进入浏览态暂存草稿"""
        if not self.input_history:
            return
        # 进入历史浏览前暂存当前草稿，便于 ↓ 回到底部时还原（而非清空）
        if not (0 <= self.hist_index < len(self.input_history)):
            self._hist_draft = self._buf_text()
        self.hist_index = max(0, self.hist_index - 1)
        self._buf_set(self.input_history[self.hist_index], len(self.input_history[self.hist_index]))

    def _history_down(self) -> None:
        """input 焦点、单行或已到末行底时：↓ 下翻历史；到底还原进入浏览前的草稿"""
        if not (0 <= self.hist_index < len(self.input_history)):
            return  # 未在浏览历史（正在编辑草稿）：↓ 不清空当前输入
        self.hist_index += 1
        if self.hist_index < len(self.input_history):
            line = self.input_history[self.hist_index]
            self._buf_set(line, len(line))
        else:
            self._buf_set(getattr(self, "_hist_draft", ""), len(getattr(self, "_hist_draft", "")))

    # ----- UI 请求桥：agent 线程经此把交互弹窗移交主线程执行 -----

    def request_ui(self, kind: str, payload: dict) -> dict:
        """agent 线程发起交互请求（confirm/choose/line）；结果经 wait_ui 取回。

        ui_request 变换链：插件/外部接口可代答——非 None 返回视为立即应答
        （wait_ui 直通返回，终端面板不再弹出）；全 None 走原终端面板路径。"""
        hooked = hooks_mod.call_hook("ui_request", {"kind": kind, **(payload or {})}, default=None)
        if hooked is not None:
            req = {
                "kind": kind,
                "payload": payload or {},
                "result": hooked,
                "event": threading.Event(),
                "served": True,  # 已由扩展点应答，_serve_ui_request 跳过
            }
            req["event"].set()
            self._ui_req = req
            return req
        req = {
            "kind": kind,
            "payload": payload or {},
            "result": None,
            "event": threading.Event(),
            "served": False,
        }
        self._ui_req = req
        return req

    def wait_ui(self, req: dict, cancelled=None, poll: float = 0.05):
        """agent 线程等待主线程完成交互；cancelled() 为真时回填取消哨兵"""
        while not req["event"].wait(poll):
            if cancelled is not None and cancelled():
                req["result"] = CANCEL_RESULT
                req["event"].set()
        return req["result"]

    def _serve_ui_request(self) -> None:
        """主线程（read_line 帧循环）执行待处理的交互请求；同刻最多一个"""
        req = self._ui_req
        if req is None or req.get("served"):
            return
        req["served"] = True
        # 弹窗（含其内部嵌套渲染）期间抑制树底阶段提示
        self._dialog_active = True
        try:
            kind = req["kind"]
            payload = req["payload"] or {}
            if kind == "confirm":
                result = self.show_confirm_form(
                    str(payload.get("name") or ""), payload.get("arguments") or {},
                    str(payload.get("description") or ""),
                )
            elif kind == "ask":
                result = self.show_ask_form(payload or {})
            elif kind == "choose":
                result = self.choose(
                    list(payload.get("options") or []), str(payload.get("prompt") or "")
                )
            elif kind == "line":
                result = self.read_line(payload.get("prompt"), config=payload.get("config"))
            else:
                result = None
        except Exception as exc:
            log.error("UI 请求执行失败: %r", exc)
            result = CANCEL_RESULT
        finally:
            self._dialog_active = False
        req["result"] = result
        req["event"].set()


    def show_ask_form(self, payload: dict) -> dict:
        """询问用户面板（阻塞）：↑↓/数字选择 · Enter 确认 · 末项直输 · Esc 跳过。

        payload: {"question": str, "options": [{"title", "description"}], "timeout": 秒，0=禁用}
        返回 {"status": "answer"|"declined"|"timeout"|"cancelled", "answer"/"index"/"timeout"}。
        自动超时经键盘轮询 tick 检查 deadline，超时返回 timeout 让 agent 循环继续。
        输入态键位对齐主输入栈：Enter 提交、newline 事件（Ctrl+Enter/Ctrl+J）换行；
        选项无内容可答时空选项直达输入态。"""
        question = str((payload or {}).get("question") or "")
        raw_opts = payload.get("options") or []
        options = [
            {"title": str(o.get("title") or ""), "description": str(o.get("description") or "")}
            for o in raw_opts
            if isinstance(o, dict) and str(o.get("title") or "").strip()
        ]
        try:
            timeout = max(0, int(payload.get("timeout") or 0))
        except (TypeError, ValueError):
            timeout = 0
        self.ask_mode = True
        self.ask_spec = {"question": question, "options": options}
        self.ask_index = 0
        self.ask_input_mode = not options  # 空选项无可选内容：直达自由输入态
        self.ask_multiline = bool((payload or {}).get("multiline"))
        self._ask_buf = TextBuffer()
        self.ask_deadline = (time.monotonic() + timeout) if timeout > 0 else None
        self._ask_last_sec = -1
        try:
            try:
                _flush_input()
            except Exception:
                pass
            self.render()
            while True:
                ev = _read_key()
                kind, value = ev if ev is not None else ("tick", "")
                if kind == "tick":
                    # 倒计时：整秒变化才重渲染；到点自动跳过
                    if self.ask_deadline is not None:
                        now = time.monotonic()
                        if now >= self.ask_deadline:
                            return {"status": "timeout", "timeout": timeout}
                        sec = int(self.ask_deadline - now)
                        if sec != self._ask_last_sec:
                            self._ask_last_sec = sec
                            self.render()
                    elif _pump_dead():
                        # 无期限 ask 遇泵崩溃：无键可达，按取消收场防永久卡死
                        return {"status": "cancelled"}
                    continue
                if kind in ("mode_switch",):
                    continue
                if self.ask_input_mode:
                    # 自由输入态（键位对齐主输入栈：Enter 提交、Ctrl+Enter 换行）
                    if kind == "interrupt":
                        return {"status": "cancelled"}
                    if kind == "escape":
                        # 返回选项时保留已输入文本（防误触丢失）；无可选项即跳过本次询问
                        if options:
                            self.ask_input_mode = False
                            self.render()
                            continue
                        return {"status": "declined"}
                    if kind == "submit":
                        return {"status": "answer", "answer": self._ask_buf.to_text().strip()}
                    if kind == "newline":
                        # newline 事件（Ctrl+Enter/Ctrl+J/Alt+Enter）：多行换行；单行无换行可表达，与 Enter 同义
                        if self.ask_multiline:
                            self._ask_buf.insert("\n")
                            self.render()
                            continue
                        return {"status": "answer", "answer": self._ask_buf.to_text().strip()}
                    if kind == "char":
                        if isinstance(value, str) and value and all(ord(c) >= 32 for c in value):
                            self._ask_buf.insert(value)
                            self.render()
                        continue
                    if kind == "backspace":
                        self._ask_buf.backspace()
                        self.render()
                        continue
                    if kind == "paste":
                        if self.ask_multiline:
                            self._ask_buf.insert(str(value))  # 多行模式保留换行
                        else:
                            flat = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                            self._ask_buf.insert(flat)
                        self.render()
                        continue
                    continue
                # 选项模式
                n = len(options) + 1  # 末项=自由输入
                if kind == "interrupt":
                    return {"status": "cancelled"}
                if kind in ("escape",):
                    return {"status": "declined"}
                if kind == "up" or (kind == "hotkey" and str(value).endswith("up")):
                    self.ask_index = (self.ask_index - 1) % n
                    self.render()
                    continue
                if kind == "down" or (kind == "hotkey" and str(value).endswith("down")):
                    self.ask_index = (self.ask_index + 1) % n
                    self.render()
                    continue
                if kind == "mouse_wheel":
                    self._scroll_tree_by(3 if value == "down" else -3)
                    self.render()
                    continue
                if kind == "pageup" or (kind == "hotkey" and str(value) == "pageup"):
                    self._scroll_tree_by(-self._row_meta.get("tree_h", 10))
                    self.render()
                    continue
                if kind == "pagedown" or (kind == "hotkey" and str(value) == "pagedown"):
                    self._scroll_tree_by(self._row_meta.get("tree_h", 10))
                    self.render()
                    continue
                if kind == "submit":
                    if self.ask_index < len(options):
                        return {
                            "status": "answer",
                            "index": self.ask_index,
                            "answer": options[self.ask_index]["title"],
                        }
                    self.ask_input_mode = True  # 缓冲不清空：Esc 退回再进来的文本还在
                    self.render()
                    continue
                if kind == "char" and str(value).isdigit():
                    idx = int(value) - 1
                    if 0 <= idx < len(options):
                        return {"status": "answer", "index": idx, "answer": options[idx]["title"]}
                    if idx == len(options):
                        self.ask_index = len(options)
                        self.ask_input_mode = True
                        self.render()
                    continue
                # 焦点在末项"其他"时键入字符直达输入态（数字保留给快选）；输入即带着该字符
                if kind == "char" and self.ask_index == len(options):
                    if isinstance(value, str) and value and all(ord(c) >= 32 for c in value):
                        self.ask_input_mode = True
                        self._ask_buf.insert(value)
                        self.render()
                    continue
        finally:
            self.ask_mode = False
            self.ask_input_mode = False
            self.ask_deadline = None
            self.render()

    def show_confirm_form(self, tool_name: str, tool_args: Optional[dict] = None,
                          tool_description: str = "") -> dict:
        """工具确认面板（阻塞）：↑↓ 选择 · Enter 确认 · Esc 拒绝。

        选中「拒绝并输入原因」回车后进入行内输入状态，Enter 提交（空=默认理由）。
        返回 {"action": "allow_once"|"allow_always"|"reject", "reason": str}。"""
        options = ("allow_once", "allow_always", "reject", "reason")
        self.confirm_mode = True
        self.confirm_tool = {"name": tool_name, "arguments": tool_args or {},
                             "description": tool_description}
        self.confirm_index = 0
        self.confirm_reason_mode = False
        self._confirm_buf = TextBuffer()
        try:
            try:
                _flush_input()
            except Exception:
                pass
            self.render()
            while True:
                ev = _read_key()
                kind, value = ev if ev is not None else ("tick", "")
                if kind in ("tick", "mode_switch"):
                    if kind == "tick" and _pump_dead():
                        # 读键泵崩溃：无键可达，默认拒绝收场防弹窗永久卡死
                        return {"action": "reject", "reason": "输入线程已退出"}
                    continue
                if self.confirm_reason_mode:
                    # 拒绝原因输入态
                    if kind == "interrupt":
                        return {"action": "reject", "reason": ""}
                    if kind == "escape":
                        self.confirm_reason_mode = False
                        self._confirm_buf.clear()
                        self.render()
                        continue
                    if kind in ("submit", "newline"):
                        return {"action": "reject", "reason": self._confirm_buf.to_text().strip()}
                    if kind == "char":
                        if isinstance(value, str) and value and all(ord(c) >= 32 for c in value):
                            self._confirm_buf.insert(value)
                            self.render()
                        continue
                    if kind == "backspace":
                        self._confirm_buf.backspace()
                        self.render()
                        continue
                    if kind == "paste":
                        flat = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
                        self._confirm_buf.insert(flat)
                        self.render()
                        continue
                    continue
                # 选项模式
                if kind in ("interrupt", "escape"):
                    return {"action": "reject", "reason": ""}
                if kind == "up" or (kind == "hotkey" and str(value).endswith("up")):
                    self.confirm_index = (self.confirm_index - 1) % len(options)
                    self.render()
                    continue
                if kind == "down" or (kind == "hotkey" and str(value).endswith("down")):
                    self.confirm_index = (self.confirm_index + 1) % len(options)
                    self.render()
                    continue
                if kind == "mouse_wheel":
                    # 滚轮滚动会话树（面板固定在输入框位置），不再用于切换选项
                    self._scroll_tree_by(3 if value == "down" else -3)
                    self.render()
                    continue
                if kind == "pageup" or (kind == "hotkey" and str(value) == "pageup"):
                    self._scroll_tree_by(-self._row_meta.get("tree_h", 10))
                    self.render()
                    continue
                if kind == "pagedown" or (kind == "hotkey" and str(value) == "pagedown"):
                    self._scroll_tree_by(self._row_meta.get("tree_h", 10))
                    self.render()
                    continue
                if kind == "submit":
                    action = options[self.confirm_index]
                    if action == "reason":
                        self.confirm_reason_mode = True
                        self._confirm_buf = TextBuffer()
                        self.render()
                        continue
                    return {"action": action, "reason": ""}
                # 数字快捷键 1/2/3
                if kind == "char" and value in ("1", "2", "3"):
                    idx = int(value) - 1
                    action = options[idx]
                    if action == "reason":
                        self.confirm_index = idx
                        self.confirm_reason_mode = True
                        self._confirm_buf = TextBuffer()
                        self.render()
                        continue
                    return {"action": action, "reason": ""}
        finally:
            self.confirm_mode = False
            self.confirm_reason_mode = False
            self.render()

    def choose(self, options: List[tuple], prompt: str = "") -> str:
        lines = []
        if prompt:
            lines.append(f"{prompt}:")
        for key, label in options:
            lines.append(f"  {key}) {label}")
        content = "\n".join(lines)
        self.messages.append({"role": "system", "content": content, "type": "help"})
        # 写入 session，避免随后 _sync 用 session 覆盖后选项消失
        try:
            sess = memory_mod.get_session()
            if sess is not None:
                sess.add_message("system", content, type="help")
        except Exception:
            pass
        self.render()
        return self.read_line().strip()

    def _sync_keymap(self) -> None:
        """由 self.keys 重编译倒排表（O(动作×绑定)，仅配置变更时）"""
        self.keymap.compile(
            {
                "send": self.keys.get("send"),
                "newline": self.keys.get("newline"),
                "switch_focus": self.keys.get("switch_focus"),
                "switch_mode": self.keys.get("switch_mode"),
                "complete": self.keys.get("complete"),
                "scroll_up": self.keys.get("scroll_up"),
                "scroll_down": self.keys.get("scroll_down"),
                "expand": self.keys.get("expand"),
                "collapse": self.keys.get("collapse"),
                "rollback": self.keys.get("rollback"),
            }
        )

    def _is_mode_switch(self, kind: str, value: Any) -> bool:
        """shift+tab 始终切换模式；额外尊重设置中的 switch_mode 映射"""
        if kind == "mode_switch":
            return True
        self._sync_keymap()
        act = self.keymap.resolve(Context.INPUT, kind, value)
        return act == Action.MODE_CYCLE

    # ----- 历史会话面板 -----


    def show_sessions_form(self, items: List[dict], current_id: str = "", delete_session=None) -> Optional[dict]:
        """历史会话面板（阻塞）：切换/新建/删除返回动作，由宿主执行持久化操作。"""
        self.sessions_mode = True
        self.sessions_items = list(items)
        self.sessions_index = 0
        self._sessions_scroll = 0
        self._sessions_current_id = current_id
        self._sessions_confirm_delete = False
        self.sessions_notice = "↑↓ 选择 · Enter 切换 · d 删除 · Esc 取消"
        try:
            _flush_input()
        except Exception:
            pass
        self.render()
        while True:
            key = _read_key()
            if key is None:
                key = ("tick", "")
            kind, value = key
            if kind == "tick":
                continue
            if kind in ("interrupt", "escape"):
                self.sessions_mode = False
                return None
            if kind == "mode_switch":
                continue
            if kind in ("submit", "submit_ctrl"):
                if not self.sessions_items:
                    continue
                item = self.sessions_items[self.sessions_index]
                self.sessions_mode = False
                if item.get("action") == "new":
                    return {"action": "new"}
                return {"action": "switch", "id": item.get("id"), "title": item.get("title")}
            if kind == "delete" or (kind == "char" and str(value).lower() == "d"):
                item = self.sessions_items[self.sessions_index] if self.sessions_items else None
                if not item or item.get("action") == "new":
                    self.render()
                    continue
                if item.get("id") == self._sessions_current_id:
                    self._sessions_confirm_delete = False
                    self.sessions_notice = "当前会话不可删除"
                    self.render()
                    continue
                if not self._sessions_confirm_delete:
                    self._sessions_confirm_delete = True
                    self.sessions_notice = f"确认删除「{_oneline(str(item.get('title') or ''))}」？再按 d 确认，其它键取消"
                    self.render()
                    continue
                result: Any = delete_session(item.get("id")) if callable(delete_session) else None
                resources = (result or {}).get("resources") or {}
                removed = bool(result and result.get("ok") and resources.get("session", {}).get("removed"))
                if removed:
                    self.sessions_items.pop(self.sessions_index)
                    if self.sessions_index >= len(self.sessions_items):
                        self.sessions_index = max(0, len(self.sessions_items) - 1)
                    summary = " ".join(f"{name} {row.get('removed', 0)}" for name, row in resources.items())
                    self.sessions_notice = f"会话及衍生记录已删除 · {summary}"
                elif result is None:
                    self.sessions_notice = "删除失败"
                else:
                    details = "；".join(
                        f"{name}: {'、'.join(row.get('errors') or [])}"
                        for name, row in resources.items() if not row.get("ok")
                    )
                    self.sessions_notice = "会话删除不完整" + (f" · {details}" if details else "")
                self._sessions_confirm_delete = False
                self.render()
                continue
            if self._sessions_confirm_delete:
                # 任意其它键取消删除确认
                self._sessions_confirm_delete = False
                self.sessions_notice = "↑↓ 选择 · Enter 切换 · d 删除 · Esc 取消"
            dirn = _key_direction(kind, value)
            if dirn == "up":
                if self.sessions_index > 0:
                    self.sessions_index -= 1
            elif dirn == "down":
                if self.sessions_index < len(self.sessions_items) - 1:
                    self.sessions_index += 1
            self.render()


# ----- 输入栈：core.keyinput（prompt_toolkit 后端，旧实现在 _recycle/） -----

def _flush_input():
    from core import keyinput

    keyinput.flush_input()


def _key_direction(kind: str, value: str) -> Optional[str]:
    """归一化方向键事件：kind=up… 或 hotkey=ctrl+up 均映射为 up/down/left/right。"""
    from core import keyinput

    return keyinput.direction_of(kind, value)


def _read_key():
    """输入统一走 core.keyinput"""
    from core import keyinput

    return keyinput.read_key_event()


def _pump_dead():
    """读键泵是否已崩溃（keyinput 死亡哨兵）"""
    from core import keyinput

    return keyinput.pump_dead()


def _read_events(timeout: float = 0.0):
    """批处理读取：一次抽干输入队列返回事件列表（空列表=本轮无键）。

    timeout=0 非阻塞（固定帧循环供拍，帧尾 sleep 控制节拍）。"""
    from core import keyinput

    return keyinput.read_events(timeout)


def get_app() -> TuiApp:
    global _app
    if _app is None:
        _app = TuiApp()
    return _app


def settings(config) -> dict:
    return get_app().show_settings_form(config)
