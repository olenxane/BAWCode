#该脚本负责工具延迟加载：低频内置工具与 MCP 工具的定义不进每次请求，模型经 tool_search 按需激活，激活集合随会话持久
import re
import threading
from contextlib import contextmanager
from typing import Iterator, List, Optional

from core import register
from core.log import get_logger

log = get_logger("toolsearch")

TOOL_SEARCH_NAME = "tool_search"

DEFAULT_DEFERRED = (
    "computer_use",
    "schedule",
    "request_mode_switch",
    "run_program",
    "webfetch",
)

_scope = threading.local()


@contextmanager
def activation_scope(activated: list, config=None) -> Iterator[None]:
    """tool_search 在执行期读写的激活集合与配置：绑定到本线程，随回合持有的会话走"""
    prev_list, prev_cfg = getattr(_scope, "activated", None), getattr(_scope, "config", None)
    _scope.activated, _scope.config = activated, config
    try:
        yield
    finally:
        _scope.activated, _scope.config = prev_list, prev_cfg


def current_scope() -> tuple:
    return getattr(_scope, "activated", None), getattr(_scope, "config", None)


def _cfg(config) -> dict:
    return (getattr(config, "data", None) or {}).get("tools") or {}


def enabled(config) -> bool:
    return _cfg(config).get("deferred_loading", True) is not False


def max_results(config) -> int:
    try:
        return max(1, int(_cfg(config).get("max_search_results", 5)))
    except (TypeError, ValueError):
        return 5


def is_deferred(name: str, config) -> bool:
    """按工具名与 owner 即时判定：插件同名重注册不会丢失延迟属性"""
    if not enabled(config) or name == TOOL_SEARCH_NAME:
        return False
    tool = register.get_tool(name)
    if tool is None:
        return False
    cfg = _cfg(config)
    if cfg.get("defer_mcp", True) is not False and str(tool.get("owner") or "").startswith(register.MCP_OWNER_PREFIX):
        return True
    names = cfg.get("deferred_tools")
    listed = names if isinstance(names, (list, tuple, set)) else DEFAULT_DEFERRED
    return name in {str(n) for n in listed}


def deferred_tools(config) -> List[dict]:
    return [t for t in register.list_tools() if is_deferred(str(t.get("name") or ""), config)]


def visible_defs(config, activated: Optional[list]) -> tuple:
    """(内置, MCP) 定义：常驻工具按注册顺序，其后按激活顺序追加已激活工具，保证会话内字节稳定"""
    builtin, mcp = register.get_tool_defs_grouped()
    if not enabled(config):
        return builtin, mcp
    active_order = [n for n in (activated or []) if register.has_tool(n)]
    active = set(active_order)

    def keep(defs: list) -> list:
        resident = [d for d in defs if not is_deferred(d["function"]["name"], config)]
        activated_defs = {d["function"]["name"]: d for d in defs if d["function"]["name"] in active}
        return resident + [activated_defs[n] for n in active_order if n in activated_defs]

    return keep(builtin), keep(mcp)


def activate(activated: list, names: List[str], limit: int) -> List[str]:
    """把工具名并入激活集合（保序去重）；返回本次新增的名字，激活集合超过 limit*8 时丢弃最旧项"""
    added = []
    for name in names:
        if name not in activated and register.has_tool(name):
            activated.append(name)
            added.append(name)
    cap = max(limit * 8, 16)
    if len(activated) > cap:
        del activated[: len(activated) - cap]
    return added


def _terms(text: str) -> set:
    return {t for t in re.split(r"[^0-9a-zA-Z\u4e00-\u9fff]+", text.lower().replace("_", " ")) if t}


def _score(tool: dict, query_terms: set, query: str) -> int:
    name = str(tool.get("name") or "")
    desc = str(tool.get("description") or "")
    score = 0
    if query and query in name.lower():
        score += 6
    name_terms, desc_terms = _terms(name), _terms(desc)
    desc_lower = desc.lower()
    for term in query_terms:
        if term in name_terms:
            score += 4
        elif len(term) >= 3 and any(term in nt for nt in name_terms):
            score += 2
        if term in desc_terms:
            score += 1
        elif len(term) >= 3 and term in desc_lower:
            score += 1
    return score


def _param_names(tool: dict) -> str:
    raw_schema = tool.get("schema")
    schema: dict = raw_schema if isinstance(raw_schema, dict) else {}
    raw_props = schema.get("properties")
    props: dict = raw_props if isinstance(raw_props, dict) else {}
    raw_required = schema.get("required")
    required = set(raw_required) if isinstance(raw_required, list) else set()
    return ", ".join(f"{k}{'*' if k in required else ''}" for k in props)


def _brief(tool: dict) -> str:
    desc = " ".join(str(tool.get("description") or "").split())
    return desc if len(desc) <= 160 else desc[:157] + "..."


def search(query: str, config, activated: list, limit: Optional[int] = None) -> str:
    """检索延迟工具并激活命中项；query 为 select:a,b 时精确激活，为空时列出全部延迟工具名"""
    limit = limit or max_results(config)
    pool = {str(t["name"]): t for t in deferred_tools(config)}
    query = (query or "").strip()
    if not pool:
        return "当前没有延迟加载的工具，所有工具已在工具清单中。"
    if not query:
        return "可激活的延迟工具（用 tool_search 传关键词或 select:名称 激活）:\n" + "\n".join(
            f"- {name}: {_brief(tool)}" for name, tool in sorted(pool.items())
        )
    if query.lower().startswith("select:"):
        wanted = [n.strip() for n in query[7:].split(",") if n.strip()]
        hits = [pool[n] for n in wanted if n in pool]
        missing = [n for n in wanted if n not in pool]
    else:
        q = query.lower()
        terms = _terms(q)
        scored = sorted(
            ((_score(t, terms, q), name) for name, t in pool.items()), key=lambda x: (-x[0], x[1])
        )
        best = scored[0][0] if scored else 0
        hits = [pool[name] for score, name in scored if score > 0 and score * 3 >= best][:limit]
        missing = []
    if not hits:
        names = ", ".join(sorted(pool))
        extra = f"（未找到: {', '.join(missing)}）" if missing else ""
        return f"没有匹配的延迟工具{extra}。可激活的工具名: {names}"
    activate(activated, [str(t["name"]) for t in hits], limit)
    lines = ["已激活以下工具，下一轮起可直接调用:"]
    for tool in hits:
        lines.append(f"- {tool['name']}({_param_names(tool)}): {_brief(tool)}")
    if missing:
        lines.append(f"未找到: {', '.join(missing)}")
    return "\n".join(lines)
