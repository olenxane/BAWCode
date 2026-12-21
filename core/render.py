# -*- coding: utf-8 -*-
"""渲染器：主题/ANSI 工具、会话树与分区布局、滚动条、选区、代码高亮。
渲染方法以混入类 RenderMixin。TuiApp 的状态由 ui.py 持有，本模块只读取/产出屏幕内容。
"""

from __future__ import annotations

import difflib
import functools
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.text import Text

    HAS_RICH = True
except ImportError:
    HAS_RICH = False

from pygments.lexers import get_lexer_by_name as _pyg_lexer_by_name
from pygments.lexers import get_lexer_for_filename as _pyg_lexer_for_filename
from pygments.token import Token
from pygments.util import ClassNotFound as _PygClassNotFound
HAS_PYGMENTS = True
from core import commands as cmdsys
from core import hooks as hooks_mod
from core import keymap as keymap_mod
from core import mcp as mcp_mod
from core import memory as memory_mod
from core import pasteboard
from core import policy
from core.plugin_system import dependencies as deps_mod
from core import snapshot as snapshot_mod
from core import subagent as subagent_mod
from core import toolstore as toolstore_mod
from core import tokens as tokenmod
from core.tools import tool_failure_hint
from core.ui_state import UiState
from core.keymap import Action, Context, Keymap
from core.textbuf import TextBuffer
from wcwidth import wcwidth
from core.config import (
    THEME_DIR,
    THINKING_OPTIONS,
    make_model_name,
)
from core.log import get_logger

log = get_logger("render")

from core.llm import CANCELLED as CANCEL_RESULT

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


@functools.lru_cache(maxsize=128)
def cached_safe_text(text: str) -> str:
    return _CONTROL_RE.sub("", text.replace("\r\n", "\n"))


def safe_text(text: str) -> str:
    """清理正文控制字符，长正文不留缓存副本。"""
    text = str(text or "")
    if len(text) > 4096:
        return _CONTROL_RE.sub("", text.replace("\r\n", "\n"))
    return cached_safe_text(text)

# 会话树收起渲染：消息类节点最多显示的视觉行数，超出部分折叠并附「… (+N 行)」指示行
_TREE_INLINE_CAP = 3

# 参与 3 行折叠的消息类节点；assistant/stream_* 全文显示，plan/help 走子节点机制
_TREE_FOLD_KINDS = {"user", "tool", "system", "system_prompt"}

_STATUS_ICON = {"pending": "○", "running": "◐", "done": "●", "failed": "✗"}

# 工具状态图标：普通字符存进 label，渲染期着色（label 经 safe_text 会剥离 ANSI）
_GLYPH_OK = "✓"
_GLYPH_FAIL = "×"

# 树底阶段提示转轮：盲文方点阵帧序（cli-spinners "dots" 同款，80ms/帧）
_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

# 「思考中」文案池：树底提示每 4s 轮换一句（按时间槽取值，帧循环无状态、线程安全）
_THINKING_PHRASES = (
    "脑子加载中...", "整理上下文", "翻找思路...", "灵感加载中...",
)

_HINT_ROTATE_SECONDS = 4.0

# 提示行「本轮 token」流式增量的本地分词刷新间隔（秒）：已完成轮次即时累加，流式部分按此节流
_TURN_TOKENS_REFRESH = 2.0

# 树底阶段文案池：key=「 · 」前的阶段基名，值=按时间槽轮换的文案元组（帧循环无状态、线程安全）；
# 带后缀的阶段（如「工具调用中 · read」）轮换基名文案、保留后缀；未登记的阶段按原样显示
_PHASE_POOLS = {
    "思考中": _THINKING_PHRASES,
    "工具调用中": ("调用工具中", "敲打工具中", "正在对工具进行深度求索"),
    "待确认": ("等待确认", "等待你的决定"),
}

# 控制台鼠标 y → compose 行号偏移
_MOUSE_Y_OFFSET = 0

# 工具显示分类：读取类保持概要；命令类显示输入命令 + 折叠输出；写入/编辑类显示高亮全文/diff
_TOOL_CMD = {"execute_command", "run_program"}

_TOOL_WRITE = {"write"}

_TOOL_EDIT = {"edit_file"}


# diff 行底色（叠在关键词高亮前景之上）：红删 / 绿增
_DIFF_DEL_BG = (58, 26, 30)

_DIFF_ADD_BG = (26, 54, 34)

# 流式思考滚动窗口行数；完成后落库思考固定折叠为一行
_STREAM_THINKING_LINES = 5

def _command_head(command: str, limit: int = 24) -> str:
    """命令头提取：取前两个 token，clip 到 limit 显示宽——供树节点显示简洁命令"""
    parts = str(command or "").strip().split()
    if not parts:
        return ""
    return _clip(" ".join(parts[:2]), limit)

DEFAULT_COLORS = {
    "title": (87, 199, 255),
    "accent": (61, 220, 255),
    "ok": (61, 255, 160),
    "warn": (255, 209, 102),
    "err": (255, 107, 122),
    "tool": (199, 146, 234),
    "dim": (127, 146, 173),
    "ink": (214, 226, 240),
    "line": (42, 59, 85),
    "highlight_bg": (31, 78, 121),
    # 会话消息配色：角色徽标用饱和色加粗，正文由角色色混合 ink 生成浅色变体
    "user_msg": (70, 184, 178),      # 46b8b2 明青
    "agent": (143, 191, 106),        # 8fbf6a 新叶绿
    "thinking": (79, 163, 159),      # 4fa39f 灰青
    "tool_title": (20, 186, 188),    # 14babc
    "tool_content": (255, 255, 255), # 纯白
    "subagent": (240, 156, 88),      # f09c58 子代理节点/直播（暖橙，与主对话区分）
    "mcp": (106, 204, 132),          # 6acc84 MCP 状态行（外接服务器，冷绿示连通）
    "tree_guide": (58, 85, 120),     # 3a5578 会话树引导线（│）
    "selection_bg": (42, 82, 134),   # 2a5286 自绘选区背景（比光标高亮略深一档）
    # Markdown 内联/块级样式与关键信息高亮：仅作用于对话消息正文
    "md_bold": (255, 255, 255),      # ffffff 粗体加亮
    "md_italic": (111, 207, 151),    # 6fcf97 斜体绿
    "md_code": (230, 192, 123),      # e6c07b 行内代码
    "md_heading": (127, 212, 255),   # 7fd4ff 标题
    "md_list": (255, 209, 102),      # ffd166 列表符号
    "md_quote": (138, 155, 176),     # 8a9bb0 引用
    "md_strike": (127, 146, 173),    # 7f92ad 删除线
    "path": (97, 175, 239),          # 61afef 文件路径
    "func": (199, 146, 234),         # c792ea 函数/方法名
    "cmd": (152, 195, 121),          # 98c379 命令
    "url": (86, 182, 194),           # 56b6c2 URL
    "code_string": (152, 195, 121),  # 98c379 代码字符串
    # diff 行内背景（叠加在语法高亮之上）：绿增/红删，与 diff 行底色区分
    "diff_add_bg": (30, 74, 50),     # 1e4a32 增行行背景
    "diff_del_bg": (86, 30, 40),     # 561e28 删行行背景
    # 命令行工具：$ 提示符颜色
    "cmd_prompt": (152, 195, 121),   # 98c379 命令提示符
}

TIPS = [
    "界面输入框：Enter 提交 · Shift+Enter 换行 · Tab 补全/切焦点",
    "回合中 Enter 插话并入本轮 · Ctrl+Q 排队为新回合 · Esc 打断回滚",
    "Shift+Tab 或 /mode 切换访问模式",
    "/model 切换模型 · /settings 打开设置",
    "树模式 Ctrl+Z 回退到选中节点 · 再按取消",
    "设置：↑↓选项 · ←→切换 · 文本项 Enter 后行输入编辑",
    "提供商页 Enter 保存并应用激活提供商",
    "中文输入时绘制合并刷新，候选上屏后自动更新",
    "/theme 列出并载入主题",
]

def _fmt_elapsed(seconds: float) -> str:
    """耗时人类可读：2m 25s / 45s / 1h 3m 7s"""
    total = max(0, int(seconds or 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"

def _fmt_tokens(n: int) -> str:
    """token 数紧凑显示：999 / 1.2k / 16k"""
    n = max(0, int(n or 0))
    if n < 1000:
        return str(n)
    return f"{n / 1000.0:.1f}".rstrip("0").rstrip(".") + "k"

def _enable_windows_ansi() -> None:
    """Windows：仅开启输出 VT（0x0004）

    不开启输入 VT（0x0020）。与 terminal-music-player 一致：
    msvcrt 对方向键走 0xE0/0x00 + 扫描码；Shift+Tab 由扫描码 15 识别。
    若终端仍投递 CSI，keyinput 已兼容解析且半包不会误判为 Esc。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        STD_OUTPUT_HANDLE = -11
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004

        out = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(out, ctypes.byref(mode)):
            kernel32.SetConsoleMode(out, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
    except Exception:
        pass

def _term_size() -> Tuple[int, int]:
    cols = os.environ.get("COLUMNS") or os.environ.get("BAW_COLS")
    rows = os.environ.get("LINES") or os.environ.get("BAW_LINES")
    if cols and rows and cols.strip().isdigit() and rows.strip().isdigit():
        return max(70, int(cols)), max(22, int(rows))
    size = shutil.get_terminal_size(fallback=(100, 30))
    return max(70, size.columns), max(22, size.lines)

def _char_width(ch: str) -> int:
    if not ch:
        return 0
    w = wcwidth(ch)
    # wcwidth 对控制字符返回 -1，按 1 列记（与终端占位一致的保守值）
    return w if w >= 0 else 1

def _display_width(text: str) -> int:
    return sum(_char_width(ch) for ch in _ANSI_RE.sub("", text or ""))

def split_at_cells(text: str, cut: int) -> tuple:
    """按显示列宽切开；cut 为左段应占单元格数。宽字符不折半。"""
    if cut <= 0:
        return "", text or ""
    src = text or ""
    used = 0
    for i, ch in enumerate(src):
        w = _char_width(ch)
        if used + w > cut:
            return src[:i], src[i:]
        used += w
        if used == cut:
            return src[: i + 1], src[i + 1 :]
    return src, ""

def _hex_rgb(value: str) -> Optional[Tuple[int, int, int]]:
    text = (value or "").strip()
    if not text.startswith("#") or len(text) != 7:
        return None
    try:
        return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)
    except ValueError:
        return None

def _fg(rgb: Tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"\033[38;2;{r};{g};{b}m"

def _bg(rgb: Tuple[int, int, int]) -> str:
    r, g, b = rgb
    return f"\033[48;2;{r};{g};{b}m"

def _mix(c1: Tuple[int, int, int], c2: Tuple[int, int, int], t: float) -> Tuple[int, int, int]:
    """c1 向 c2 混合 t（0~1）：由角色饱和色生成浅色正文变体"""
    out = [round(a + (b - a) * t) for a, b in zip(c1, c2)]
    return out[0], out[1], out[2]

def _copy_to_clipboard(text: str) -> bool:
    """CF_UNICODETEXT 写入系统剪贴板（win32；失败静默返回 False 不打断渲染）"""
    if sys.platform != "win32" or not text:
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # 显式原型：64 位下 windll 默认把句柄返回值截成 32 位 c_int，
        # GlobalAlloc 的 HGLOBAL 高位被砍会导致 GlobalLock 拿野句柄返回 NULL
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
        CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
        buf = text.encode("utf-16-le") + b"\x00\x00"
        opened = False
        for _ in range(6):  # 剪贴板是共享资源，被短暂锁住时按惯例重试
            if user32.OpenClipboard(0):
                opened = True
                break
            time.sleep(0.03)
        if not opened:
            return False
        try:
            if not user32.EmptyClipboard():
                return False
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(buf))
            if not handle:
                return False
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                kernel32.GlobalFree(handle)
                return False
            ctypes.memmove(ptr, buf, len(buf))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(CF_UNICODETEXT, handle):
                kernel32.GlobalFree(handle)  # 失败时回收；成功后句柄归系统
                return False
            return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return False

def _clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    out, used = [], 0
    for ch in safe_text(_ANSI_RE.sub("", text or "")):
        w = _char_width(ch)
        if used + w > width:
            # 尾部吐出字符给 … 腾 1 列，保证 dw<=width（超宽折行会破 inline 的 live_h 记账）
            while out and used + 1 > width:
                used -= _char_width(out.pop())
            if used + 1 <= width:
                out.append("…")
            break
        out.append(ch)
        used += w
    return "".join(out)

def _wrap_width(text: str, width: int, max_rows: int = 0) -> List[str]:
    """按显示宽度折行（CJK 宽度感知，保留显式换行）；max_rows>0 时只留末 N 行"""
    if width <= 0:
        return [""]
    rows: List[str] = []
    for raw in safe_text(str(text or "")).split("\n"):
        cur, used = "", 0
        for ch in raw:
            w = _char_width(ch)
            if used + w > width and cur:
                rows.append(cur)
                cur, used = ch, w
            else:
                cur += ch
                used += w
        rows.append(cur)
    if max_rows > 0 and len(rows) > max_rows:
        return ["…"] + rows[-(max_rows - 1):]
    return rows

def _clip_keep_ansi(text: str, width: int) -> str:
    if width <= 0:
        return ""
    src = (text or "").replace("\r", "").replace("\n", " ")
    out, used, i = [], 0, 0
    while i < len(src):
        if src[i] == "\x1b":
            match = _ANSI_RE.match(src, i)
            if match:
                out.append(match.group(0))
                i = match.end()
                continue
        w = _char_width(src[i])
        if used + w > width:
            if used + 1 <= width:
                out.append("…")
            break
        out.append(src[i])
        used += w
        i += 1
    out.append("\033[0m")
    return "".join(out)

def _wrap_keep_ansi(text: str, width: int) -> List[str]:
    """按显示宽度折行并保留 ANSI（续行重放当前 SGR 前景色）；供语法高亮/diff 行折行使用"""
    if width <= 0:
        return [""]
    src = (text or "").replace("\r", "").replace("\n", " ")
    rows: List[str] = []
    cur: List[str] = []
    used = 0
    active = ""  # 当前前景色 SGR
    i = 0
    while i < len(src):
        if src[i] == "\x1b":
            m = _ANSI_RE.match(src, i)
            if m:
                code = m.group(0)
                cur.append(code)
                if code.endswith("m"):
                    if code in ("\x1b[0m", "\x1b[m", "\x1b[39m", "\x1b[49m"):
                        active = ""
                    else:
                        active = code
                i = m.end()
                continue
        ch = src[i]
        w = _char_width(ch)
        if used + w > width and cur:
            cur.append("\033[0m")
            rows.append("".join(cur))
            cur = [active] if active else []
            used = 0
        cur.append(ch)
        used += w
        i += 1
    cur.append("\033[0m")
    rows.append("".join(cur))
    return rows or [""]

@functools.lru_cache(maxsize=256)
def _lexer_for(filename: str):
    """按文件名/扩展名取 pygments 词法；无 pygments 或未知类型返回 None（降级纯文本）

    选择结果按文件名缓存：pygments 每次查找都会重新发现插件词法器（扫描已安装包的
    entry points，单次数十毫秒），历史会话逐节点高亮同一文件名会被反复查询。"""
    if not HAS_PYGMENTS or not filename:
        return None
    try:
        return _pyg_lexer_for_filename(filename)
    except _PygClassNotFound:
        return None
    except Exception:
        return None

@functools.lru_cache(maxsize=128)
def _lexer_by_name(lang: str):
    """按围栏语言名取 pygments 词法；无 pygments 或未知语言返回 None（降级纯文本）

    与 _lexer_for 同理缓存选择结果：围栏语言名在会话内高度重复。"""
    if not HAS_PYGMENTS or not lang:
        return None
    try:
        return _pyg_lexer_by_name(lang)
    except _PygClassNotFound:
        return None
    except Exception:
        return None

def _kw_lines_lexer(lexer, code: str, kw_fg: str, base_fg: str, cmt_fg: str, str_fg: str) -> Tuple[str, ...]:
    """已定词法：代码 → 每行关键词/注释/字符串着色的字符串，其余由外层主题色决定。"""
    if not code:
        return ()
    code = safe_text(code)
    want = code.splitlines() or [""]
    if lexer is None:
        return tuple(want)
    try:
        parts: List[str] = []
        for ttype, value in lexer.get_tokens(code):
            if not value:
                continue
            if ttype in Token.Comment:
                parts.append(cmt_fg + value + base_fg)
            elif ttype in Token.String:
                parts.append(str_fg + value + base_fg)
            elif ttype in Token.Keyword:
                parts.append(kw_fg + value + base_fg)
            else:
                parts.append(value)
        lines = "".join(parts).split("\n")
    except Exception:
        return tuple(want)
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) != len(want):
        return tuple(want)  # 行数错位：宁可不带高亮也不串行
    return tuple(lines)

@functools.lru_cache(maxsize=128)
def _kw_lines(filename: str, code: str, kw_fg: str, base_fg: str, cmt_fg: str, str_fg: str) -> Tuple[str, ...]:
    """代码 → 每行关键词/注释/字符串着色，其余字符不着色由外层主题色决定。

    关键词取 Token.Keyword，注释取 Token.Comment，字符串取 Token.String；
    着色后立即恢复 base_fg，行数与 splitlines 对齐。"""
    return _kw_lines_lexer(_lexer_for(filename), code, kw_fg, base_fg, cmt_fg, str_fg)

@functools.lru_cache(maxsize=128)
def _kw_lines_lang(lang: str, code: str, kw_fg: str, base_fg: str, cmt_fg: str, str_fg: str) -> Tuple[str, ...]:
    """围栏代码块按语言名高亮关键词/注释/字符串；未知语言降级纯文本"""
    return _kw_lines_lexer(_lexer_by_name(lang), code, kw_fg, base_fg, cmt_fg, str_fg)

@functools.lru_cache(maxsize=64)
def _hl_rows_wrapped(filename: str, code: str, width: int, kw_fg: str, base_fg: str, dim_fg: str, str_fg: str) -> Tuple[str, ...]:
    """代码全文 → 行号 + 关键词/注释/字符串高亮 + 按宽度折行的渲染行。

    行号右对齐定宽、后接 │ 分隔；折行续行留等宽空白，内容列与行号列对齐；
    注释沿用 dim_fg 灰色。"""
    src = code.splitlines() or [""]
    num_w = len(str(len(src)))
    lead_w = num_w + 3  # "NN │ "
    code_w = max(1, width - lead_w)
    pad = " " * lead_w
    rows: List[str] = []
    for i, line in enumerate(_kw_lines(filename, code, kw_fg, base_fg, dim_fg, str_fg) or tuple(src), 1):
        pieces = _wrap_keep_ansi(line, code_w)
        for k, piece in enumerate(pieces):
            head = f"{str(i).rjust(num_w)} {dim_fg}│{base_fg} " if k == 0 else pad
            rows.append(head + piece)
    return tuple(rows)


@functools.lru_cache(maxsize=64)
def _diff_wrapped(filename: str, old: str, new: str, code_w: int, kw_fg: str, base_fg: str, cmt_fg: str, str_fg: str) -> Tuple[Tuple[str, int, Tuple[str, ...]], ...]:
    """old→new 统一 diff → ((标记, 行号, 折行后的行元组), ...)。

    标记 ' ' / '-' / '+'；行号删除行取旧文件、其余取新文件；代码按关键词/注释/字符串高亮。
    code_w 为内容折行宽度，不含行号与标记列。"""
    old_l = old.splitlines() if old else []
    new_l = new.splitlines() if new else []
    old_hl = list(_kw_lines(filename, old, kw_fg, base_fg, cmt_fg, str_fg)) if old else []
    new_hl = list(_kw_lines(filename, new, kw_fg, base_fg, cmt_fg, str_fg)) if new else []
    if len(old_hl) != len(old_l):
        old_hl = old_l
    if len(new_hl) != len(new_l):
        new_hl = new_l
    items: List[Tuple[str, int, Tuple[str, ...]]] = []

    def _emit(marker: str, hl: List[str], idx: int, lineno: int) -> None:
        text = hl[idx] if 0 <= idx < len(hl) else ""
        items.append((marker, lineno, tuple(_wrap_keep_ansi(text, code_w))))

    sm = difflib.SequenceMatcher(a=old_l, b=new_l, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i1, i2):
                _emit(" ", new_hl, j1 + (k - i1), j1 + (k - i1) + 1)
        elif tag == "delete":
            for k in range(i1, i2):
                _emit("-", old_hl, k, k + 1)
        elif tag == "insert":
            for k in range(j1, j2):
                _emit("+", new_hl, k, k + 1)
        elif tag == "replace":
            for k in range(i1, i2):
                _emit("-", old_hl, k, k + 1)
            for k in range(j1, j2):
                _emit("+", new_hl, k, k + 1)
    return tuple(items)

def _scrollbar_geometry(total: int, tree_h: int, scroll: int) -> Tuple[int, int]:
    """滚动条滑块几何：(thumb_h, thumb_top)。"""
    max_scroll = max(1, total - tree_h)
    thumb_h = max(1, round(tree_h * tree_h / total))
    thumb_top = round(max(0, min(scroll, max_scroll)) * (tree_h - thumb_h) / max_scroll)
    return thumb_h, min(thumb_top, tree_h - thumb_h)

def _pad(text: str, width: int) -> str:
    visible = _display_width(text)
    return text if visible >= width else text + " " * (width - visible)

def _wrap(text: str, width: int) -> List[str]:
    if width <= 0:
        return [""]
    lines: List[str] = []
    for para in (text or "").splitlines() or [""]:
        if not para:
            lines.append("")
            continue
        cur, used = "", 0
        for ch in para:
            w = _char_width(ch)
            if used + w > width:
                lines.append(cur)
                cur, used = ch, w
            else:
                cur += ch
                used += w
        if cur:
            lines.append(cur)
    return lines or [""]

def _wrap_line(text: str, width: int) -> List[str]:
    """单条逻辑行按显示宽度贪心折断；宽字符不折半。"""
    if width <= 0:
        return [""]
    if not text:
        return [""]
    lines: List[str] = []
    cur, used = "", 0
    for ch in text:
        w = _char_width(ch)
        if w > width:
            # 单字就超宽：单独成行
            if cur:
                lines.append(cur)
            lines.append(ch)
            cur, used = "", 0
            continue
        if used + w > width:
            lines.append(cur)
            cur, used = ch, w
        else:
            cur += ch
            used += w
    lines.append(cur)
    return lines or [""]

# ----- Markdown 渲染：仅对话消息正文（user / assistant / 流式正文）-----

_MD_KINDS = {"user", "assistant", "stream_content"}

# 围栏代码块起始/结束（含可选语言名）
_MD_FENCE_RE = re.compile(r"^\s*(?:```|~~~)\s*([\w+#.-]*)\s*$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")
_MD_TASK_RE = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
_MD_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_MD_OL_RE = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_MD_HR_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
# 表格分隔行：| --- | :--: | ---: |（至少一个连字符，段间以 | 分隔）
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)*\|?\s*$")

# 内联样式：行内代码 / 粗体 / 删除线 / 链接 / 斜体（顺序即优先级）
_MD_INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|(?P<bold>\*\*[^*\n]+\*\*|__[^_\n]+__)"
    r"|(?P<strike>~~[^~\n]+~~)"
    r"|(?P<link>\[[^\]\n]+\]\([^)\n]+\))"
    r"|(?P<italic>\*[^*\n]+\*|(?<![\w])_[^_\n]+_(?![\w]))"
)

# 关键信息：可识别扩展名 / 常见命令动词
_MD_EXT = (
    "py|pyi|js|mjs|cjs|ts|tsx|jsx|json|jsonc|md|markdown|txt|toml|ya?ml|cfg|ini|conf|"
    "go|rs|java|kt|kts|c|h|cpp|hpp|cc|cs|rb|php|css|scss|less|sass|html?|xml|svg|sh|bash|"
    "zsh|ps1|bat|cmd|log|csv|tsv|sql|env|lock|gitignore|dockerfile"
)
# 命令识别分两档：强动词（非英文常用词）后接参数即认定；弱动词（易与英文常用词混淆）
# 要求邻近出现 flag/路径特征参数，避免误伤普通英文；代码区域内一律宽松识别
_MD_CMD_STRONG = (
    "npm|pnpm|yarn|npx|pip|pip3|python|python3|node|deno|bun|cargo|rustc|javac|java|"
    "docker|docker-compose|kubectl|cmake|gradle|mvn|pytest|ruff|black|mypy|flake8|"
    "tsc|eslint|prettier|webpack|vite|rsync|chmod|chown|systemctl|apt|apt-get|yum|dnf|"
    "winget|choco|rmdir|git"
)
_MD_CMD_WEAK = (
    "go|make|ninja|curl|wget|ssh|scp|grep|rg|find|sed|awk|cat|head|tail|ls|dir|cd|mkdir|"
    "rm|cp|mv|touch|tar|zip|unzip|brew"
)
_MD_CMD_ALL = _MD_CMD_STRONG + "|" + _MD_CMD_WEAK
# 命令参数限 ASCII：避免把后续中文词一并吞入命令着色
_MD_CMD_ARGS = r"(?:\s+(?:-{1,2}[A-Za-z0-9_-]+|[A-Za-z0-9./=:@_-]+)){1,6}"
_MD_CMD_STRICT = (
    r"\b(?:" + _MD_CMD_STRONG + r")\b" + _MD_CMD_ARGS
    + r"|\b(?:" + _MD_CMD_WEAK + r")\b"
    r"(?=\s+(?:[A-Za-z0-9./=:@_-]+\s+){0,2}(?:-{1,2}[A-Za-z0-9_-]+|[A-Za-z0-9_-]*[./=:@][A-Za-z0-9./=:@_-]*))"
    + _MD_CMD_ARGS
)
_MD_CMD_LOOSE = r"\b(?:" + _MD_CMD_ALL + r")\b" + _MD_CMD_ARGS

# 关键信息分组 → 调色板键：Windows 路径与裸文件名统一用 path 色
_MD_GROUP_ALIAS = {"winpath": "path", "file": "path"}

def _build_keyinfo_re(cmd_pat: str):
    return re.compile(
        r"(?P<url>https?://[^\s<>()\[\]{}\"'`]+|www\.[^\s<>()\[\]{}\"'`]+)"
        r"|(?P<winpath>[A-Za-z]:\\[^\s\"'`|<>]+)"
        r"|(?P<path>(?<![\w/])(?:[\w.@%+-]+/){2,}[\w.@%+-]+"
        r"|(?<![\w/])[\w.@%+-]+/[\w.@%+-]*\.[A-Za-z]\w*)"
        r"|(?P<file>\b[\w.-]+\.(?:" + _MD_EXT + r")\b)"
        r"|(?P<func>\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\(\))"
        r"|(?P<cmd>" + cmd_pat + r")"
    )

_MD_KEYINFO_STRICT_RE = _build_keyinfo_re(_MD_CMD_STRICT)
_MD_KEYINFO_LOOSE_RE = _build_keyinfo_re(_MD_CMD_LOOSE)

def _md_keyinfo(text: str, pal: dict, plain: str, strict: bool = True) -> str:
    """纯文本段关键信息着色：URL/路径/文件名/函数/命令；plain 为未命中段的底色"""
    if not text:
        return ""
    rx = _MD_KEYINFO_STRICT_RE if strict else _MD_KEYINFO_LOOSE_RE
    out: List[str] = []
    pos = 0
    for m in rx.finditer(text):
        if m.start() > pos:
            out.append(plain + text[pos:m.start()])
        key = _MD_GROUP_ALIAS.get(m.lastgroup or "", m.lastgroup or "")
        color = pal.get(key) or plain
        out.append(color + m.group(0) + plain)
        pos = m.end()
    if pos < len(text):
        out.append(plain + text[pos:])
    return "".join(out)

def _md_inline(text: str, pal: dict, strict: bool = True, plain: Optional[str] = None) -> str:
    """单行内联 Markdown → ANSI 字符串；plain 为普通文本底色（默认角色正文色）"""
    if not text:
        return ""
    base = plain or pal["base"]
    out: List[str] = []
    pos = 0
    for m in _MD_INLINE_RE.finditer(text):
        if m.start() > pos:
            out.append(_md_keyinfo(text[pos:m.start()], pal, base, strict))
        kind = m.lastgroup
        raw = m.group(0)
        if kind == "code":
            out.append(_md_keyinfo(raw[1:-1], pal, pal["code"], strict=False) + base)
        elif kind == "bold":
            out.append(_md_keyinfo(raw[2:-2], pal, pal["bold"], strict) + base)
        elif kind == "italic":
            out.append(_md_keyinfo(raw[1:-1], pal, pal["italic"], strict) + base)
        elif kind == "strike":
            out.append("\033[9m" + pal["strike"] + raw[2:-2] + "\033[29m" + base)
        elif kind == "link":
            label, _, url = raw[1:-1].partition("](")
            out.append(pal["url"] + label + base + pal["dim"] + f" ({url})" + base)
        pos = m.end()
    if pos < len(text):
        out.append(_md_keyinfo(text[pos:], pal, base, strict))
    return "".join(out)

def _md_link_spans(line: str, url_c: str, dim_c: str) -> List[Tuple[int, int, str]]:
    """渲染行反解链接命中区（显示列）：dim 色 " (url)" 回溯最近 url 色起点，
    可点区间 = label + " (url)" 全段 → (列0, 列1, url)。折行把 url 拆断的尾部段不识别（保守不命中）"""
    spans: List[Tuple[int, int, str]] = []
    col = 0
    label_start: Optional[int] = None
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\x1b":
            m = _ANSI_RE.match(line, i)
            if m:
                code = m.group(0)
                if code == url_c:
                    label_start = col
                elif code == dim_c and label_start is not None:
                    mm = re.match(r" \(([^)]+)\)", line[m.end():])
                    if mm:
                        end = col + _display_width(mm.group(0))
                        spans.append((label_start, end, mm.group(1)))
                        label_start = None
                        col = end
                        i = m.end() + mm.end()
                        continue
                    label_start = None
                i = m.end()
                continue
        w = _char_width(ch)
        col += max(1, w)
        i += 1
    return spans


def _md_prefixed(prefix: str, prefix_c: str, content: str, width: int) -> List[str]:
    """列表/任务项：前缀着 list 色，正文按剩余宽度折行，续行悬挂对齐"""
    pw = _display_width(prefix)
    pieces = _wrap_keep_ansi(content, max(1, width - pw))
    out: List[str] = []
    for k, piece in enumerate(pieces):
        out.append((prefix_c + prefix if k == 0 else " " * pw) + piece)
    return out

def _md_code_block(code_lines: List[str], lang: str, pal: dict, width: int) -> List[str]:
    """围栏代码块：语言可识别则关键词/注释/字符串高亮，逐行折行；前缀竖线标示代码区"""
    code = "\n".join(code_lines)
    hl = list(_kw_lines_lang(lang, code, pal["accent"], pal["code"], pal["dim"], pal["str"])) if code else []
    if len(hl) != len(code_lines):
        hl = list(code_lines)
    rows: List[str] = []
    for line in hl:
        for piece in _wrap_keep_ansi(line, max(1, width - 2)):
            rows.append(pal["dim"] + "│ " + pal["code"] + piece + pal["base"])
    return rows

def _md_split_row(line: str) -> List[str]:
    """表格行按 | 切分单元格，去掉首尾空管"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _md_table_align(cell: str) -> str:
    """分隔单元格 :---: → left/center/right"""
    t = cell.strip()
    if t.startswith(":") and t.endswith(":"):
        return "center"
    if t.endswith(":"):
        return "right"
    return "left"


def _md_pad_cell(cell_ansi: str, col_w: int, align: str) -> List[str]:
    """ANSI 单元格按列宽折行成多物理行（超宽换行不截断），各行按对齐补空格到列宽"""
    out = []
    for ln in _wrap_keep_ansi(cell_ansi, col_w):
        pad = max(0, col_w - _display_width(ln))
        if align == "right":
            out.append(" " * pad + ln)
        elif align == "center":
            left = pad // 2
            out.append(" " * left + ln + " " * (pad - left))
        else:
            out.append(ln + " " * pad)
    return out


def _md_table(header: List[str], aligns: List[str], rows: List[List[str]], pal: dict, width: int) -> List[str]:
    """GFM 表格 → 带框线逐行；列宽按内容自适应，超出宽度按最宽列收缩，单元格超宽折行到下一行"""
    ncol = len(header)
    if ncol <= 0:
        return []

    def _norm(cells: List[str]) -> List[str]:
        return (cells + [""] * ncol)[:ncol]

    header = _norm(header)
    rows = [_norm(r) for r in rows]
    aligns = (list(aligns) + ["left"] * ncol)[:ncol]
    # 列宽：表头与各正文单元格的显示宽（_md_inline 已含 ANSI，_display_width 去掉计宽）
    cols: List[int] = []
    for c in range(ncol):
        w = _display_width(_md_inline(header[c], pal, plain=pal["bold"]))
        for r in rows:
            w = max(w, _display_width(_md_inline(r[c], pal)))
        cols.append(max(1, w))

    def _total() -> int:
        return sum(cols) + 3 * ncol + 1

    while _total() > width and max(cols) > 1:
        cols[cols.index(max(cols))] -= 1

    dim, base = pal["dim"], pal["base"]

    def _border(left: str, mid: str, right: str) -> str:
        return dim + left + mid.join("─" * (w + 2) for w in cols) + right + base

    def _line(cells: List[str], is_header: bool) -> List[str]:
        """单逻辑行 → 多物理行：单元格折行后按最大行数扩展，短单元格补空行"""
        wrapped: List[List[str]] = []
        for c in range(ncol):
            cell = _md_inline(cells[c], pal, plain=pal["bold"]) if is_header else _md_inline(cells[c], pal)
            wrapped.append(_md_pad_cell(cell, cols[c], aligns[c]))
        height = max(len(x) for x in wrapped)
        for c in range(ncol):
            wrapped[c] += [" " * cols[c]] * (height - len(wrapped[c]))
        out = []
        for li in range(height):
            seg = [" " + wrapped[c][li] + " " for c in range(ncol)]
            out.append(dim + "│" + base + (dim + "│" + base).join(seg) + dim + "│" + base)
        return out

    out = [_border("┌", "┬", "┐")]
    out.extend(_line(header, True))
    out.append(_border("├", "┼", "┤"))
    for r in rows:
        out.extend(_line(r, False))
    out.append(_border("└", "┴", "┘"))
    return out


def _md_render(text: str, pal: dict, width: int, links: Optional[List[Tuple[int, int, int, str]]] = None) -> List[str]:
    """对话正文 → 逐行 Markdown 渲染（块级 + 内联）并折行；返回可直拼的 ANSI 行。
    links 为收集器时逐行登记链接命中区 (行号, 列0, 列1, url)，供 Ctrl+单击命中"""
    width = max(1, width)
    base = pal["base"]
    src = safe_text(text or "").split("\n")
    rows: List[str] = []
    i, n = 0, len(src)
    while i < n:
        line = src[i]
        fence = _MD_FENCE_RE.match(line)
        if fence:
            lang = (fence.group(1) or "").strip()
            code_lines: List[str] = []
            i += 1
            while i < n and not _MD_FENCE_RE.match(src[i]):
                code_lines.append(src[i])
                i += 1
            i += 1  # 越过结束围栏（缺失时到末尾）
            rows.extend(_md_code_block(code_lines, lang, pal, width))
            continue
        if not line.strip():
            rows.append("")
            i += 1
            continue
        if _MD_HR_RE.match(line):
            rows.append(pal["dim"] + "─" * width + base)
            i += 1
            continue
        # 表格：表头行含 | 且下一行为分隔行 | --- | --- |（分隔行须含 | 以免误吞 HR）
        if "|" in line and i + 1 < n and "|" in src[i + 1] and _MD_TABLE_SEP_RE.match(src[i + 1]):
            header = _md_split_row(line)
            aligns = [_md_table_align(c) for c in _md_split_row(src[i + 1])]
            i += 2
            body: List[List[str]] = []
            while i < n and "|" in src[i] and src[i].strip():
                body.append(_md_split_row(src[i]))
                i += 1
            rows.extend(_md_table(header, aligns, body, pal, width))
            continue
        heading = _MD_HEADING_RE.match(line)
        if heading:
            inline_body = _md_inline(heading.group(2).strip(), pal, plain=pal["heading"])
            rows.extend(_wrap_keep_ansi(inline_body + base, width))
            i += 1
            continue
        quote = _MD_QUOTE_RE.match(line)
        if quote:
            inline_body = _md_inline(quote.group(1), pal, plain=pal["quote"])
            rows.extend(_wrap_keep_ansi(pal["quote"] + "│ " + inline_body + base, width))
            i += 1
            continue
        task = _MD_TASK_RE.match(line)
        if task:
            box = "☑ " if task.group(2).lower() == "x" else "☐ "
            rows.extend(_md_prefixed(task.group(1) + box, pal["list"], _md_inline(task.group(3), pal), width))
            i += 1
            continue
        ul = _MD_UL_RE.match(line)
        if ul:
            rows.extend(_md_prefixed(ul.group(1) + "• ", pal["list"], _md_inline(ul.group(2), pal), width))
            i += 1
            continue
        ol = _MD_OL_RE.match(line)
        if ol:
            rows.extend(_md_prefixed(f"{ol.group(1)}{ol.group(2)}. ", pal["list"], _md_inline(ol.group(3), pal), width))
            i += 1
            continue
        rows.extend(_wrap_keep_ansi(_md_inline(line, pal), width))
        i += 1
    if links is not None:
        url_c, dim_c = pal.get("url") or "", pal.get("dim") or ""
        if url_c and dim_c:
            for li, ln in enumerate(rows):
                if url_c not in ln:
                    continue  # 无链接色的行快速跳过，省去逐字符扫描
                for a, b, u in _md_link_spans(ln, url_c, dim_c):
                    links.append((li, a, b, u))
    return rows or [""]

class Layout:
    """多行输入布局：按逻辑行缓存 visual 行，编辑只重折脏行（宽度来自 wcwidth）。"""

    __slots__ = ("width", "_paras", "_visuals", "_dirty")

    def __init__(self, text: str = "", width: int = 40) -> None:
        self.width = max(1, width)
        self._paras: List[str] = (text or "").split("\n")
        self._visuals: List[List[str]] = []
        self._dirty: set = set(range(len(self._paras)))
        self._reflow_dirty()

    def set_width(self, width: int) -> None:
        width = max(1, width)
        if width == self.width:
            return
        self.width = width
        self._dirty = set(range(len(self._paras)))
        self._reflow_dirty()

    def set_text(self, text: str) -> None:
        self._paras = (text or "").split("\n")
        self._dirty = set(range(len(self._paras)))
        self._visuals = []
        self._reflow_dirty()

    def apply_edit(self, text: str, cursor: int) -> None:
        """用完整文本 + 光标做增量：仅重折内容变化的逻辑行。"""
        new = (text or "").split("\n")
        # 对齐前缀
        i = 0
        while i < len(self._paras) and i < len(new) and self._paras[i] == new[i]:
            i += 1
        # 对齐后缀
        j = 0
        while (
            j < len(self._paras) - i
            and j < len(new) - i
            and self._paras[len(self._paras) - 1 - j] == new[len(new) - 1 - j]
        ):
            j += 1
        old_mid_end = len(self._paras) - j
        new_mid_end = len(new) - j
        self._dirty = set(range(i, max(i, new_mid_end)))
        # visuals 对齐切片
        head = self._visuals[:i] if i <= len(self._visuals) else []
        tail = self._visuals[old_mid_end:] if old_mid_end <= len(self._visuals) else []
        mid_slots = max(0, new_mid_end - i)
        self._paras = new
        self._visuals = head + [[] for _ in range(mid_slots)] + tail
        # 长度校正
        if len(self._visuals) != len(self._paras):
            self._dirty = set(range(len(self._paras)))
            self._visuals = [[] for _ in self._paras]
        self._reflow_dirty()
        _ = cursor

    def _reflow_dirty(self) -> None:
        if len(self._visuals) != len(self._paras):
            self._visuals = [[] for _ in self._paras]
            self._dirty = set(range(len(self._paras)))
        for i in list(self._dirty):
            if 0 <= i < len(self._paras):
                self._visuals[i] = _wrap_line(self._paras[i], self.width)
        self._dirty.clear()

    def visual_rows(self) -> List[str]:
        rows: List[str] = []
        for vs in self._visuals:
            rows.extend(vs if vs else [""])
        return rows or [""]

    def cursor_visual(self, text: str, cursor: int) -> Tuple[int, int]:
        """返回 (visual_row, cells_before_cursor)。"""
        text = text or ""
        cursor = max(0, min(len(text), cursor))
        before = text[:cursor]
        # 光标所在逻辑行序号与行内偏移
        para_index = before.count("\n")
        last_nl = before.rfind("\n")
        col_in_para = cursor - (last_nl + 1)
        para = self._paras[para_index] if para_index < len(self._paras) else ""
        prefix = para[:col_in_para]
        wrapped = self._visuals[para_index] if para_index < len(self._visuals) else _wrap_line(para, self.width)
        if not wrapped:
            wrapped = [""]
        # 重建前缀折行以定位（仅短前缀）
        if prefix:
            pre_wrapped = _wrap_line(prefix, self.width)
            row_in_para = len(pre_wrapped) - 1
            cells = _display_width(pre_wrapped[-1]) if pre_wrapped else 0
        else:
            row_in_para = 0
            cells = 0
        # 绝对 visual 行 = 前面逻辑行的 visual 行数 + row_in_para
        visual_row = 0
        for k in range(para_index):
            vs = self._visuals[k] if k < len(self._visuals) else [""]
            visual_row += max(1, len(vs))
        visual_row += row_in_para
        # 校正：_wrap_line 与 pre_wrapped 在恰好贴边时可能差一行
        if wrapped and row_in_para >= len(wrapped):
            row_in_para = len(wrapped) - 1
            visual_row = sum(max(1, len(self._visuals[k] if k < len(self._visuals) else [""])) for k in range(para_index)) + row_in_para
            cells = _display_width(prefix) - _display_width("".join(wrapped[:row_in_para]))
            cells = max(0, cells)
        return visual_row, cells

def _oneline(text: str, limit: int = 80) -> str:
    plain = _ANSI_RE.sub("", str(text or "")).replace("\n", " ")
    return plain if len(plain) <= limit else plain[:limit] + "…"

def _read_head(gitdir: Path) -> str:
    """读 <gitdir>/HEAD，返回分支名或短 hash；读不到返回空串"""
    try:
        head = gitdir / "HEAD"
        if not head.exists():
            return ""
        ref = head.read_text(encoding="utf-8", errors="replace").strip()
        if ref.startswith("ref:"):
            return ref.split("/")[-1] or ""
        return ref[:7] if ref else ""
    except OSError:
        return ""


def _git_branch() -> str:
    """从 cwd 向上找 .git 目录/文件，返回当前分支名；找不到仓库返回空串。

    .git 为文件时是 worktree/子模块（内容是 "gitdir: <路径>"），按该路径再找 HEAD。
    """
    for parent in [Path.cwd(), *Path.cwd().parents]:
        dotgit = parent / ".git"
        if dotgit.is_dir():
            return _read_head(dotgit)
        if dotgit.is_file():
            try:
                line = dotgit.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return ""
            if line.startswith("gitdir:"):
                gitdir = line[len("gitdir:"):].strip()
                gitdir = Path(gitdir)
                if not gitdir.is_absolute():
                    gitdir = (parent / gitdir).resolve()
                return _read_head(gitdir)
            return ""
    return ""

def load_theme(name: str) -> Dict[str, Any]:
    """载入 data/theme/<name>.json；无效则忽略并回落默认"""
    result = {"name": name, "colors": dict(DEFAULT_COLORS), "tips_rotate_seconds": 5.0}
    path = THEME_DIR / f"{name}.json"
    if not path.exists():
        log.debug("主题文件不存在，使用默认配色: %s", name)
        return result
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.warn("主题文件载入失败，使用默认配色 %s: %s", name, e)
        return result
    if not isinstance(data, dict):
        log.warn("主题文件格式异常（非对象），使用默认配色: %s", name)
        return result
    colors = data.get("colors")
    if not isinstance(colors, dict):
        log.warn("主题缺少 colors 段，使用默认配色: %s", name)
        return result
    merged = dict(DEFAULT_COLORS)
    for key, value in colors.items():
        if key not in DEFAULT_COLORS:
            continue
        if isinstance(value, str):
            rgb = _hex_rgb(value)
            if rgb:
                merged[key] = rgb
    result["colors"] = merged
    result["name"] = data.get("name") or name
    try:
        result["tips_rotate_seconds"] = float(data.get("tips_rotate_seconds") or 5)
    except (TypeError, ValueError):
        result["tips_rotate_seconds"] = 5.0
    return result

def _logo_frames() -> List[List[str]]:
    """绿色渐变 BAW 字符图案，按行色相递进"""
    art = [
        r"██████╗  █████╗ ██╗    ██╗",
        r"██╔══██╗██╔══██╗██║    ██║",
        r"██████╔╝███████║██║ █╗ ██║",
        r"██╔══██╗██╔══██║██║███╗██║",
        r"██████╔╝██║  ██║╚███╔███╔╝",
        r"╚═════╝ ╚═╝  ╚═╝ ╚══╝╚══╝ ",
    ]
    greens = [(20, 80, 40), (30, 120, 60), (40, 160, 80), (60, 200, 100), (100, 230, 140), (160, 255, 180)]
    frames = []
    for shift in range(6):
        lines = []
        for i, row in enumerate(art):
            rgb = greens[(i + shift) % len(greens)]
            lines.append(_fg(rgb) + "  " + row + "\033[0m")
        frames.append(lines)
    return frames

class TreeNode:
    __slots__ = ("id", "label", "kind", "children", "default_expanded", "summary", "detail", "meta")

    def __init__(self, id, label, kind="text", children=None, default_expanded=True, summary="", detail="", meta=None):
        self.id = id
        self.label = safe_text(label)
        self.kind = kind
        self.children = children or []
        self.default_expanded = default_expanded
        self.summary = safe_text(summary)
        self.detail = safe_text(detail)
        self.meta = meta


class RenderMixin(UiState):
    """渲染器混入：会话树/分区布局/滚动条/选区/代码高亮等（由 TuiApp 继承）。"""

    # 由 TuiApp / SettingsPanelMixin 提供，此处声明仅供类型检查
    _set_scroll: Callable[..., Any]
    _compose_settings: Callable[..., Any]

    # ----- 颜色 -----
    def c(self, name: str) -> str:
        return self.C.get(name, "")

    def _rule(self, w: int) -> str:
        return self.c("line") + "─" * max(1, w) + self.RESET

    def load_theme(self, name: str) -> None:
        self.theme = load_theme(name)
        self.colors = self.theme["colors"]
        self.C = {k: _fg(v) for k, v in self.colors.items()}
        self.C_HL = _bg(self.colors["highlight_bg"]) + _fg(self.colors["ink"])
        log.debug("主题已应用: %s", self.theme.get("name") or name)
        # 配色已变：会话树行缓存失效（缓存 key 不含主题，否则残留旧配色直到内容变化）
        self._tree_rows_key = None
        self._tree_sig = None
        self.keys["tip_interval"] = self.theme.get("tips_rotate_seconds", 5)

    def _md_palette(self, base: str) -> dict:
        """Markdown 渲染调色板；base 为角色正文色"""
        return {
            "base": base,
            "accent": self.c("accent"),
            "dim": self.c("dim"),
            "bold": "\033[1m" + self.c("md_bold"),
            "italic": self.c("md_italic"),
            "code": self.c("md_code"),
            "heading": "\033[1m" + self.c("md_heading"),
            "list": self.c("md_list"),
            "quote": self.c("md_quote"),
            "strike": self.c("md_strike"),
            "path": self.c("path"),
            "func": self.c("func"),
            "cmd": self.c("cmd"),
            "url": self.c("url"),
            "str": self.c("code_string"),
        }

    def _clamp_tree_scroll(self, total: int, tree_h: int) -> int:
        """按 follow_tail / tree_cursor 计算并夹紧会话树 scroll"""
        max_scroll = max(0, total - tree_h)
        if total <= tree_h:
            self.scroll = 0
            return 0
        if self._tree_follow_tail:
            self.scroll = max_scroll
        else:
            # 仅在会话树焦点下保证光标节点可见；输入焦点时不要把 scroll 拉回 tree_cursor
            if self.focus == "tree":
                self._ensure_cursor_visible(tree_h)
            self.scroll = max(0, min(self.scroll, max_scroll))
        return self.scroll

    def _ensure_cursor_visible(self, tree_h: int) -> None:
        """把树光标所在节点的标题行滚进视口。

        光标是节点号、scroll 是渲染行号，经 _node_spans 换算；
        仅在标题行不可见时最小滚动（节点高于视口时顶对齐，否则贴底露出标题），
        不强求整个节点入窗——避免与滚轮/翻页互相抢滚动位置。"""
        spans = self._node_spans
        if spans and 0 <= self.tree_cursor < len(spans):
            first, count = spans[self.tree_cursor]
            if first < self.scroll:
                self.scroll = first
            elif first >= self.scroll + tree_h:
                self.scroll = first if count >= tree_h else max(0, first + count - tree_h)
        else:
            # 行区间缺失（尚无渲染缓存）时按节点号近似兜底
            if self.tree_cursor < self.scroll:
                self.scroll = self.tree_cursor
            elif self.tree_cursor >= self.scroll + tree_h:
                self.scroll = self.tree_cursor - tree_h + 1

    def _node_at_row(self, row: int) -> int:
        """渲染行号 → 树节点号（经 _node_spans；越界夹到端点）"""
        spans = self._node_spans
        if not spans:
            return 0
        for i, (first, count) in enumerate(spans):
            if first <= row < first + count:
                return i
        return len(spans) - 1 if row >= 0 else 0

    def _has_conversation_content(self) -> bool:
        """会话区是否已有需要展示的内容（有则隐藏 Logo）"""
        for m in self.messages:
            role = m.get("role")
            mtype = m.get("type") or ""
            content = memory_mod.content_text(m.get("content")).strip()
            if not content:
                continue
            if role in ("user", "assistant", "tool"):
                return True
            if mtype in ("task", "plan", "refine", "diff", "code"):
                return True
            if role == "system" and mtype not in ("", None) and content:
                # 帮助/命令结果等也占用会话区
                return True
        if self.steps:
            return True
        plan = self.plan or {}
        if plan.get("content") or plan.get("title"):
            if plan.get("status") not in ("empty", "", None) or plan.get("content"):
                return True
        return False

    def _show_splash_logo(self) -> bool:
        """空会话区显示 Logo；界面开始展示其他文字时消失"""
        if os.environ.get("BAW_NO_LOGO") == "1":
            return False
        if not self.logo_enabled:
            return False
        return not self._has_conversation_content()

    def _compose_logo_body(self, w: int, height: int) -> List[str]:
        """在会话区居中绘制绿色渐变 BAW（就地渐变，非独立启动界面）"""
        frames = _logo_frames()
        idx = int(time.time() / 0.35) % len(frames)
        art = frames[idx]
        lines = [""] * max(0, height)
        if height <= 0:
            return lines
        top = max(0, height // 2 - len(art) // 2 - 1)
        for j, row in enumerate(art):
            if 0 <= top + j < height:
                indent = max(2, (w - _display_width(row)) // 2)
                lines[top + j] = " " * indent + row
        sub = "BAWCode"
        if top + len(art) < height:
            indent = max(2, (w - len(sub)) // 2)
            lines[top + len(art)] = " " * indent + self.c("dim") + sub + self.RESET
        return lines

    # ----- 树 -----
    def _build_tree(self) -> List[TreeNode]:
        roots = []
        timeline = [
            (f"archive:{archive_id}:{index}", item, True)
            for archive_id, index, item in self._tree_archive_messages
            if item.get("type") != "summary"
        ]
        timeline.extend(
            (f"msg:{index}", item, False)
            for index, item in enumerate(self.messages)
            if item.get("type") != "summary"
        )
        # 根节点标题取完整历史中的首次用户消息，避免被新一轮输入替换掉。
        first_user = ""
        for _, m, _ in timeline:
            first_content = memory_mod.content_text(m.get("content"))
            if m.get("role") == "user" and first_content.strip():
                first_user = first_content
                break
        if first_user:
            root_label = f"任务 · {_oneline(first_user, 40)}"
        else:
            root_label = f"任务 · {_oneline(self.task or '（新会话）', 40)}"
        task_node = TreeNode("task", root_label, "task", default_expanded=True)
        roots.append(task_node)
        roots.extend(getattr(self, "_ui_tree_snapshot", []))

        # 消息按对话轮次挂在树上：每条用户消息都是独立节点（不替换根标题）。
        # 计划/步骤不再用置顶/置底状态单节点：四件套工具消息与工作流快照消息自带
        # JSON 快照，在时间线位置增量渲染（冻结），旧节点不随状态原地突变
        current_turn: Optional[TreeNode] = None
        rendered_plan = False
        rendered_steps = False
        plan_state = self.plan or {}
        last_plan_event = next(
            (
                message_id
                for message_id, item, _ in reversed(timeline)
                if item.get("role") == "tool" and item.get("tool_name") in ("write_plan", "update_plan")
            ),
            None,
        )
        last_steps_event = next(
            (
                message_id
                for message_id, item, _ in reversed(timeline)
                if item.get("role") == "tool" and item.get("tool_name") == "generate_steps"
            ),
            None,
        )

        def _parent() -> TreeNode:
            return current_turn if current_turn is not None else task_node

        # 工具调用索引：结果消息不带参数，按 tool_call_id 关联到 tool_call 信封。
        # cmd_heads：execute_command/run_program 的简洁命令头（结果/信封节点显示）；
        # call_info：完整参数（命令/写入内容/编辑 old-new），供命令/写入/编辑类渲染正文
        cmd_heads: Dict[str, str] = {}
        call_info: Dict[str, dict] = {}
        for _, item, _ in timeline:
            if item.get("type") != "tool_call":
                continue
            for c in item.get("tool_calls") or []:
                if not isinstance(c, dict):
                    continue
                cid = str(c.get("id") or "")
                if not cid:
                    continue
                name = str(c.get("name") or "")
                args = c.get("arguments") or {}
                if not isinstance(args, dict):
                    args = {}
                call_info[cid] = {
                    "name": name,
                    "args": args,
                    "desc": _oneline(str(c.get("description") or "").strip(), 120),
                }
                head = ""
                if name == "execute_command":
                    head = _command_head(memory_mod.content_text(args.get("command")))
                elif name == "run_program":
                    rest = " ".join(str(a) for a in (args.get("args") or [])[:2])
                    head = _command_head((str(args.get("program") or "") + " " + rest).strip())
                if head:
                    cmd_heads[cid] = head

        # 最新一轮起点：最后一条用户消息之后的消息属于「本轮」，工具节点据此自动展开
        turn_start = max(
            (i for i, (_, item, _) in enumerate(timeline) if item.get("role") == "user"),
            default=-1,
        )
        for index, (message_id, item, archived) in enumerate(timeline):
            role = item.get("role")
            node_id = message_id
            call_node_id = f"call:{message_id.split(':', 1)[1]}" if message_id.startswith("msg:") else f"{message_id}:call"
            content = memory_mod.content_text(item.get("content"))
            n_imgs = memory_mod.count_image_parts(item.get("content"))
            image_note = f" 🖼×{n_imgs}" if n_imgs else ""
            msg_type = item.get("type") or ""
            tool_name = item.get("tool_name") or ""
            is_latest = index > turn_start and not archived
            pending_extra: List[TreeNode] = []  # type=plan 快照等附加节点（排在 node 之后）
            if role == "user":
                # 正文写入节点 label 折行展示；超 3 行默认收起，树内手动展开
                node = TreeNode(
                    message_id,
                    f"用户 · {content}",
                    "user",
                    default_expanded=False,
                    detail="",
                )
                task_node.children.append(node)
                current_turn = node
                continue
            if role == "tool" or msg_type == "tool":
                # 计划四件套：结果消息自带 JSON 快照 → 冻结的时间线节点（计划/步骤/步骤更新）
                node = self._plan_step_node(node_id, tool_name, content, item)
                if node is not None:
                    if node.kind == "plan":
                        rendered_plan = True
                    elif node.kind == "steps":
                        rendered_steps = True
                elif message_id == last_plan_event and (
                    plan_state.get("status") not in ("empty", "", None)
                    or plan_state.get("content")
                    or plan_state.get("title")
                ):
                    pending_extra.append(self._plan_node_from(f"fallback:plan:{message_id}", plan_state))
                    rendered_plan = True
                elif message_id == last_steps_event and self.steps:
                    pending_extra.append(self._steps_node_from(f"fallback:steps:{message_id}", self.steps))
                    rendered_steps = True
                else:
                    failed = tool_failure_hint(content)
                    icon = _GLYPH_FAIL if failed else _GLYPH_OK
                    cid = str(item.get("tool_call_id") or "")
                    info = call_info.get(cid)
                    # 命令/写入/编辑类：附元数据，展开时按类型渲染（命令+输出 / 高亮全文 / 高亮 diff）
                    meta = None
                    if info is not None:
                        meta = self._tool_display_meta(
                            str(info.get("name") or tool_name), info.get("args") or {}, content, failed
                        )
                    if meta is None:
                        meta = {"tool_kind": "result", "output": content}
                    if item.get("persist_path"):
                        meta["persist_path"] = str(item["persist_path"])
                    tool_call = str((info or {}).get("name") or tool_name)
                    args = (info or {}).get("args") or {}
                    command = str(meta.get("command") or "") if meta else ""
                    if tool_call == "execute_command":
                        command = str(args.get("command") or "")
                    elif tool_call == "run_program":
                        command = " ".join(
                            [str(args.get("program") or ""), *(str(a) for a in args.get("args") or [])]
                        ).strip()
                    compact_tool = self._is_compact_tool(tool_call, command)
                    is_git = tool_call in _TOOL_CMD and bool(re.match(r"^\s*git(?:\s|$)", command))
                    summary = self._tool_compact_summary(tool_call, args, content, failed) if compact_tool else ""
                    desc = _oneline(str(item.get("description") or ""), 80)
                    if meta is not None:
                        base = tool_name or tool_call or "tool"
                        if meta.get("tool_kind") == "cmd":
                            label = f"⚙ 执行命令 {icon} · {cmd_heads.get(cid) or base}"
                        else:
                            path = str(meta.get("path") or "")
                            label = f"⚙ {base} {path} {icon}" if path else f"⚙ {base} {icon}"
                        if is_git:
                            label = f"⚙ git {icon}"
                        if desc:
                            label = f"{label} · {desc}"
                        node = TreeNode(
                            message_id,
                            label,
                            "tool",
                            default_expanded=False if (compact_tool or meta.get("persist_path")) else is_latest,
                            summary=summary,
                            detail="",
                            meta=meta,
                        )
                    else:
                        result_text = content.strip()
                        display = tool_name or "tool"
                        label = f"⚙ {display} {icon}{image_note}"
                        if desc:
                            label = f"{label} · {desc}"
                        if not compact_tool and result_text:
                            label = f"{label} · {result_text}"
                        node = TreeNode(
                            message_id,
                            label,
                            "tool",
                            default_expanded=False if compact_tool else is_latest,
                            summary=summary,
                            detail="",
                        )
            elif msg_type == "system_prompt":
                files = item.get("files") or []
                label = "注入系统提示词"
                if files:
                    label += " · " + ", ".join(str(x) for x in files)
                node = TreeNode(
                    message_id,
                    f"⚙ {label}",
                    "system_prompt",
                    default_expanded=False,
                    detail="",
                )
            elif msg_type == "workflow_node":
                # 工作流节点标记（run_workflow 在每个节点执行前落库）：
                # 该轮用户消息下按时间线显示节点推进，最后一条即当前节点
                nid = str(item.get("node_id") or "")
                ntype = str(item.get("node_type") or "")
                label = f"⚙ 节点 · {content.strip()}"
                if nid and nid != ntype:
                    label += f" · {nid}"
                node = TreeNode(
                    message_id,
                    label,
                    "workflow_node",
                    default_expanded=False,
                    detail="",
                )
            elif msg_type == "tool_call":
                # 已完成思考：落库 thinking 字段固定折叠为一行，排在本轮正文/工具节点之前
                think = self._thinking_node(message_id, item)
                if think is not None:
                    _parent().children.append(think)
                names = []
                for c in item.get("tool_calls") or []:
                    if isinstance(c, dict):
                        cid = str(c.get("id") or "")
                        c_name = str(c.get("name") or "")
                        c_desc = _oneline(str(c.get("description") or ""), 60)
                        # execute_command/run_program 优先显示命令头
                        names.append(cmd_heads.get(cid) or (f"{c_name} · {c_desc}" if c_desc else c_name))
                text = content.strip()
                if text:
                    _parent().children.append(
                        TreeNode(
                            node_id,
                            f"◆ · {text}",
                            "assistant",
                            default_expanded=True,
                            detail="",
                        )
                    )
                node = TreeNode(
                    call_node_id,
                    f"⚙ {','.join(names) if names else '工具调用'}",
                    "tool",
                    default_expanded=False,
                    detail="",
                )
            elif msg_type == "subagent":
                # 子代理记录节点：收起=一行状态，展开=完整工作上下文（trace 逐条子节点）；
                # 子节点 id 用 subagent_id 派生（稳定，规避 /resume 后 msg index 漂移）
                sid = str(item.get("subagent_id") or "?")
                label = (
                    f"子代理 #{sid} · {item.get('subagent_role') or '?'}"
                    f" · {subagent_mod.status_label(str(item.get('status') or ''))}"
                )
                node = TreeNode(
                    f"sub:{sid}",
                    label,
                    "subagent",
                    default_expanded=False,
                    summary=_oneline(item.get("task") or "", 40),
                )
                trace_msgs = item.get("trace")
                if not trace_msgs and item.get("record_path"):
                    # trace 不内嵌会话文件（体积/序列化开销）：展开时按记录指针惰性读盘，
                    # 读回后写回 item 缓存，同节点只读一次；文件缺失降级为空轨迹
                    try:
                        rdata = json.loads(Path(str(item["record_path"])).read_text(encoding="utf-8"))
                        trace_msgs = rdata.get("messages") or []
                    except (OSError, ValueError) as exc:
                        log.debug("子代理轨迹读盘失败 #%s: %r", sid, exc)
                        trace_msgs = []
                    item["trace"] = trace_msgs
                for i, tm in enumerate(trace_msgs or []):
                    if not isinstance(tm, dict):
                        continue
                    t_role = tm.get("role")
                    t_content = memory_mod.content_text(tm.get("content"))
                    # trace 正文同样可能是模型给用户的说明：strip 后拆分渲染，
                    # 与主对话 tool_call 分支同规则（避免折叠藏正文 / 悬空分隔符）
                    t_text = t_content.strip()
                    if t_role == "assistant" and tm.get("tool_calls"):
                        names = ",".join(
                            str(c.get("name") or "") for c in tm["tool_calls"] if isinstance(c, dict)
                        )
                        if t_text:
                            node.children.append(
                                TreeNode(f"sub:{sid}:{i}", f"◆ · {t_text}", "assistant")
                            )
                        child = TreeNode(
                            f"sub:{sid}:{i}:call" if t_text else f"sub:{sid}:{i}",
                            f"⚙ {names or 'assistant'}",
                            "tool",
                            default_expanded=False,
                        )
                    elif t_role == "tool" or tm.get("type") == "tool":
                        icon = _GLYPH_FAIL if tool_failure_hint(t_content) else _GLYPH_OK
                        label = f"⚙ {tm.get('tool_name') or 'tool'} {icon}"
                        t_desc = _oneline(str(tm.get("description") or ""), 60)
                        if t_desc:
                            label = f"{label} · {t_desc}"
                        if t_text:
                            label = f"{label} · {t_text}"
                        child = TreeNode(
                            f"sub:{sid}:{i}", label, "tool", default_expanded=False
                        )
                    elif t_role == "assistant":
                        if not t_text:
                            continue  # 空正文条目不产出悬空消息行
                        child = TreeNode(f"sub:{sid}:{i}", f"◆ · {t_text}", "assistant")
                    else:
                        if not t_text:
                            continue
                        child = TreeNode(
                            f"sub:{sid}:{i}", f"指令 · {t_text}", "user", default_expanded=False
                        )
                    node.children.append(child)
            elif role == "assistant":
                # 已完成思考（无工具调用的最终回复）：固定一行摘要，排在回复节点之前
                think = self._thinking_node(message_id, item)
                if think is not None:
                    _parent().children.append(think)
                # 完整回复写入 label，由 _tree_rows 折行；LLM 输出不限行数、无折叠指示
                # 不建子节点、不开独立详情区
                node = TreeNode(
                    node_id,
                    f"Agent · {content}",
                    "assistant",
                    default_expanded=True,
                    detail="",
                )
                if msg_type == "plan":
                    # 工作流 plan 节点收尾快照（_exec_plan 附带最终版 plan/steps JSON）：
                    # 计划/步骤节点随消息落位、排在文本节点之后（经 pending_extra）
                    for extra in self._snapshot_nodes(message_id, item):
                        pending_extra.append(extra)
                        if extra.kind == "plan":
                            rendered_plan = True
                        elif extra.kind == "steps":
                            rendered_steps = True
            elif msg_type == "help":
                # 帮助/命令反馈：≤3 行直接可见，更长默认收起、树内手动展开
                node = TreeNode(
                    message_id,
                    "帮助",
                    "help",
                    default_expanded=len(content.splitlines()) <= 3,
                    detail=content,
                )
                for i, line in enumerate(content.splitlines()):
                    # 不预截断：长行（如含密钥链接）由 _tree_rows 按实时宽度折行展示
                    node.children.append(TreeNode(f"{message_id}:{i}", line, "help_line"))
            else:
                node = TreeNode(
                    message_id,
                    f"系统 · {content}",
                    "system",
                    default_expanded=False,
                    detail="",
                )
            if node is not None:
                _parent().children.append(node)
            for extra in pending_extra:
                if extra is not None:
                    _parent().children.append(extra)

        # 旧会话没有计划快照时，将当前状态锚定到最近一轮而非任务根尾部。
        fallback_parent = current_turn or task_node
        plan = self.plan or {}
        if not rendered_plan and (
            plan.get("status") not in ("empty", "", None) or plan.get("content") or plan.get("title")
        ):
            fallback_parent.children.append(self._plan_node_from("fallback:plan", plan))
        if not rendered_steps and self.steps:
            fallback_parent.children.append(self._steps_node_from("fallback:steps", self.steps))

        # 流式树尾直播（纯 UI 状态，不在 session.messages 里）：思考过程折叠为尾部窗口，正文全文折行
        streaming = self.streaming_msg if isinstance(self.streaming_msg, dict) else None
        if streaming is not None:
            thinking = str(streaming.get("thinking") or "")
            content = str(streaming.get("content") or "")
            if thinking:
                # 默认折叠=尾部滚动窗随流滚动；手动展开显示完整思考
                _parent().children.append(
                    TreeNode("stream:thinking", thinking, "stream_thinking", default_expanded=False, detail="")
                )
            if content:
                _parent().children.append(
                    TreeNode("stream:content", content, "stream_content", default_expanded=True, detail="")
                )
        # 子代理直播：每个在跑的子代理一个节点（纯 UI 状态不进消息；快照迭代防并发增删竞争）
        slots = self.subagent_stream if isinstance(self.subagent_stream, dict) else None
        for key, live in list((slots or {}).items()):
            if not isinstance(live, dict):
                continue
            text = str(live.get("text") or "")
            tail = [ln for ln in text.splitlines() if ln.strip()][-3:]
            label = f"子代理 #{live.get('id') or key or '?'} · {live.get('role') or ''} · {live.get('phase') or ''}"
            if tail:
                label += "\n" + "\n".join(tail)
            live_node = TreeNode(f"subagent:live:{key}", label, "subagent_live", default_expanded=True)
            for i, tline in enumerate(live.get("tools") or []):
                live_node.children.append(TreeNode(f"subagent:live:{key}:t{i}", str(tline), "tool"))
            _parent().children.append(live_node)
        return roots

    def _plan_node_from(self, id_base: str, data: dict) -> TreeNode:
        """计划快照 dict → 节点（kind plan + plan_line 子行）；id_base 须全局唯一"""
        status = str(data.get("status") or "")
        title = str(data.get("title") or "")
        body = str(data.get("content") or "")
        node = TreeNode(
            id_base,
            f"计划 [{status or 'empty'}] {title}",
            "plan",
            default_expanded=(not self.busy) and status in ("draft", "confirmed", "executing", "running"),
            summary=_oneline(body, 40),
            detail=body,
        )
        if node.detail:
            # 计划不限行数：全部子行展示，不截断
            for i, line in enumerate(_wrap(node.detail, 50)):
                node.children.append(TreeNode(f"{id_base}:p{i}", line, "plan_line"))
        return node

    def _steps_node_from(self, id_base: str, steps: List[dict]) -> TreeNode:
        """步骤清单快照 list → 节点（kind steps + step 子节点，done 折叠沿用 collapse_done）"""
        done = sum(1 for s in steps if isinstance(s, dict) and s.get("status") == "done")
        node = TreeNode(id_base, f"步骤 {done}/{len(steps)}", "steps", default_expanded=not self.busy)
        for step in steps:
            st = str(step.get("status") or "pending")
            icon = _STATUS_ICON.get(st, "○")
            detail = str(step.get("detail") or "")
            expanded = (not self.collapse_done) or st in ("running", "pending")
            child = TreeNode(
                f"{id_base}:s{step.get('id')}",
                f"{icon} {step.get('id')}. {step.get('title')} [{st}]",
                "step",
                default_expanded=expanded,
                summary=_oneline(detail, 30),
                detail=detail,
            )
            if detail:
                child.children.append(TreeNode(f"{id_base}:s{step.get('id')}:d", _oneline(detail, 50), "step_detail"))
            node.children.append(child)
        return node

    def _thinking_node(self, message_id: str, item: dict) -> Optional[TreeNode]:
        """已完成思考 → 摘要节点：收起为一行摘要，展开显示完整思考内容"""
        thinking = str(item.get("thinking") or "").strip()
        if not thinking:
            return None
        summary = next((ln.strip() for ln in thinking.splitlines() if ln.strip()), thinking)
        return TreeNode(
            f"think:{message_id}",
            f"思考 · {_oneline(summary, 60)}",
            "thinking",
            default_expanded=False,
            detail=thinking,
        )

    @staticmethod
    def _is_compact_tool(name: str, command: str = "") -> bool:
        return name in ("search", "read", "glob") or (
            name in _TOOL_CMD and bool(re.match(r"^\s*git(?:\s|$)", command))
        )

    @staticmethod
    def _tool_compact_summary(name: str, args: dict, content: str, failed: bool) -> str:
        if name == "search":
            match = re.search(r"找到\s+(\d+)\s+处匹配（(\d+)\s+个文件）", content)
            if match:
                file_count = int(match.group(2))
                return f"搜索了 1 个模式，读取了 {file_count} 个文件"
            if "未找到匹配" in content:
                return "搜索了 1 个模式，读取了 0 个文件"
            return "搜索了 1 个模式"
        if name == "glob":
            pattern = str(args.get("pattern") or "")
            match = re.search(r"找到\s+(\d+)\s+个文件", content)
            if match:
                return f"匹配 {match.group(1)} 个文件 · {pattern}"
            if "未找到匹配文件" in content:
                return f"匹配 0 个文件 · {pattern}"
            return f"glob · {pattern}" if pattern else "glob"
        if name == "read":
            path = str(args.get("file_path") or "")
            range_match = re.search(r"第\s*(\d+)\s*[-–]\s*(\d+)\s*行\s*/\s*共\s*(\d+)\s*行", content)
            if not range_match:
                range_match = re.search(r"已截断：共\s*(\d+)\s*行，本次显示第\s*(\d+)\s*[-–]\s*(\d+)\s*行", content)
                if range_match:
                    total, start, end = range_match.groups()
                    return f"读取 {path} · 第 {start}-{end} 行 / 共 {total} 行"
            if range_match:
                start, end, total = range_match.groups()
                return f"读取 {path} · 第 {start}-{end} 行 / 共 {total} 行"
            if "空文件" in content:
                return f"读取 {path} · 空文件"
            return f"读取 {path}" if path else "读取文件"
        if name in _TOOL_CMD:
            command = str(args.get("command") or "") if name == "execute_command" else ""
            if name == "run_program":
                command = " ".join([str(args.get("program") or ""), *(str(a) for a in args.get("args") or [])]).strip()
            cmd = _command_head(command, 48) or "git"
            state = "失败" if failed else "完成"
            return f"{cmd} · {state}"
        return ""

    def _tool_display_meta(self, name: str, args: dict, content: str, failed: bool) -> Optional[dict]:
        """命令/写入/编辑类工具 → 展开正文元数据；读取类或结构缺失返回 None（保持概要）

        写入/编辑失败时返回 None，回落显示结果正文（避免展示未生效的内容/diff）。"""
        if name in _TOOL_CMD:
            if name == "execute_command":
                command = memory_mod.content_text(args.get("command"))
            else:  # run_program
                prog = str(args.get("program") or "")
                extra = " ".join(str(a) for a in (args.get("args") or []))
                command = (prog + " " + extra).strip()
            return {"tool_kind": "cmd", "command": command, "output": content}
        if name in _TOOL_WRITE and not failed:
            body = args.get("content")
            return {
                "tool_kind": "write",
                "path": str(args.get("file_path") or ""),
                "content": body if isinstance(body, str) else str(body or ""),
            }
        if name in _TOOL_EDIT and not failed:
            items: List[Tuple[str, str]] = [(str(args.get("old_str") or ""), str(args.get("new_str") or ""))]
            return {
                "tool_kind": "edit",
                "path": str(args.get("file_path") or ""),
                "items": items,
            }
        return None

    def _plan_step_node(self, message_id: str, tool_name: str, content: str, item: dict) -> Optional[TreeNode]:
        """计划四件套工具结果 → 时间线节点（冻结快照）。"""
        if tool_name not in ("write_plan", "update_plan", "generate_steps", "update_step_status"):
            return None
        data = item.get("timeline_snapshot")
        if data is None:
            try:
                data = json.loads(content)
            except (json.JSONDecodeError, ValueError):
                data = None
        if data is None and item.get("persist_path"):
            session = getattr(self, "_tree_session", None)
            if session is not None:
                data = toolstore_mod.read_persisted_content(
                    session.config,
                    session.project_id,
                    session.session_id,
                    str(item["persist_path"]),
                )
                try:
                    data = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    data = None
        if tool_name in ("write_plan", "update_plan") and isinstance(data, dict):
            return self._plan_node_from(message_id, data)
        if tool_name == "generate_steps" and isinstance(data, list) and all(isinstance(step, dict) for step in data):
            return self._steps_node_from(message_id, data)
        if tool_name == "update_step_status" and isinstance(data, dict):
            st = str(data.get("status") or "")
            icon = _STATUS_ICON.get(st, "○")
            note = str(data.get("detail") or "") or str(data.get("title") or "")
            label = f"{icon} 步骤 {data.get('id')} → {st or '?'}"
            if note:
                label += f" · {_oneline(note, 60)}"
            return TreeNode(message_id, label, "step_update", default_expanded=True, detail="")
        return None

    def _snapshot_nodes(self, message_id: str, item: dict) -> List[TreeNode]:
        """type=plan 消息的计划快照 extras → 时间线节点"""
        out: List[TreeNode] = []
        raw_plan = item.get("plan_snapshot")
        if raw_plan:
            try:
                data = json.loads(raw_plan)
            except (json.JSONDecodeError, ValueError):
                data = None
            if isinstance(data, dict):
                out.append(self._plan_node_from(f"{message_id}:plan", data))
        raw_steps = item.get("steps_snapshot")
        if raw_steps:
            try:
                data = json.loads(raw_steps)
            except (json.JSONDecodeError, ValueError):
                data = None
            if isinstance(data, list):
                out.append(self._steps_node_from(f"{message_id}:steps", data))
        return out

    def _mcp_line(self) -> str:
        """MCP 状态摘要（进程级常驻，core/mcp.py 后台线程维护；无配置时为空串）：
        追加在底部状态栏状态文本之后，格式 mcp(在线/配置-可用工具/工具总数)"""
        return mcp_mod.status_line()

    def _tree_signature(self) -> tuple:
        """会话内容签名：命中则复用 _build_tree 结果，避免每帧全量重建（流式增长亦靠它失效）"""
        msgs = self.messages
        plan = self.plan or {}
        streaming = self.streaming_msg if isinstance(self.streaming_msg, dict) else None
        slots = self.subagent_stream if isinstance(self.subagent_stream, dict) else {}
        # 并发子代理：全部槽计入签名，任一槽状态变化都触发树重建
        live_sig = tuple(
            sorted(
                (
                    str(key),
                    str((slot or {}).get("phase") or ""),
                    len(str((slot or {}).get("text") or "")),
                    len((slot or {}).get("tools") or []),
                )
                for key, slot in list(slots.items())
                if isinstance(slot, dict)
            )
        )
        payload = {"app": self}
        try:
            ui_nodes = hooks_mod.collect_hook("ui_tree_nodes", payload)
        except Exception:
            ui_nodes = []
        def _valid_tree_node(node: TreeNode) -> Optional[TreeNode]:
            if not isinstance(node, TreeNode):
                return None
            node.children = [
                child
                for child in (node.children or [])
                if isinstance(child, TreeNode)
            ]
            for child in node.children:
                _valid_tree_node(child)
            return node

        self._ui_tree_snapshot = []
        for result in ui_nodes:
            items = result if isinstance(result, (list, tuple)) else [result]
            for item in items:
                node = _valid_tree_node(item)
                if node is not None:
                    self._ui_tree_snapshot.append(node)
        def _node_sig(nodes):
            return tuple(
                (node.id, node.label, node.kind, node.summary, node.detail, _node_sig(node.children))
                for node in nodes
            )
        return (
            _node_sig(self._ui_tree_snapshot),
            self._tree_generation,
            len(msgs),
            self._tree_archive_signature,
            self.task or "",
            len(self.steps),
            plan.get("status") or "",
            len(plan.get("content") or ""),
            self.collapse_done,
            len(streaming.get("thinking") or "") if streaming else -1,
            len(streaming.get("content") or "") if streaming else -1,
            live_sig,
        )

    def _flatten_tree(self) -> List[Tuple[TreeNode, int, bool, str]]:
        sig = self._tree_signature()
        if self._tree_sig != sig or self._tree_nodes is None:
            self._tree_nodes = self._build_tree()
            self._tree_sig = sig
        flat = []

        def walk(nodes, depth, guide):
            # guide：树引导线前缀，每级祖先占 2 列（"│ " 该祖先还有后继兄弟 / "  " 已是末位）
            for i, node in enumerate(nodes):
                last = i == len(nodes) - 1
                if node.id in self.expanded:
                    expanded = True
                elif f"!{node.id}" in self.expanded:
                    expanded = False
                else:
                    expanded = node.default_expanded
                flat.append((node, depth, expanded, guide))
                # 折叠类消息节点（user 等）收起的只是正文溢出行，
                # 其子节点（本回合的 Agent 回复/流式直播）始终展示
                if node.children and (expanded or node.kind in _TREE_FOLD_KINDS):
                    child_guide = (guide + ("  " if last else "│ ")) if depth >= 1 else ""
                    walk(node.children, depth + 1, child_guide)

        walk(self._tree_nodes, 0, "")
        self._flat_nodes = flat
        return flat

    def toggle_fold(self, index: int) -> None:
        if not self._flat_nodes:
            return
        index = max(0, min(index, len(self._flat_nodes) - 1))
        node, _, expanded, _ = self._flat_nodes[index]
        if expanded:
            self.expanded.discard(node.id)
            self.expanded.add(f"!{node.id}")
        else:
            self.expanded.discard(f"!{node.id}")
            self.expanded.add(node.id)
        # 帮助/计划/步骤等子节点型节点展开会改变 flat 布局（消息类子树恒 walk 不变）：
        # 重新展平并把光标钉回被切换的节点，保证“再按一次”仍作用于同一节点
        flat = self._flatten_tree()
        for i, (n, _, _, _) in enumerate(flat):
            if n.id == node.id:
                self.tree_cursor = i
                break

    def _title_with_status(self, title: str, base_c: str) -> str:
        """工具标题内 ✓/× 着色：其余片段保持 base_c，返回 ANSI（配 _clip_keep_ansi 用）"""
        out: List[str] = []
        buf: List[str] = []
        for ch in title:
            if ch == _GLYPH_OK or ch == _GLYPH_FAIL:
                if buf:
                    out.append(base_c + "".join(buf))
                    buf = []
                col = self.c("ok") if ch == _GLYPH_OK else self.c("err")
                out.append(col + ch + self.RESET)
            else:
                buf.append(ch)
        if buf:
            out.append(base_c + "".join(buf))
        return "".join(out)

    def _tree_rows(self, width: int) -> List[str]:
        # 树行缓存：按键路径（partial 重绘）不重建行字符串，只做窗口切片。
        # key 必须用「当前实时签名」——不能用 self._tree_sig（它只在
        # _flatten_tree 重建后才更新，会导致消息已增加仍命中旧树缓存）。
        sig = self._tree_signature()
        key = (
            width,
            sig,
            self.collapse_done,
            tuple(sorted(self.expanded)),
            self.focus,
            self.tree_cursor,
        )
        if self._tree_rows_key == key and self._tree_rows_cache is not None:
            return self._tree_rows_cache
        flat = self._flatten_tree()
        if not flat:
            self._node_spans = []
            self._frame_links = {}
            return [self.c("dim") + _clip("  —", width) + self.RESET]
        hl = self.tree_cursor if self.focus == "tree" else -1
        rows, spans = self._rows_for_flat(flat, width, hl)
        self._node_spans = spans
        self._tree_rows_key = key
        self._tree_rows_cache = rows
        return rows

    def _rows_for_flat(
        self,
        flat: List[Tuple[TreeNode, int, bool, str]],
        width: int,
        hl: int = -1,
        force_open: bool = False,
    ) -> Tuple[List[str], List[Tuple[int, int]]]:
        """展平节点 → 渲染行与每节点行区间；hl 为高亮节点序号，-1 不高亮

        force_open=True（inline 全局/工具展开）时把节点视为用户手动展开，回读外置全文。"""
        # 双色分层：角色徽标=饱和色加粗，正文=角色色向 ink 混合的浅色变体
        user_text = _fg(_mix(self.colors["user_msg"], self.colors["ink"], 0.45))
        agent_text = _fg(_mix(self.colors["agent"], self.colors["ink"], 0.50))
        subagent_text = _fg(_mix(self.colors["subagent"], self.colors["ink"], 0.40))
        colors = {
            "task": "\033[1m" + self.c("accent"),
            "plan": "\033[1m" + self.c("warn"),
            "plan_line": self.c("dim"),
            "steps": "\033[1m" + self.c("warn"),
            "step": self.c("ink"),
            "step_detail": self.c("dim"),
            "tool": self.c("tool"),
            "assistant": self.c("agent"),
            "user": self.c("user_msg"),
            "help": self.c("title"),
            "help_line": self.c("dim"),
            "system": self.c("dim"),
            "system_prompt": self.c("tool"),
            "text": self.c("dim"),
            "thinking": self.c("thinking"),
            "stream_thinking": self.c("thinking"),
            "stream_content": agent_text,
            "subagent": "\033[1m" + self.c("subagent"),
            "subagent_live": subagent_text,
            "mcp": self.c("mcp"),
            "step_update": self.c("tool"),
        }
        guide_c = self.c("tree_guide")
        sep_c = self.c("dim")
        # 角色徽标 → 浅色正文 的双色节点
        content_of = {"user": user_text, "assistant": agent_text}
        rows = []
        # 消息类节点：正文在 label 内直接折行展示（同色连续），不另开详情区
        inline_kinds = {"assistant", "user", "system", "tool", "system_prompt"}
        # markdown 链接命中表随树行重建整帧刷新（Ctrl+单击用）
        self._frame_links = {}
        def _marker(has: bool, is_expanded: bool) -> str:
            return "▾" if has and is_expanded else ("▸" if has else "·")

        spans: List[Tuple[int, int]] = []
        for abs_i, (node, _depth, expanded, guide) in enumerate(flat):
            span_start = len(rows)
            has = bool(node.children)
            if node.detail and node.kind not in inline_kinds:
                has = True
            label = node.label or ""
            color = colors.get(node.kind, self.c("ink"))
            foldable = node.kind in _TREE_FOLD_KINDS
            if foldable:
                # 折叠只作用于正文溢出行（子节点照常展示），marker 仅反映正文是否超限
                has = False
            gw = _display_width(guide)
            gseg = (guide_c + guide + self.RESET) if guide else ""
            indent = guide
            cont_prefix = guide + "  "
            if node.kind == "tool":
                meta = node.meta
                if meta and meta.get("tool_kind") in ("cmd", "write", "edit"):
                    # 命令/写入/编辑类：标题行 + 展开正文（命令+折叠输出 / 高亮全文 / 高亮 diff）
                    title_part = f"{_marker(True, expanded)} {label}"
                    if abs_i == hl:
                        rows.append(self.C_HL + _pad(f"{indent}{title_part}", width) + self.RESET)
                    else:
                        rows.append(
                            gseg
                            + _clip_keep_ansi(
                                self._title_with_status(title_part, self.c("tool_title")),
                                max(1, width - gw),
                            )
                        )
                    if expanded:
                        # 命令/写入/编辑类：展开时回读外置完整输出，绝不截断
                        if (force_open or node.id in self.expanded) and meta.get("persist_path"):
                            session = getattr(self, "_tree_session", None)
                            persisted = toolstore_mod.read_persisted_content(
                                getattr(session, "config", None),
                                getattr(session, "project_id", ""),
                                getattr(session, "session_id", ""),
                                str(meta["persist_path"]),
                            )
                            if persisted:
                                meta = dict(meta)
                                meta["output"] = persisted
                        rows.extend(self._tool_detail_rows(meta, gseg, width, gw))
                    spans.append((span_start, len(rows) - span_start))
                    continue
                # 工具调用（含工具轮）：标题青色（14babc）+ 内容纯白，同一物理行双色。
                # 折叠仅显示标题行（✓/× 状态在标题内），完整输出展开后查看
                title, sep, inline_output = label.partition(" · ")
                probe_title = f"{indent}· {title}"
                budget = max(8, width - _display_width(probe_title) - _display_width(" · "))
                # 正文来源优先级：meta 输出 → label 行内摘要；
                # 展开后回读外置完整文件（手动展开，或 inline 全局展开）
                content_text = str(meta.get("output") or "") if meta is not None else ""
                if not content_text and sep:
                    content_text = inline_output
                manual_open = force_open or node.id in self.expanded
                if manual_open and expanded and meta and meta.get("persist_path"):
                    session = getattr(self, "_tree_session", None)
                    persisted = toolstore_mod.read_persisted_content(
                        getattr(session, "config", None),
                        getattr(session, "project_id", ""),
                        getattr(session, "session_id", ""),
                        str(meta["persist_path"]),
                    )
                    if persisted:
                        content_text = persisted
                has_output = bool(content_text) or bool(meta and meta.get("persist_path"))
                wrapped = _wrap(content_text, budget) if (has_output and expanded) else []
                if foldable and not expanded and has_output:
                    has = True  # 折叠时 marker 提示有可展开内容
                title_part = f"{_marker(has, expanded)} {title}"
                title_w = gw + _display_width(title_part)
                title_ansi = self._title_with_status(title_part, self.c("tool_title"))
                if has_output and expanded:
                    # 非指定工具输出：展开后全量展示（外置结果优先回读完整正文）
                    first = wrapped[0] if wrapped else ""
                    rest = wrapped[1:]
                    row = (gseg + _clip_keep_ansi(title_ansi, max(1, width - gw))
                           + self.c("tool_content") + _clip(" · " + first, max(8, width - title_w - 3)) + self.RESET)
                    if abs_i == hl:
                        rows.append(self.C_HL + _pad(f"{indent}{title_part} · {first}", width) + self.RESET)
                    else:
                        rows.append(row)
                    for wline in rest:
                        rows.append(gseg + self.c("tool_content") + _clip("  " + wline, max(1, width - gw)) + self.RESET)
                else:
                    if abs_i == hl:
                        rows.append(self.C_HL + _pad(f"{indent}{title_part}", width) + self.RESET)
                    else:
                        rows.append(gseg + _clip_keep_ansi(title_ansi, max(1, width - gw)))
                spans.append((span_start, len(rows) - span_start))
                continue
            if node.kind == "stream_thinking":
                # 思考过程（流式进行中）：独立节点，头部 + 折叠时尾部滚动窗 / 展开时全文
                head_text = f"{_marker(True, expanded)} 思考"
                if abs_i == hl:
                    rows.append(self.C_HL + _pad(_clip(f"{indent}{head_text}", width), width) + self.RESET)
                else:
                    rows.append(gseg + color + _clip(head_text, max(1, width - gw)) + self.RESET)
                win = _wrap(label, max(8, width - gw - 2))
                for wline in (win if expanded else win[-_STREAM_THINKING_LINES:]):
                    rows.append(gseg + color + _clip("  " + wline, max(1, width - gw)) + self.RESET)
                spans.append((span_start, len(rows) - span_start))
                continue
            if node.kind == "thinking":
                # 已完成思考：默认收起为一行摘要，展开显示完整思考内容折行
                has = bool(node.detail)
                marker = _marker(has, expanded)
                if abs_i == hl:
                    rows.append(self.C_HL + _pad(_clip(f"{indent}{marker} {label}", width), width) + self.RESET)
                else:
                    rows.append(gseg + color + _clip(f"{marker} {label}", max(1, width - gw)) + self.RESET)
                if expanded and node.detail:
                    for dline in _wrap(str(node.detail), max(10, width - gw - 2)):
                        rows.append(gseg + self.c("dim") + _clip("  " + dline, max(1, width - gw)) + self.RESET)
                spans.append((span_start, len(rows) - span_start))
                continue
            # 消息类正文：全文折行；可折叠节点收起时最多 3 行，超出以指示行提示手动展开
            # 用户/Agent 消息双色：徽标（饱和加粗）+ 正文（浅色变体）；其余节点单色
            badge = ""
            body_text = label
            if node.kind in content_of:
                b, sep, body = label.partition(" · ")
                if sep:
                    badge, body_text = b, body
            content_c = content_of.get(node.kind, color)
            badge_plain = f"{badge} · " if badge else ""
            budget = max(8, width - gw - 2 - _display_width(badge_plain))
            is_md = node.kind in _MD_KINDS
            md_links: List[Tuple[int, int, int, str]] = []
            if is_md:
                vis = _md_render(body_text, self._md_palette(content_c), budget, links=md_links)
            else:
                vis = _wrap(body_text, budget)
            total_rows = len(vis)
            truncated = foldable and not expanded and total_rows > _TREE_INLINE_CAP
            if foldable and total_rows > _TREE_INLINE_CAP:
                has = True
            marker = _marker(has, expanded)
            first_prefix = f"{indent}{marker} "
            if truncated:
                vis = vis[:_TREE_INLINE_CAP]
            piece_no = 0
            for wline in vis:
                row_idx = len(rows)
                if abs_i == hl and piece_no == 0:
                    raw = first_prefix + badge_plain + wline
                    rows.append(self.C_HL + _pad(_ANSI_RE.sub("", raw), width) + self.RESET)
                elif piece_no == 0:
                    seg = gseg + color + marker + " " + self.RESET
                    if badge:
                        seg += "\033[1m" + color + badge + self.RESET + sep_c + " · " + self.RESET
                    seg += _clip_keep_ansi(wline, budget) if is_md else content_c + _clip(wline, budget) + self.RESET
                    if not expanded and node.summary:
                        seg += sep_c + _clip(
                            f" · {node.summary}",
                            max(0, width - gw - 2 - _display_width(badge_plain) - _display_width(wline)),
                        ) + self.RESET
                    rows.append(seg)
                else:
                    if is_md:
                        rows.append(gseg + _clip_keep_ansi("  " + wline, max(1, width - gw)) + self.RESET)
                    else:
                        rows.append(gseg + content_c + _clip("  " + wline, max(1, width - gw)) + self.RESET)
                piece_no += 1
                # 链接命中区登记（Ctrl+单击打开）：按首行/续行各自前缀宽折算，越出裁剪宽度的丢弃
                if is_md and md_links:
                    cont_limit = max(1, width - gw) - 2
                    for li, a, b, u in md_links:
                        if li != piece_no - 1:
                            continue
                        if piece_no == 1:
                            pw = gw + 2 + _display_width(badge_plain)
                            if a < budget:
                                self._frame_links.setdefault(row_idx, []).append(
                                    (pw + a, pw + min(b, budget), u))
                        elif a < cont_limit:
                            self._frame_links.setdefault(row_idx, []).append(
                                (gw + 2 + a, gw + 2 + min(b, cont_limit), u))
            if truncated:
                hint = f"… (+{total_rows - _TREE_INLINE_CAP} 行)"
                rows.append(gseg + self.c("dim") + _clip("  " + hint, max(1, width - gw)) + self.RESET)
            # 计划/帮助等仍可能有 detail：仅在无子节点时追加（消息类 inline 已含全文）
            if expanded and node.detail and not node.children and node.kind not in inline_kinds:
                for dline in _wrap(str(node.detail), max(10, width - gw - 2))[:8]:
                    rows.append(gseg + self.c("dim") + _clip("  " + dline, max(1, width - gw)) + self.RESET)
            spans.append((span_start, len(rows) - span_start))
        return rows, spans

    def _tool_detail_rows(self, meta: dict, gseg: str, width: int, gw: int) -> List[str]:
        """工具节点展开正文：命令（命令 + 折叠输出）/ 写入（行号 + 仅关键词高亮全文）/ 编辑（行号 + 仅关键词高亮 diff）

        gseg 为树引导线前缀，gw 为其显示宽度；正文再缩进 2 列。"""
        kind = meta.get("tool_kind")
        body_w = max(1, width - gw)
        ind = "  "
        out: List[str] = []
        if kind == "cmd":
            # $ 提示符用 cmd_prompt 色，命令文本用 tool_content 色，视觉分层更清晰
            command = str(meta.get("command") or "")
            prompt_c = self.c("cmd_prompt")
            for k, ln in enumerate(_wrap(command, max(1, body_w - 2)) or [""]):
                prefix = f"{prompt_c}${self.RESET} " if k == 0 else "  "
                out.append(gseg + self.c("tool_content") + _clip(ind + prefix + ln, body_w) + self.RESET)
            out_lines = str(meta.get("output") or "").strip().splitlines()
            for ln in out_lines:
                for ln_piece in _wrap(ln, body_w - len(ind) - 2):
                    out.append(gseg + self.c("dim") + _clip(ind + "│ " + ln_piece, body_w) + self.RESET)
        elif kind == "write":
            path = str(meta.get("path") or "")
            code = str(meta.get("content") or "")
            base_fg = self.c("tool_content")
            if not code:
                out.append(gseg + self.c("dim") + _clip(ind + "（空内容）", body_w) + self.RESET)
            else:
                rows = _hl_rows_wrapped(path, code, max(1, body_w - len(ind)), self.c("accent"), base_fg, self.c("dim"), self.c("code_string"))
                for row in rows:
                    out.append(gseg + base_fg + ind + row + self.RESET)
        elif kind == "edit":
            path = str(meta.get("path") or "")
            items = meta.get("items") or []
            multi = len(items) > 1
            base_fg = self.c("tool_content")
            maxno = 1
            for old, new in items:
                maxno = max(maxno, len(str(old).splitlines()) or 1, len(str(new).splitlines()) or 1)
            num_w = len(str(maxno))
            lead_w = num_w + 5  # "NN │ + "
            pad = " " * lead_w
            code_w = max(1, body_w - len(ind) - lead_w)
            # diff 行背景色：主题可配置（diff_add_bg / diff_del_bg），回落默认常量
            add_bg = _bg(self.colors.get("diff_add_bg", _DIFF_ADD_BG))
            del_bg = _bg(self.colors.get("diff_del_bg", _DIFF_DEL_BG))
            for gi, (old, new) in enumerate(items):
                if multi:
                    out.append(gseg + self.c("dim") + _clip(ind + f"—— 第 {gi + 1} 处 ——", body_w) + self.RESET)
                for marker, lineno, pieces in _diff_wrapped(path, str(old), str(new), code_w, self.c("accent"), base_fg, self.c("dim"), self.c("code_string")):
                    if marker == "+":
                        mcol, bg = self.c("ok"), add_bg
                    elif marker == "-":
                        mcol, bg = self.c("err"), del_bg
                    else:
                        mcol, bg = self.c("dim"), ""
                    for k, piece in enumerate(pieces):
                        if k == 0:
                            lead = f"{str(lineno).rjust(num_w)} {self.c('dim')}│{base_fg} {mcol}{marker}{self.RESET} "
                        else:
                            lead = pad
                        out.append(gseg + base_fg + ind + lead + bg + piece + self.RESET)
        return out

    def _rotating_tip(self) -> str:
        interval = float(self.keys.get("tip_interval") or 5)
        return TIPS[int(time.time() // interval) % len(TIPS)]

    def _turn_tokens(self) -> int:
        """本轮输出 token（本地分词累计）：已完成轮次即时累加，流式增量按 2 秒节流刷新"""
        meter = getattr(self, "token_meter", None)
        total = int(getattr(meter, "turn_output_tokens", 0) or 0) if meter is not None else 0
        msg = getattr(self, "streaming_msg", None)
        if not isinstance(msg, dict):
            self._turn_tok_cache = None
            return total
        now = time.monotonic()
        cache = getattr(self, "_turn_tok_cache", None)
        if cache is not None and now - cache[0] < _TURN_TOKENS_REFRESH:
            return total + cache[1]
        text = str(msg.get("content") or "") + str(msg.get("thinking") or "")
        counter = getattr(meter, "count_text", None)
        counted: Any = counter(text) if (callable(counter) and text) else 0
        streamed = int(counted)
        self._turn_tok_cache = (now, streamed)
        return total + streamed

    def _turn_status_suffix(self) -> str:
        """回合进行中的提示后缀：用时 · 本轮 token · 按键提示；空闲返回空串"""
        if not getattr(self, "busy", False):
            return ""
        start = float(getattr(self, "turn_start_time", 0.0) or 0.0)
        if start <= 0:
            return ""
        return (
            f" ({_fmt_elapsed(time.monotonic() - start)}"
            f" · ↑ {_fmt_tokens(self._turn_tokens())} tokens · esc to cancel/enter to send)"
        )

    def _compose_todo(self, w: int) -> List[str]:
        """todo 清单：本轮进行中且未全部完成时固定在输入框上方显示，逐行状态着色"""
        steps = self.steps or []
        if not getattr(self, "busy", False) or not steps:
            return []
        if all(str(s.get("status") or "") == "done" for s in steps):
            return []
        status_c = {
            "done": self.c("ok"),
            "running": self.c("warn"),
            "failed": self.c("err"),
            "pending": self.c("dim"),
        }
        done = sum(1 for s in steps if str(s.get("status") or "") == "done")
        out = [self.c("warn") + _pad(_clip(f" 待办 {done}/{len(steps)}", w), w) + self.RESET]
        running = next((s for s in steps if str(s.get("status") or "") == "running"), None)
        upcoming = next((s for s in steps if str(s.get("status") or "pending") == "pending"), None)
        for step in (running, upcoming if upcoming is not running else None):
            if step is None:
                continue
            st = str(step.get("status") or "pending")
            icon = _STATUS_ICON.get(st, "○")
            col = status_c.get(st, self.c("dim"))
            line = f" {icon} {step.get('id')}. {step.get('title') or ''}"
            out.append(col + _pad(_clip(line, w), w) + self.RESET)
        remaining = sum(1 for s in steps if str(s.get("status") or "pending") == "pending")
        if remaining > (1 if upcoming is not None else 0):
            out.append(self.c("dim") + _pad(_clip(f" … 还有 {remaining - 1} 待办", w), w) + self.RESET)
        return out

    def _compose_plain(self, width: int, height: int) -> List[str]:
        w = max(40, width)
        h = max(20, height)
        if self.settings_mode:
            return self._compose_settings(w, h)
        if self.sessions_mode:
            return self._compose_sessions(w, h)

        footer, input_zone_h = self._compose_footer(w, h)
        tree_h = max(4, h - 1 - len(footer))
        self._row_meta["tree_h"] = tree_h
        tree_focus = self.focus == "tree"

        # 协作模式（/bee）激活：面板组接管会话区。非会话树面板整体替换为编排界面；
        # 会话树面板走原始渲染但在顶部插入一行面板标签提示当前位置与可切换页
        bee_active = getattr(self, "_bee_view_active", None) is not None and self._bee_view_active()
        on_chat = bee_active and getattr(self, "_bee_on_chat_page", lambda: True)()
        if bee_active and not on_chat:
            return self._compose_bee(w, h, tree_h, footer)

        lines = []
        # 会话
        if on_chat:
            # 协作会话树面板：标题行替换为面板标签行（①会话高亮，其余页签提示可切换）
            try:
                from core import bee as bee_mod

                session = getattr(self, "_tree_session", None) or getattr(self, "session", None)
                snapshot = (bee_mod.snapshot_for_ui(session) or {}) if session is not None else {}
                lines.append(self._bee_view_instance().compose_header_only(w, snapshot))
            except Exception:
                lines.append(self.c("title") + "会话" + self.RESET)
        else:
            lines.append(self.C_HL + _pad(_clip(" 会话", w), w) + self.RESET if tree_focus else self.c("title") + "会话" + self.RESET)
        # 空会话：Logo 占位会话区；有内容后切回树
        if self._show_splash_logo():
            body = self._compose_logo_body(w, tree_h)
            self._row_meta["scrollbar_on"] = 0
            self._frame_links = {}  # 无树行：清残留命中表，防 Ctrl+单击按旧行列误开
        else:
            # 右侧固定预留 1 列滚动条（内容不足一屏时该列留空，宽度稳定不跳变）
            rows = self._tree_rows(w - 1)
            total = len(rows)
            # 内容超出可视区时：默认贴底显示最新会话；用户上滚后取消跟随
            self._clamp_tree_scroll(total, tree_h)
            visible = rows[self.scroll : self.scroll + tree_h]
            body = list(visible) + [""] * (tree_h - len(visible))
            body = body[:tree_h]
            sel = self._selection_range()
            if sel is not None:
                r0, c0, r1, c1 = sel
                body = [
                    self._apply_row_selection(
                        ln,
                        c0 if self.scroll + i == r0 else 0,
                        c1 if self.scroll + i == r1 else w - 2,
                        w - 1,
                    )
                    if r0 <= self.scroll + i <= r1
                    else ln
                    for i, ln in enumerate(body)
                ]
            if total > tree_h:
                thumb_h, thumb_top = _scrollbar_geometry(total, tree_h, self.scroll)
                # 几何快照：鼠标拖拽事件按此换算（每帧刷新）
                meta = self._row_meta
                meta["scrollbar_on"] = 1
                meta["scrollbar_x"] = w - 1
                meta["body_top"] = 1
                meta["scroll_total"] = total
                meta["thumb_h"] = thumb_h
                meta["thumb_top"] = thumb_top
                body = self._with_scrollbar(body, total, tree_h, w - 1)
            else:
                self._row_meta["scrollbar_on"] = 0
        lines.extend(body)
        lines.extend(footer)

        if len(lines) > h:
            lines = lines[: h - 1] + lines[-1:]
        while len(lines) < h:
            lines.append(" ")
        # 记录输入框/状态行号：输入框占 [input_start, input_start + input_h)，
        # 鼠标右键按该区间判定粘贴（ui._on_mouse）
        input_start = None
        # 从后往前找「→项目」信息行，其上为分隔线 + 输入框
        for i, ln in enumerate(lines):
            plain = _ANSI_RE.sub("", ln)
            if plain.startswith("→"):
                self._row_meta["info"] = i
                self._row_meta["status"] = min(h - 1, i + 3)
                self._row_meta["tip"] = min(h - 1, i + 1)
                input_start = max(0, i - input_zone_h - 1)
                break
        if input_start is None:
            input_start = max(0, h - input_zone_h - 5)
        self._row_meta["input_start"] = input_start
        self._row_meta["input_h"] = input_zone_h
        return lines[:h]

    def _compose_bee(self, w: int, h: int, tree_h: int, footer: List[str]) -> List[str]:
        """协作区构图：标题行 + BeeView 分页主体 + footer。渲染侧零锁——快照与直播槽
        均为只读拷贝（snapshot_for_ui 锁内深拷贝、subagent_stream 单写者槽）"""
        from core import bee as bee_mod

        lines: List[str] = []
        session = getattr(self, "_tree_session", None) or getattr(self, "session", None)
        snapshot = (bee_mod.snapshot_for_ui(session) or {}) if session is not None else {}
        streams = self.subagent_stream if isinstance(self.subagent_stream, dict) else {}
        try:
            body = self._bee_view_instance().compose(w, tree_h, snapshot, streams)
        except Exception as e:
            log.error("协作视图构图失败: %s", e)
            body = None
        if body is None:
            # 会话树面板走到这里属于调用方误判；保底渲染提示行避免整屏空白
            body = [self.c("dim") + "（会话树面板由主渲染路径绘制）" + self.RESET]
        # BeeView.compose 已含页头（①编排②信息板…标签行）并按 tree_h 补齐行数，
        # 此处直接拼接 footer，总行数对齐 h-1（末行留状态栏余量由 footer 自控）
        lines.extend(body[:tree_h])
        lines.extend(footer)
        if len(lines) > h:
            lines = lines[: h - 1] + lines[-1:]
        while len(lines) < h:
            lines.append(" ")
        # 输入框行号元数据照常回填（鼠标右键粘贴判定依赖）
        input_zone_h = self._row_meta.get("input_h", 1)
        input_start = max(0, h - input_zone_h - 5)
        for i, ln in enumerate(lines):
            plain = _ANSI_RE.sub("", ln)
            if plain.startswith("→"):
                self._row_meta["info"] = i
                input_start = max(0, i - input_zone_h - 1)
                break
        self._row_meta["input_start"] = input_start
        self._row_meta["scrollbar_on"] = 0
        return lines[:h]

    def _compose_footer(self, w: int, h: int) -> Tuple[List[str], int]:
        """会话区以下的底部区：阶段提示/todo/输入框或面板/信息行/小贴士/状态栏；全屏与 inline 共用"""
        raw = self.buffer.to_text()
        inner_w = max(10, w - _display_width(self._input_prompt) - 1)

        # 输入 wrap：逻辑行增量（Layout）
        if self._input_layout_width != inner_w:
            self._input_layout.set_width(inner_w)
            self._input_layout_width = inner_w
        self._input_layout.apply_edit(raw, self.cursor)
        wrapped = self._input_layout.visual_rows() or [""]
        text_h = min(3, max(1, len(wrapped)))
        cand_show = min(3, len(self.candidates)) if self.candidates else 0
        input_zone_h = min(6, text_h + cand_show)
        # 确认面板：取代输入框位置，行数更多时向上拓展（压缩会话区）
        # 确认/询问面板：取代输入框位置，行数更多时向上拓展（压缩会话区）
        if self.ask_mode:
            confirm_panel = self._compose_ask(w)
        elif self.confirm_mode:
            confirm_panel = self._compose_confirm(w)
        else:
            confirm_panel = None
        if confirm_panel is not None:
            input_zone_h = len(confirm_panel)

        bottom_rows = []
        for result in hooks_mod.collect_hook("ui_bottom_rows", {"app": self, "width": w}):
            items = result if isinstance(result, (list, tuple)) else [result]
            bottom_rows.extend(str(item) for item in items if item is not None)
        # todo 清单：本轮进行中且未全部完成时固定在输入框上方；对话框/确认面板期间隐藏
        todo_lines = self._compose_todo(w) if (confirm_panel is None and not self._dialog_active) else []
        phase_fixed = 1 + len(todo_lines)  # 树底阶段提示行 + todo 清单
        top_fixed = 1 + 1
        max_bottom_rows = max(0, h - top_fixed - 5 - input_zone_h - phase_fixed - 4)
        bottom_rows = bottom_rows[:max_bottom_rows]
        tree_focus = self.focus == "tree"
        mode_label = policy.MODE_LABELS.get(self.mode, self.mode)

        lines = []
        # 树底阶段提示（用户规格）：用户消息发出后常驻显示，直至本轮 Agent 结束；
        # 各阶段共用转轮+轮换机制，仅文案池不同（base 匹配 _PHASE_POOLS，后缀保留）；
        # 确认面板/对话框（confirm/ask/choose/line）期间隐藏，空行占位
        hint = (self.phase_hint or "").strip()
        suffix = self._turn_status_suffix()
        if (hint or suffix) and not self.confirm_mode and not self._dialog_active:
            body = ""
            if hint:
                frame = _SPINNER_FRAMES[int(time.time() * 12) % len(_SPINNER_FRAMES)]
                base, sep, detail = hint.partition(" · ")
                pool = _PHASE_POOLS.get(base)
                if pool:
                    slot = int(time.time() // _HINT_ROTATE_SECONDS) % len(pool)
                    text = pool[slot] + (f" · {detail}" if sep and detail else "")
                else:
                    text = hint
                body = f" {frame} {text}"
            # 用时/token 附加文案接在轮换文案之后（同一行），不再落到输入框下方。
            # 整体预算：body/suffix 配额之和须严格 < w——分段各自裁剪时两段配额
            # 都可能用满 w 而使拼接超宽，inline 下超宽折行会让 live_h 记账失真
            # （erase 漏行、spinner 残行滚进 scrollback）
            if suffix:
                # suffix 先裁到 w-1（留 1 列防贴边折行），body 再按剩余宽度裁；
                # 两段拼接严格 < w，不依赖调用方预留余量
                suffix_clip = _clip(suffix, max(1, w - 1))
                body_clip = _clip(body, max(0, w - _display_width(suffix_clip) - 1))
                seg = self.c("warn") + body_clip + self.c("dim") + suffix_clip
            else:
                seg = self.c("warn") + _clip(body, max(1, w - 1))
            lines.append(_pad(_clip_keep_ansi(seg, w), w) + self.RESET)
        else:
            lines.append("")
        lines.extend(todo_lines)
        lines.append(self._rule(w))

        # 输入区
        cursor_row, before_last_w = self._input_layout.cursor_visual(raw, self.cursor)
        # 物理光标列（可视行内）：前缀宽 + 光标所在可视行文本宽；IME 组合窗跟随此位置
        self._cursor_col = _display_width(self._input_prompt) + before_last_w
        self._cursor_rel_row = cursor_row - self.input_scroll
        if cursor_row < self.input_scroll:
            self.input_scroll = cursor_row
        if cursor_row >= self.input_scroll + text_h:
            self.input_scroll = cursor_row - text_h + 1
        self.input_scroll = max(0, min(self.input_scroll, max(0, len(wrapped) - text_h)))
        vis = wrapped[self.input_scroll : self.input_scroll + text_h]
        input_rows = []
        accent = self.c("accent") if self.focus == "input" else self.c("dim")
        # 输入框：显示缓冲与光标（确认面板模式下跳过，行位由面板取代）
        # 光标用反显渲染：聚焦时反转光标所在字符前景/背景（行尾反显空格），不再插入 ▌
        rv_on, rv_off = "\x1b[7m", "\x1b[27m"
        focused = self.focus == "input"
        if confirm_panel is None and not raw.strip():
            caret = f"{rv_on} {rv_off}" if focused else " "
            input_rows.append(
                f"{accent}>{self.RESET} {caret}{self.c('dim')}{_clip('输入消息或 / 命令 · Enter 提交 · Tab 补全', inner_w)}{self.RESET}"
            )
        elif confirm_panel is None:
            ink = self.c("ink")
            for i, part in enumerate(vis):
                abs_row = self.input_scroll + i
                prefix = self._input_prompt if abs_row == 0 else " " * _display_width(self._input_prompt)
                head = f"{accent}{prefix}{self.RESET}{ink}"
                if focused and abs_row == cursor_row:
                    # 反显光标下的字符（行尾反显空格）；split_at_cells 不拆宽字符
                    left, right = split_at_cells(part, before_last_w)
                    cur_ch, right = (right or " ")[0], (right or " ")[1:]
                    tail_w = max(0, inner_w - _display_width(left) - _char_width(cur_ch))
                    input_rows.append(f"{head}{left}{rv_on}{cur_ch}{rv_off}{ink}{_clip(right, tail_w)}{self.RESET}")
                else:
                    input_rows.append(f"{head}{_clip(part, inner_w)}{self.RESET}")
        if cand_show and confirm_panel is None:
            if self.candidate_index < self.cand_scroll:
                self.cand_scroll = self.candidate_index
            if self.candidate_index >= self.cand_scroll + cand_show:
                self.cand_scroll = self.candidate_index - cand_show + 1
            self.cand_scroll = max(0, min(self.cand_scroll, max(0, len(self.candidates) - cand_show)))
            for offset in range(cand_show):
                idx = self.cand_scroll + offset
                if idx >= len(self.candidates):
                    break
                cand = self.candidates[idx]
                label = _clip(f"  {cand.get('name','')}  {cand.get('hint','')}", w)
                if idx == self.candidate_index:
                    input_rows.append(self.C_HL + _pad(label, w) + self.RESET)
                else:
                    input_rows.append(self.c("ok") + label + self.RESET)
        while len(input_rows) < input_zone_h:
            input_rows.append(" ")
        if confirm_panel is not None:
            # 面板行取代输入框行位（高度已在 tree_h 计算中向上拓展）
            lines.extend(confirm_panel)
        else:
            lines.extend(input_rows[:input_zone_h])
        lines.append(self._rule(w))

        # 底部：项目 · git · 模型 · 模式 · MCP（同一行；分段配色，模式按语义着色）
        mode_c = {
            policy.MODE_AUTO: self.c("ok"),
            policy.MODE_EDIT: self.c("warn"),
            policy.MODE_CONFIRM: self.c("accent"),
            policy.MODE_FULL: self.c("err"),
        }.get(self.mode, self.c("accent"))
        git_seg = (
            self.c("dim") + f" · git:({self.git_branch}) · " + self.RESET
            if self.git_branch
            else self.c("dim") + " · 无git · " + self.RESET
        )
        info = (
            self.c("accent") + f"→{self.project_name}" + self.RESET
            + git_seg
            + self.c("ink") + self.model_name + self.RESET
            + self.c("dim") + " · " + self.RESET
            + mode_c + mode_label + self.RESET
        )
        lines.append(_clip_keep_ansi(info, w))
        # 用时/token 后缀已上移到阶段提示行（输入框上方），此处只留轮换小贴士
        lines.append(self.c("dim") + _clip(self._rotating_tip(), w) + self.RESET)
        lines.append(self._rule(w))

        # 状态栏：token / 余额；mcp 段直接追加在状态文本之后（不固定贴行尾）
        focus_tag = "会话" if tree_focus else "输入"
        token_txt = self.token_meter.status_text()
        # 插件依赖后台安装时优先展示进度（含转轮/耗时，逐帧刷新）
        progress = deps_mod.progress_text()
        lead = progress or self.status or "就绪"
        status = f" {lead} · {focus_tag} · {len(self.messages)}msg · {token_txt} "
        mcp_seg = self._mcp_line()
        if mcp_seg:
            left = _clip(status, max(0, w - _display_width(mcp_seg)))
            lines.append(
                self.c("dim") + left + self.RESET
                + self.c("mcp") + mcp_seg + self.RESET
            )
        else:
            lines.append(self.c("dim") + _pad(_clip(status, w), w) + self.RESET)
        for row in bottom_rows:
            lines.append(_clip_keep_ansi(row, w))
        return lines, input_zone_h

    def render(self, *args, **kwargs) -> None:
        inline = getattr(self, "_inline", None)
        if inline is not None and getattr(self, "_entered", False):
            inline.render()
        else:
            self._render_fullscreen()

    def _render_fullscreen(self) -> None:
        """整帧渲染：行级 diff 直写（替代 rich Live 整帧重写）。

        _compose_plain 产出带 ANSI 的行字符串（复用全部现有着色/裁剪/换行
        逻辑），与上帧按行比对，仅重写变化行——rich Live 的 LiveRender 无
        diff 每帧真实写整帧，输入/流式期整帧擦写是闪烁根因。
        """
        w, h = _term_size()
        lines = self._compose_plain(w, h)
        if len(lines) < h:
            lines = list(lines) + [""] * (h - len(lines))
        lines = lines[:h]
        last = self._last_lines
        if last is None or len(last) != h or self._last_w != w:
            # 首帧/尺寸变化：清屏后整帧重写（低频事件，resize 缩小时残留行必须清）
            parts = [f"\033[2J\033[H"] + [f"\033[{i + 1};1H\033[2K{_clip_keep_ansi(l, w)}" for i, l in enumerate(lines)]
        else:
            parts = [f"\033[{i + 1};1H\033[2K{_clip_keep_ansi(l, w)}"
                     for i, (o, l) in enumerate(zip(last, lines)) if o != l]
        if parts:
            sys.stdout.write("".join(parts))
            sys.stdout.flush()
        self._last_lines = lines
        self._last_w = w

    def _selection_range(self) -> Optional[Tuple[int, int, int, int]]:
        """归一化选区 (r0, c0, r1, c1)：文档行号 + 单元格，两端含端点；失效返回 None

        失效比对用帧内已算好的 _tree_sig（_tree_rows 每帧先于叠加更新，且缓存
        命中时与当前签名等值），避免每帧重算 _tree_signature。"""
        if self._sel_anchor is None or self._sel_focus is None:
            return None
        if self._tree_sig is not None and self._sel_sig != self._tree_sig:
            self._sel_anchor = self._sel_focus = None
            self._sel_edge = 0
            return None
        (r0, c0), (r1, c1) = self._sel_anchor, self._sel_focus
        if (r1, c1) < (r0, c0):
            r0, c0, r1, c1 = r1, c1, r0, c0
        return r0, c0, r1, c1

    def _selection_tick(self) -> None:
        """拖拽选区顶/底缘的帧级自动滚动：motion 事件只在鼠标移动时到达，
        鼠标停在边缘时由帧循环持续滚（每帧 2 行 @20fps ≈ 40 行/秒）。"""
        if not self._sel_dragging or not self._sel_edge or self._sel_anchor is None:
            return
        self._set_scroll(self.scroll + 2 * self._sel_edge)
        last = max(0, len(self._tree_rows_cache or []) - 1)
        tree_h = int(self._row_meta.get("tree_h") or 4)
        if self._sel_edge < 0:
            row = self.scroll
        else:
            row = min(self.scroll + tree_h - 1, last)
        cell = self._sel_focus[1] if self._sel_focus else 0
        self._sel_focus = (row, cell)

    @staticmethod
    def _cell_to_col(plain: str, cell: int, end: bool = False) -> int:
        """显示单元格 → 字符下标（宽字符跨界按包含处理）。

        end=False 取覆盖 cell 的首个字符；end=True 取其后（右边界含端）。"""
        used = 0
        for i, ch in enumerate(plain):
            w = _char_width(ch)
            if used + w > cell:
                return i + 1 if end else i
            used += w
        return len(plain)

    def _apply_row_selection(self, row: str, c0: int, c1: int, width: int) -> str:
        """带 ANSI 行上叠加选区背景：[c0, c1] 单元格（含端点）。行先补齐到 width。

        分段发射：仅在「进入/离开选区、SGR 变化」的边界发射一次 SGR（选中段
        = cur+底色，未选中段 = cur），而非逐字符重放——拖拽时每帧多出上万字节
        转义序列会拉爆 rich 的整帧重写，表现为闪烁。"""
        sel_bg = _bg(self.colors["selection_bg"])
        padded = _pad(row, width)
        out = []
        cur = ""  # 自上个 RESET 起累积生效的 SGR
        emitting_sel = None  # 上个可见字符是否处于选区（None=尚未发射可见字符）
        used = 0
        i = 0
        while i < len(padded):
            ch = padded[i]
            m = _ANSI_RE.match(padded, i)
            if m:
                seq = m.group(0)
                out.append(seq)
                if seq == "\033[0m":
                    cur = ""
                    emitting_sel = None  # RESET 后下个可见字符前需重新声明状态
                elif seq.endswith("m"):
                    cur += seq
                    if emitting_sel is True:
                        out.append(sel_bg)  # 新 SGR 落在选中段中段：底色重声明
                i = m.end()
                continue
            w = _char_width(ch)
            selected = used + w > c0 and used <= c1
            if selected != emitting_sel and (emitting_sel is not None or selected):
                # 状态切换：RESET 后重放完整 SGR（cur）。只重放 cur 不够——
                # 它通常只含 fg 分量，选区底色会残留到行尾（未选中尾段被误高亮）
                out.append("\033[0m" + cur + (sel_bg if selected else ""))
                emitting_sel = selected
            out.append(ch)
            used += w
            i += 1
        if cur or emitting_sel:
            out.append(self.RESET)  # 有未闭合状态才补；行已自带 RESET 则不重复
        return "".join(out)

    def _selection_text(self) -> Optional[str]:
        """选区纯文本：按单元格切首尾行，中间行取整行，去行尾填充空白"""
        rng = self._selection_range()
        if rng is None:
            return None
        r0, c0, r1, c1 = rng
        cache = self._tree_rows_cache or []
        lines = []
        for r in range(max(0, r0), min(r1, len(cache) - 1) + 1):
            plain = _ANSI_RE.sub("", cache[r])
            if r == r0 and r == r1:
                plain = plain[self._cell_to_col(plain, c0): self._cell_to_col(plain, c1, end=True)]
            elif r == r0:
                plain = plain[self._cell_to_col(plain, c0):]
            elif r == r1:
                plain = plain[: self._cell_to_col(plain, c1, end=True)]
            lines.append(plain.rstrip())
        return ("\n".join(lines)).strip("\n") or None

    def _copy_selection(self) -> None:
        text = self._selection_text()
        if not text:
            return
        if _copy_to_clipboard(text):
            self.status = f"已复制选区 {text.count(chr(10)) + 1} 行 · {len(text)} 字符"

    def _with_scrollbar(self, body: List[str], total: int, tree_h: int, width: int) -> List[str]:
        """会话区右侧 1 列滚动条：█ 滑块(accent) + │ 轨道(dim) + ▲▼ 端点(dim)。

        body 各行已按显示宽度 ≤ width；此处补齐到 width 再拼滚动条字符，
        合计恰好占满终端宽。"""
        thumb_h, thumb_top = _scrollbar_geometry(total, tree_h, self.scroll)
        accent, dim = self.c("accent"), self.c("dim")
        out: List[str] = []
        for i, row in enumerate(body):
            if i == 0 and self.scroll > 0:
                glyph, color = "▲", dim
            elif i == tree_h - 1 and self.scroll + tree_h < total:
                glyph, color = "▼", dim
            elif thumb_top <= i < thumb_top + thumb_h:
                glyph, color = "█", accent
            else:
                glyph, color = "│", dim
            out.append(_pad(row, width) + color + glyph + self.RESET)
        return out

    def _compose_confirm(self, w: int) -> List[str]:
        """确认面板内容：显示在输入框位置，行数多时向上拓展（压缩会话区）。"""
        tool = self.confirm_tool or {}
        name = str(tool.get("name") or "?")
        args = tool.get("arguments") or {}
        try:
            arg_line = json.dumps(args, ensure_ascii=False)
        except Exception:
            arg_line = str(args)
        rows: List[str] = []
        rows.append(self.c("warn") + self.RESET + self.c("accent") + _clip(f"工具确认: {name}", w - 4) + self.RESET)
        purpose = _oneline(str(tool.get("description") or ""), w - 6)
        if purpose:
            rows.append(self.c("dim") + _clip(f" 目的: {purpose}", w - 2) + self.RESET)
        if arg_line and arg_line != "{}":
            rows.append(self.c("dim") + " " + _clip(_oneline(arg_line, w - 3), w - 2) + self.RESET)
        if self.confirm_reason_mode:
            # 拒绝原因输入：块光标跟随文本
            text = self._confirm_buf.to_text()
            cur = max(0, min(self._confirm_buf.cursor, len(text)))
            left, right = text[:cur], text[cur:]
            prompt = " 拒绝原因> "
            inner = max(4, w - _display_width(prompt) - 3)
            left_c = _clip(left, inner)
            used = _display_width(left_c)
            right_c = _clip(right, max(0, inner - used))
            rows.append(
                f"{self.c('accent')}{prompt}{self.RESET}"
                f"{self.c('ink')}{left_c}{self.C_HL} {self.RESET}{right_c}{self.RESET}"
            )
            rows.append(self.c("dim") + _clip(" Enter 提交 · Esc 返回选项", w - 1) + self.RESET)
            return rows
        labels = (
            ("allow_once", "允许执行一次"),
            ("allow_always", "在本项目中始终允许该类指令"),
            ("reject", "拒绝"),
            ("reason", "拒绝并输入原因"),
        )
        idx = self.confirm_index % len(labels)
        for i, (_act, label) in enumerate(labels):
            line = f" {'❯' if i == idx else ' '} {label}"
            if i == idx:
                rows.append(self.C_HL + _pad(_clip(line, w - 1), w - 1) + self.RESET)
            else:
                rows.append(self.c("ink") + _clip(line, w - 1) + self.RESET)
        rows.append(self.c("dim") + _clip(" ↑↓ 选择 · Enter 确认 · Esc 拒绝", w - 1) + self.RESET)
        return rows

    def _compose_ask(self, w: int) -> List[str]:
        """询问用户面板内容：问题+选项（概述+描述）+末位自由输入+倒计时；
        multiline 模式（payload 带 multiline）问题折行渲染、输入态多行显示"""
        spec = self.ask_spec or {}
        options = list(spec.get("options") or [])
        rows: List[str] = []
        question = str(spec.get("question") or "")
        if self.ask_multiline:
            rows.append(self.c("accent") + self.RESET
                        + self.c("warn") + _clip("询问:", w - 6) + self.RESET)
            for qr in _wrap_width(question, w - 7, max_rows=6):
                rows.append("   " + self.c("warn") + _clip(qr, w - 6) + self.RESET)
        else:
            rows.append(
                self.c("accent") + self.RESET
                + self.c("warn") + _clip(f"询问: {question}", w - 6) + self.RESET
            )
        if self.ask_input_mode:
            text = self._ask_buf.to_text()
            cur = max(0, min(self._ask_buf.cursor, len(text)))
            prompt = " 输入> "
            inner = max(4, w - _display_width(prompt) - 3)
            if self.ask_multiline:
                lines = text.split("\n")
                line_no = text.count("\n", 0, cur)
                col = cur - (text.rfind("\n", 0, cur) + 1)
                window = 6
                start = max(0, line_no - (window - 1))
                shown = lines[start:][:window]
                if start > 0:
                    rows.append(self.c("dim") + _clip("   …", w - 6) + self.RESET)
                for i, ln in enumerate(shown):
                    abs_no = start + i
                    lead = prompt if i == 0 else " " * _display_width(prompt)
                    if abs_no == line_no:
                        left_c = _clip(ln[:col], inner)
                        right_c = _clip(ln[col:], max(0, inner - _display_width(left_c)))
                        rows.append(
                            f"{self.c('accent')}{lead}{self.RESET}"
                            f"{self.c('ink')}{left_c}{self.C_HL} {self.RESET}{right_c}{self.RESET}"
                        )
                    else:
                        rows.append(
                            f"{self.c('accent')}{lead}{self.RESET}"
                            f"{self.c('ink')}{_clip(ln, inner)}{self.RESET}"
                        )
            else:
                left, right = text[:cur], text[cur:]
                left_c = _clip(left, inner)
                used = _display_width(left_c)
                right_c = _clip(right, max(0, inner - used))
                rows.append(
                    f"{self.c('accent')}{prompt}{self.RESET}"
                    f"{self.c('ink')}{left_c}{self.C_HL} {self.RESET}{right_c}{self.RESET}"
                )
            esc_hint = "Esc 返回选项" if options else "Esc 跳过"
            hint = f" Enter 提交 · Ctrl+Enter 换行 · {esc_hint}" if self.ask_multiline else f" Enter 提交 · {esc_hint}"
            rows.append(self.c("dim") + _clip(hint, w - 1) + self.RESET)
            return rows
        for i, opt in enumerate(options):
            title = str(opt.get("title") or "")
            desc = str(opt.get("description") or "")
            line = f" {'❯' if i == self.ask_index else ' '} {i + 1}. {title}"
            if i == self.ask_index:
                rows.append(self.C_HL + _pad(_clip(line, w - 1), w - 1) + self.RESET)
            else:
                rows.append(self.c("ink") + _clip(line, w - 1) + self.RESET)
            if desc:
                dline = f"      {desc}"
                color = self.c("dim") if i != self.ask_index else self.c("ink")
                rows.append(color + _clip(dline, w - 1) + self.RESET)
        free_i = len(options)
        line = f" {'❯' if self.ask_index == free_i else ' '} ✎ 其他（自行输入意见）"
        if self.ask_index == free_i:
            rows.append(self.C_HL + _pad(_clip(line, w - 1), w - 1) + self.RESET)
        else:
            rows.append(self.c("ink") + _clip(line, w - 1) + self.RESET)
        hint = " ↑↓ 选择 · 数字快选 · 末项直输 · Enter 确认 · Esc 跳过"
        if self.ask_deadline is not None:
            rem = max(0, int(self.ask_deadline - time.monotonic()))
            hint += f" · ⏱ {rem // 60}:{rem % 60:02d} 后自动跳过"
        rows.append(self.c("dim") + _clip(hint, w - 1) + self.RESET)
        return rows

    def _compose_sessions(self, w: int, h: int) -> List[str]:
        """历史会话：列表选择；Enter 切换 / 新建，d 删除，Esc 取消"""
        items = self.sessions_items
        lines = []
        lines.append(self.c("title") + _pad(_clip(f" {self.project_name} · 历史会话", w), w) + self.RESET)
        lines.append(self.c("dim") + _clip(" ↑↓ 选择 · Enter 切换 · d 删除 · Esc 取消", w) + self.RESET)
        lines.append(self._rule(w))

        list_h = max(6, h - 7)
        if self.sessions_index < self._sessions_scroll:
            self._sessions_scroll = self.sessions_index
        if self.sessions_index >= self._sessions_scroll + list_h:
            self._sessions_scroll = self.sessions_index - list_h + 1
        self._sessions_scroll = max(0, min(self._sessions_scroll, max(0, len(items) - list_h)))

        body = []
        if not items:
            body.append(self.c("dim") + "  （暂无历史会话，对话后自动保存）" + self.RESET)
        else:
            visible = items[self._sessions_scroll : self._sessions_scroll + list_h]
            for offset, item in enumerate(visible):
                i = self._sessions_scroll + offset
                is_new = item.get("action") == "new"
                is_cur = item.get("id") == self._sessions_current_id
                if is_new:
                    text = _pad(_clip(item.get("title") or "＋ 新建会话", w - 4), w - 4)
                else:
                    title = (item.get("title") or "（无标题会话）") + (" *" if is_cur else "")
                    meta = f"{item.get('message_count', 0)}条 · {str(item.get('updated_at') or '')[:16].replace('T', ' ')}"
                    text = _clip(title, max(8, w - 6 - _display_width(meta)))
                    text += " " * max(1, w - 6 - _display_width(text) - _display_width(meta)) + meta
                    text = _pad(text, w - 4)
                prefix = f"▸ {text}" if i == self.sessions_index else f"  {text}"
                if i == self.sessions_index:
                    body.append(self.C_HL + _pad(prefix, w) + self.RESET)
                elif is_new:
                    body.append(self.c("accent") + prefix + self.RESET)
                else:
                    body.append(self.c("ink") + prefix + self.RESET)
        body.extend([""] * (list_h - len(body)))
        lines.extend(body[:list_h])
        lines.append(self._rule(w))
        if self.sessions_notice:
            lines.append(self.c("ok") + _clip(" " + self.sessions_notice, w) + self.RESET)
        else:
            cur = items[self.sessions_index] if 0 <= self.sessions_index < len(items) else {}
            hint = f" {cur.get('title', '')}" if cur else " （空）"
            if cur and cur.get("action") != "new":
                hint += f" · {cur.get('message_count', 0)}条消息 · {cur.get('updated_at', '')}"
            lines.append(self.c("dim") + _clip(hint, w) + self.RESET)
        lines.append(self._rule(w))
        lines.append(
            self.c("accent")
            + _pad(_clip(f"→{self.project_name} · {self.model_name} · {policy.MODE_LABELS.get(self.mode, self.mode)}", w), w)
            + self.RESET
        )
        while len(lines) < h:
            lines.append(" ")
        return lines[:h]
