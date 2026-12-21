# -*- coding: utf-8 -*-
"""协作模式（/bee）终端视图：分页式会话树/编排树/信息板/裁决单/节点详情。

独立模块、不侵入 RenderMixin 主流程：
- TuiApp 持有一个 BeeView 实例，协作激活期间 render() 在非会话树页用 compose() 顶替会话区构图，
  底部输入框/信息行/状态栏原样保留（输入语义不变，仍是与规划者 A 对话）
- 会话树面板是面板组的一员（首位），不是独立模式——PgUp/PgDn 在含会话树在内的所有面板间循环；
  要退出协作模式只能在会话树面板输入 /bee 命令，视图本身不提供"退出"键
- 每帧输入是 bee.snapshot_for_ui() 的纯 dict 快照 + subagent_stream 直播槽字典，
  本模块不持 bee 锁、不碰 BeeState
- 插件经 hooks.register_hook("bee_view_pages", fn) 追加页面：
  fn(ctx) 返回 {"title": str, "lines": List[str]}（ANSI 行，宽度自理）或 None；
  ctx = {"snapshot", "streams", "width", "height"}。PgUp/PgDn 循环自然覆盖插件页
"""
from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional, Tuple

from core import hooks as hooks_mod
from core.log import get_logger
from core.render import _clip, _pad, _display_width

log = get_logger("bee_view")

# 内建页序列：会话树/编排/信息板/裁决/详情；插件页追加其后
PAGE_CHAT = "chat"
PAGE_TREE = "tree"
PAGE_BOARD = "board"
PAGE_ESC = "escalations"
PAGE_DETAIL = "detail"
_BUILTIN_PAGES = (PAGE_CHAT, PAGE_TREE, PAGE_BOARD, PAGE_ESC, PAGE_DETAIL)
_PAGE_TITLES = {
    PAGE_CHAT: "①会话",
    PAGE_TREE: "②编排",
    PAGE_BOARD: "③信息板",
    PAGE_ESC: "④裁决",
    PAGE_DETAIL: "⑤详情",
}

_ROLE_ICON = {"planner": "◆", "coordinator": "◆", "worker": "●", "reviewer": "○"}
_ROLE_LABEL = {"planner": "规划", "coordinator": "指导", "worker": "工作", "reviewer": "验收"}

_STATUS_MARK = {
    "queued": ("·排队", "dim"),
    "running": ("◐运行", "accent"),
    "paused": ("❚❚暂停", "warn"),
    "done": ("✓完成", "ok"),
    "error": ("✗出错", "error"),
    "interrupted": ("⊘中断", "error"),
    "cancelled": ("⊘取消", "error"),
    "max_rounds": ("⊘限轮", "error"),
}
_ESC_OPEN = ("open", "awaiting_a", "user_answered")

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _spinner() -> str:
    return _SPINNER[int(time.monotonic() * 12) % len(_SPINNER)]


class BeeView:
    """协作视图的构图与按键解释器。状态仅限视图层（当前页/光标/滚动），
    协作事实一律来自快照。"""

    def __init__(self, app) -> None:
        self.app = app
        self.page = PAGE_CHAT
        # 编排树光标（按可见节点序）、详情页选中智能体 id
        self.cursor = 0
        self.selected_id: Optional[str] = None
        # 各页滚动偏移 {page: int}
        self.scroll: Dict[str, int] = {}
        # 翻页回调：宿主注入（inline 模式触发整史重印）
        self.on_page_flip: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------
    # 主题工具（宿主 app 配色；缺色时降级为空串，视图不依赖特定主题键）

    def _c(self, name: str) -> str:
        fn = getattr(self.app, "c", None)
        return fn(name) if callable(fn) else ""

    @property
    def _reset(self) -> str:
        return getattr(self.app, "RESET", "\033[0m")

    def _hl(self, text: str) -> str:
        bg = getattr(self.app, "C_HL", "")
        return f"{bg}{text}{self._reset}" if bg else text

    # ------------------------------------------------------------------
    # 页面循环与按键

    def _plugin_pages(self, width: int, height: int, snapshot: dict, streams: dict) -> List[Tuple[str, List[str]]]:
        """收集插件页面：(标题, 行数组)。单页异常不影响其他页与内建页"""
        ctx = {"snapshot": snapshot, "streams": streams, "width": width, "height": height}
        out: List[Tuple[str, List[str]]] = []
        results = hooks_mod.collect_hook("bee_view_pages", ctx) or []
        for res in results:
            if not isinstance(res, dict):
                continue
            title = str(res.get("title") or "").strip() or "插件页"
            lines = res.get("lines")
            if isinstance(lines, list):
                out.append((title, [str(ln) for ln in lines]))
        return out

    def page_count(self) -> int:
        return len(_BUILTIN_PAGES) + len(getattr(self, "_plugin_titles", []) or [])

    def _page_seq(self) -> List[str]:
        plugin = getattr(self, "_plugin_titles", []) or []
        return list(_BUILTIN_PAGES) + [f"plugin:{i}" for i in range(len(plugin))]

    def handle_key(self, kind: str, value: str, snapshot: dict) -> Optional[str]:
        """消费协作视图按键；返回动作名（宿主执行副作用）或 None（未消费，走常规分发）。

        动作：toggle_pause / 空串（纯视图内消费）；协作面板不提供"退出视图"键——
        退出协作模式只能在会话树面板输入 /bee 命令"""
        page = self.page
        if kind == "scroll_up":
            self._flip_page(-1, snapshot)
            return ""
        if kind == "scroll_down":
            self._flip_page(1, snapshot)
            return ""
        if kind == "hotkey":
            if value == "f9":
                return "toggle_pause"
            digit = {"1": 0, "2": 1, "3": 2, "4": 3, "5": 4}.get(str(value))
            if digit is not None and digit < len(_BUILTIN_PAGES):
                self._jump_page(_BUILTIN_PAGES[digit])
                return ""
        # Alt+数字直达内建页（裸数字要留给输入框打字）
        if kind == "hotkey" and str(value).startswith("alt+"):
            digit = {"alt+1": 0, "alt+2": 1, "alt+3": 2, "alt+4": 3, "alt+5": 4}.get(str(value))
            if digit is not None and digit < len(_BUILTIN_PAGES):
                self._jump_page(_BUILTIN_PAGES[digit])
                return ""
        if kind in ("up", "down"):
            # 遵循宿主焦点惯例：焦点在输入框时 ↑↓ 归输入框（多行光标/历史），
            # 焦点在树（编排视图顶替会话树，焦点语义沿用）时才导航视图
            if getattr(self.app, "focus", "input") != "tree":
                return None
            self._move_cursor(-1 if kind == "up" else 1, snapshot)
            return ""
        if kind == "mouse_wheel":
            self._move_cursor(-3 if value == "up" else 3, snapshot)
            return ""
        if page == PAGE_TREE and kind == "submit" and getattr(self.app, "focus", "input") == "tree":
            node = self._cursor_agent(snapshot)
            if node is not None:
                self.selected_id = str(node.get("id"))
                self._jump_page(PAGE_DETAIL)
            return ""
        if page == PAGE_DETAIL and kind == "left":
            self._step_detail(-1, snapshot)
            return ""
        if page == PAGE_DETAIL and kind == "right":
            self._step_detail(1, snapshot)
            return ""
        if kind == "escape":
            # Esc 层级返回：详情/插件等子页 → 编排；编排/信息板/裁决 → 会话树；
            # 会话树不消费（走宿主常规语义：打断回合/清空输入框）
            if page == PAGE_DETAIL:
                self._jump_page(PAGE_TREE)
                return ""
            if page in (PAGE_TREE, PAGE_BOARD, PAGE_ESC) or str(page).startswith("plugin:"):
                self._jump_page(PAGE_CHAT)
                return ""
            return None
        return None

    def _flip_page(self, delta: int, snapshot: dict) -> None:
        seq = self._page_seq()
        try:
            idx = seq.index(self.page)
        except ValueError:
            idx = 0
        self._set_page(seq[(idx + delta) % len(seq)])

    def _jump_page(self, page: str) -> None:
        """数字键/Esc 直达页；与翻页同口径触发回调"""
        self._set_page(page)

    def _set_page(self, page: str) -> None:
        if page == self.page:
            return
        self.page = page
        cb = self.on_page_flip
        if callable(cb):
            try:
                cb()
            except Exception as e:
                log.warn("翻页回调异常: %s", e)

    def _ordered_agents(self, snapshot: dict) -> List[dict]:
        """按编排层级先序展开的名册序列（树光标顺序与显示顺序一致）"""
        agents = (snapshot or {}).get("agents") or {}
        children: Dict[str, List[dict]] = {}
        roots: List[dict] = []
        for ent in agents.values():
            pid = str(ent.get("parent_id") or "")
            if pid and pid in agents:
                children.setdefault(pid, []).append(ent)
            else:
                roots.append(ent)
        order = {"coordinator": 0, "worker": 1, "reviewer": 2}

        def sort_key(ent: dict):
            return (order.get(str(ent.get("role") or ""), 3), str(ent.get("id") or ""))

        out: List[dict] = []

        def walk(ent: dict):
            out.append(ent)
            for child in sorted(children.get(str(ent.get("id") or ""), []), key=sort_key):
                walk(child)

        for root in sorted(roots, key=sort_key):
            walk(root)
        return out

    def _visible_lines(self, page: str, width: int, height: int, snapshot: dict, streams: dict) -> int:
        return max(4, height - 3)  # 页头+分隔+状态行的余量，具体由 compose 夹紧

    def _move_cursor(self, delta: int, snapshot: dict) -> None:
        if self.page == PAGE_TREE:
            n = len(self._ordered_agents(snapshot))
            if n:
                self.cursor = max(0, min(n - 1, self.cursor + delta))
        else:
            self.scroll[self.page] = max(0, self.scroll.get(self.page, 0) + delta)

    def _cursor_agent(self, snapshot: dict) -> Optional[dict]:
        seq = self._ordered_agents(snapshot)
        if not seq:
            return None
        self.cursor = max(0, min(len(seq) - 1, self.cursor))
        return seq[self.cursor]

    def _step_detail(self, delta: int, snapshot: dict) -> None:
        seq = self._ordered_agents(snapshot)
        if not seq:
            return
        ids = [str(e.get("id") or "") for e in seq]
        try:
            idx = ids.index(str(self.selected_id or ""))
        except ValueError:
            idx = 0
        idx = (idx + delta) % len(ids)
        self.selected_id = ids[idx]

    # ------------------------------------------------------------------
    # 构图

    def compose(self, width: int, height: int, snapshot: dict, streams: dict) -> Optional[List[str]]:
        """产出协作区行数组（不含底部输入框；宿主拼接 footer）。
        会话树面板返回 None：该面板由宿主走原始会话区渲染路径，本模块只负责提供页头标签行"""
        w = max(40, width)
        # 插件页标题序列先收集（_page_seq 依赖；即便会话树面板不渲染本体也要刷出标题供翻页）
        plugin_pages = self._plugin_pages(w, max(4, height - 1), snapshot, streams)
        self._plugin_titles = [t for t, _ in plugin_pages]
        if self.page == PAGE_CHAT:
            return None
        self._snapshot = snapshot or {}  # 供树行徽标查裁决归属
        body_h = max(4, height - 1)  # 预留页头 1 行，行数由宿主按 footer 压缩

        header = self._compose_header(w, snapshot)
        if self.page == PAGE_TREE:
            body = self._page_tree(w, body_h, snapshot, streams)
        elif self.page == PAGE_BOARD:
            body = self._page_board(w, body_h, snapshot)
        elif self.page == PAGE_ESC:
            body = self._page_esc(w, body_h, snapshot)
        elif self.page == PAGE_DETAIL:
            body = self._page_detail(w, body_h, snapshot, streams)
        else:
            body = self._page_plugin(w, body_h, plugin_pages)

        lines = [header] + body
        while len(lines) < height:
            lines.append("")
        return lines[:height]

    def compose_header_only(self, width: int, snapshot: dict) -> str:
        """会话树面板专用的页头标签行：宿主导入会话区顶部，提示当前所处面板与其他可切页。
        同时刷新插件标题序列——PgUp/PgDn 翻页范围依赖它，即便本体不渲染也不能落后"""
        w = max(40, width)
        plugin_pages = self._plugin_pages(w, 4, snapshot, {})
        self._plugin_titles = [t for t, _ in plugin_pages]
        return self._compose_header(w, snapshot)

    def _compose_header(self, w: int, snapshot: dict) -> str:
        agents = (snapshot or {}).get("agents") or {}
        running = sum(1 for e in agents.values() if e.get("status") == "running")
        queued = sum(1 for e in agents.values() if e.get("status") == "queued")
        pending_esc = sum(
            1 for e in ((snapshot or {}).get("escalations") or {}).values()
            if e.get("status") in _ESC_OPEN
        )
        paused = bool((snapshot or {}).get("paused"))
        tabs = []
        for key in _BUILTIN_PAGES:
            title = _PAGE_TITLES[key]
            if key == PAGE_ESC and pending_esc:
                title += f"({pending_esc})"
            tabs.append(self._hl(f" {title} ") if self.page == key else self._c("dim") + f" {title} " + self._reset)
        for i, title in enumerate(getattr(self, "_plugin_titles", []) or []):
            pid = f"plugin:{i}"
            label = f" {i + len(_BUILTIN_PAGES) + 1}.{title} "
            tabs.append(self._hl(label) if self.page == pid else self._c("dim") + label + self._reset)
        state = "❚❚已暂停" if paused else f"{_spinner()}进行中"
        stat = f"协作 {state} · 智能体{len(agents)} · 运行{running} · 排队{queued}"
        if pending_esc:
            stat += f" · ⚑{pending_esc}"
        left = "⬢ " + "".join(tabs)
        # 窄终端降级：页头放不下标签+统计全长时，统计退化为最简"运n排n"，仍放不下则省略
        if _display_width(left) + _display_width(stat) + 1 > w:
            stat = f"{'❚❚' if paused else _spinner()} 运{running} 排{queued}"
        if _display_width(left) + _display_width(stat) + 1 > w:
            stat = ""
        gap = max(1, w - _display_width(left) - _display_width(stat) - 1)
        return _clip(left + " " * gap + self._c("dim") + stat + self._reset, w)

    # ----- 第①页：编排树 -----

    def _page_tree(self, w: int, h: int, snapshot: dict, streams: dict) -> List[str]:
        seq = self._ordered_agents(snapshot)
        if not seq:
            return [self._c("dim") + "（尚无智能体：等待规划者 A 派发，Enter 提交任务后协作开始）" + self._reset]
        lines: List[str] = []
        agents = (snapshot or {}).get("agents") or {}
        for idx, ent in enumerate(seq):
            depth = self._depth_of(ent, agents)
            lines.append(self._tree_row(w, ent, depth, streams, cursor=(idx == self.cursor)))
        # 滚动窗口跟随光标
        sc = self._clamp_scroll(self.cursor, len(lines), h)
        return lines[sc:sc + h]

    def _depth_of(self, ent: dict, agents: dict) -> int:
        depth, cur, guard = 0, str(ent.get("parent_id") or ""), 32
        while cur and cur in agents and guard > 0:
            depth += 1
            cur = str((agents.get(cur) or {}).get("parent_id") or "")
            guard -= 1
        return depth

    def _tree_row(self, w: int, ent: dict, depth: int, streams: dict, cursor: bool = False) -> str:
        role = str(ent.get("role") or "")
        icon = _ROLE_ICON.get(role, "●")
        label = _ROLE_LABEL.get(role, role)
        aid = str(ent.get("id") or "?")
        status = str(ent.get("status") or "")
        mark, color_key = _STATUS_MARK.get(status, (status, "dim"))
        rounds = ent.get("rounds", 0)
        if status == "running":
            # 运行中状态标用旋转符替代静态◐，提供帧动画心跳
            badge = f"{_spinner()}运行 {rounds}r"
        else:
            badge = mark
        # 徽标：未读信箱/返工/裁决
        flags = ""
        if ent.get("inbox_pending"):
            flags += " ✉"
        esc_open = self._agent_has_esc(str(ent.get("id") or ""))
        if esc_open:
            flags += " ⚑"
        model = str(ent.get("model") or "")
        model_part = f" ·{model}" if model else ""
        task = str(ent.get("task") or "").replace("\n", " ").strip()
        live = self._live_line(str(ent.get("id") or ""), streams) if status == "running" else ""
        summary_part = live or str(ent.get("summary") or "").replace("\n", " ")
        head = f"{'  ' * depth}{icon} {aid} · {label}{model_part}"
        mid = f" {badge}"
        tail = f"  {summary_part[:80]}" if summary_part else (f"  {task[:60]}" if task else "")
        row = head + self._c(color_key) + mid + self._reset + flags + self._c("dim") + tail + self._reset
        plain = _clip(row, w - 1)
        if cursor:
            return self._hl(_pad(plain, w - 1))
        return plain

    def _agent_has_esc(self, agent_id: str) -> bool:
        snap = getattr(self, "_snapshot", None) or {}
        for esc in (snap.get("escalations") or {}).values():
            if esc.get("status") in _ESC_OPEN and str(esc.get("reporter") or "") == agent_id:
                return True
        return False

    def _live_line(self, agent_id: str, streams: dict) -> str:
        slot = (streams or {}).get(agent_id) or {}
        text = str(slot.get("text") or slot.get("phase") or "").strip().replace("\n", " ")
        tools = slot.get("tools") or []
        if not text and tools:
            last = tools[-1]
            if isinstance(last, dict):
                text = str(last.get("label") or last.get("name") or "")
            else:
                text = str(last)
        return text

    # ----- 第②页：信息板 -----

    def _page_board(self, w: int, h: int, snapshot: dict) -> List[str]:
        board = list((snapshot or {}).get("board") or [])
        if not board:
            return [self._c("dim") + "（信息板暂无公开消息）" + self._reset]
        lines: List[str] = []
        for entry in reversed(board):
            seq = entry.get("seq")
            author = str(entry.get("author") or "?")
            role = _ROLE_LABEL.get(str(entry.get("role") or ""), str(entry.get("role") or ""))
            ts = str(entry.get("ts") or "")[11:16] or str(entry.get("ts") or "")
            head = self._c("accent") + f"#{seq} {ts} [{author}·{role}]" + self._reset
            lines.append(head + self._c("line") + " " + "─" * max(4, w - _display_width(f"#{seq} {ts} [{author}·{role}]") - 1) + self._reset)
            text = str(entry.get("text") or "")
            for para in text.splitlines()[:4]:
                lines.append("  " + _clip(para, w - 3))
            lines.append("")
        sc = max(0, min(self.scroll.get(PAGE_BOARD, 0), max(0, len(lines) - h)))
        self.scroll[PAGE_BOARD] = sc
        return lines[sc:sc + h]

    # ----- 第③页：裁决单 -----

    def _page_esc(self, w: int, h: int, snapshot: dict) -> List[str]:
        escs = sorted(
            ((snapshot or {}).get("escalations") or {}).values(),
            key=lambda e: str(e.get("id") or ""),
            reverse=True,
        )
        if not escs:
            return [self._c("dim") + "（暂无裁决单）" + self._reset]
        lines: List[str] = []
        status_label = {
            "open": ("待A裁决", "dim"),
            "awaiting_a": ("待A裁决", "dim"),
            "user_answered": ("⚑ 待您终裁", "warn"),
            "resolved": ("已裁决", "ok"),
            "void": ("已作废", "dim"),
        }
        for esc in escs:
            st = str(esc.get("status") or "")
            label, color_key = status_label.get(st, (st, "dim"))
            reporter = str(esc.get("reporter") or "?")
            role = _ROLE_LABEL.get(str(esc.get("reporter_role") or ""), "")
            ts = str(esc.get("ts") or "")[11:16]
            color = self._c(color_key)
            head = f"⚑ {esc.get('id')} · {label} · 来自 {reporter}·{role} · {ts}"
            lines.append(color + head + self._reset)
            lines.append(self._c("line") + "─" * max(4, w - 2) + self._reset)
            q = str(esc.get("question") or "")
            for para in q.splitlines()[:2]:
                lines.append("  问题：" + _clip(para, w - 8))
            ctx = str(esc.get("context") or "").strip()
            if ctx:
                for para in ctx.splitlines()[:2]:
                    lines.append(self._c("dim") + "  " + _clip(para, w - 4) + self._reset)
            if st == "user_answered":
                ua = str(esc.get("user_answer") or "")
                lines.append(self._c("warn") + f"  您的意见：{ua[:80]}（等待 A 结合意见终裁）" + self._reset)
            elif st == "resolved":
                ans = str(esc.get("answer") or "")
                lines.append(self._c("ok") + f"  裁决：{ans[:100]}" + self._reset)
            lines.append("")
        sc = max(0, min(self.scroll.get(PAGE_ESC, 0), max(0, len(lines) - h)))
        self.scroll[PAGE_ESC] = sc
        return lines[sc:sc + h]

    # ----- 第④页：节点详情 -----

    def _page_detail(self, w: int, h: int, snapshot: dict, streams: dict) -> List[str]:
        agents = (snapshot or {}).get("agents") or {}
        ent = agents.get(str(self.selected_id or "")) or None
        if ent is None:
            seq = self._ordered_agents(snapshot)
            ent = seq[0] if seq else None
            if ent is not None:
                self.selected_id = str(ent.get("id"))
        if ent is None:
            return [self._c("dim") + "（尚无智能体可查看：在编排页 Enter 选中节点进入）" + self._reset]

        role = str(ent.get("role") or "")
        aid = str(ent.get("id") or "?")
        status = str(ent.get("status") or "")
        label = _ROLE_LABEL.get(role, role)
        mark, color_key = _STATUS_MARK.get(status, (status, "dim"))
        rounds = ent.get("rounds", 0)
        model = str(ent.get("model") or "")
        created = str(ent.get("created_at") or "")
        lines: List[str] = []
        head = f"◉ {aid} · {label} · {mark.lstrip('·')}（第 {rounds} 轮）" + (f" · {model}" if model else "")
        lines.append(self._c(color_key) + head + self._reset)
        lines.append(self._c("line") + "─" * max(4, min(w - 2, 78)) + self._reset)

        lines.append(self._c("accent") + "任务" + self._reset)
        task = str(ent.get("task") or "")
        for para in task.splitlines()[:6]:
            lines.append("  " + _clip(para, w - 3))
        lines.append("")

        if status == "running":
            lines.append(self._c("accent") + f"直播 {_spinner()}" + self._reset)
            slot = (streams or {}).get(aid) or {}
            phase = str(slot.get("phase") or "")
            text = str(slot.get("text") or "")
            if phase or text:
                lines.append(f"  {_spinner()} " + _clip((phase + " " + text).strip() or "运行中", w - 5))
            tools = slot.get("tools") or []
            for item in tools[-4:]:
                if isinstance(item, dict):
                    label_t = str(item.get("label") or item.get("name") or "")
                else:
                    label_t = str(item)
                lines.append("  ✓ " + _clip(label_t, w - 5))
            if not tools and not phase:
                lines.append(self._c("dim") + "  （等待首个动作）" + self._reset)
            lines.append("")

        summary = str(ent.get("summary") or "").strip()
        if summary:
            lines.append(self._c("accent") + ("最近输出" if status == "running" else "摘要") + self._reset)
            for para in summary.splitlines()[:6]:
                lines.append("  " + _clip(para, w - 3))
            lines.append("")

        meta = f"创建 {created} · parent={ent.get('parent_id') or 'A'} · 信箱待读 {ent.get('inbox_pending') or 0}"
        lines.append(self._c("dim") + meta + self._reset)
        lines.append(self._c("dim") + "←→ 切换上/下一个智能体 · Esc 返回编排树" + self._reset)
        sc = max(0, min(self.scroll.get(PAGE_DETAIL, 0), max(0, len(lines) - h)))
        self.scroll[PAGE_DETAIL] = sc
        return lines[sc:sc + h]

    # ----- 插件页 -----

    def _page_plugin(self, w: int, h: int, plugin_pages: List[Tuple[str, List[str]]]) -> List[str]:
        try:
            idx = int(str(self.page).split(":", 1)[1])
        except (IndexError, ValueError):
            idx = 0
        if not (0 <= idx < len(plugin_pages)):
            return [self._c("dim") + "（插件页已卸载）" + self._reset]
        lines = plugin_pages[idx][1]
        sc = max(0, min(self.scroll.get(self.page, 0), max(0, len(lines) - h)))
        self.scroll[self.page] = sc
        return lines[sc:sc + h]

    # ------------------------------------------------------------------

    @staticmethod
    def _clamp_scroll(cursor: int, total: int, height: int) -> int:
        """树页光标跟随滚动窗口：光标出窗则把窗口推到光标可见"""
        if total <= height:
            return 0
        if cursor < height // 2:
            return 0
        if cursor >= total - height // 2:
            return max(0, total - height)
        return max(0, cursor - height // 2)


def make_hint_row(paused: bool) -> str:
    """状态栏提示行（宿主拼接到底部区）"""
    state = "❚❚协作暂停" if paused else "协作中"
    return (
        f"{state} · PgUp/PgDn 切页 · 1-5 直达 · ↑↓ 移动 · Enter 详情 · "
        f"Esc 返回上级 · F9 暂停/恢复"
    )
