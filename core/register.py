#该文件实现工具装饰器的注册，是插件系统的基础
import difflib
import inspect
import json
import time
from typing import Any, Callable, Dict, List, Optional

from core.log import get_logger

log = get_logger("register")

# name -> 工具元数据
_registry: Dict[str, dict] = {}
# 插件覆盖同名内建工具时的原条目留底：插件卸载后恢复内建
_overridden: Dict[str, dict] = {}


def register(
    name: Optional[str] = None,
    description: str = "",
    usage: str = "",
    schema: Optional[dict] = None,
    owner: str = "",
    safe: bool = False,
    safe_actions: Optional[list] = None,
) -> Callable[[Callable], Callable]:
    """工具注册装饰器

    :param name: 工具名，默认取函数名
    :param description: 工具描述，供模型选择
    :param usage: 用法说明
    :param schema: JSON Schema 参数结构
    :param owner: 归属标识即插件 id，便于整体注销
    :param safe: 免确认声明（纯交互/无副作用类，与 policy.SAFE_TOOLS 同待遇；
        标志随注册表条目存亡，插件卸载自动消失）
    :param safe_actions: action 参数级免确认白名单（分发式工具用，如 computer_use
        的 screenshot/window_list 观测动作；命中 args["action"] 即放行，其余 action 照常过门禁）
    """

    def decorator(func: Callable) -> Callable:
        tool_name = name or func.__name__
        existing = _registry.get(tool_name)
        if existing is not None and existing.get("owner") != owner and tool_name not in _overridden:
            # 跨归属覆盖一律留底：插件先注册再被内建反覆盖（注册顺序见 main）同样
            # 需要原条目在卸载/再注册时可用
            _overridden[tool_name] = existing
        _registry[tool_name] = {
            "name": tool_name,
            "func": func,
            "description": description,
            "usage": usage,
            "schema": schema or {"type": "object", "properties": {}, "required": []},
            "owner": owner or "",
            "safe": safe is True,  # 严格布尔：仅显式 True 生效，防 "false" 等真值误声明
            # 防 "screenshot" 被拆成单字符名单：字符串包成列表，非迭代类型归空
            "safe_actions": [
                str(a).strip().lower()
                for a in (
                    [safe_actions] if isinstance(safe_actions, str)
                    else safe_actions if isinstance(safe_actions, (list, tuple, set)) else []
                )
                if str(a).strip()
            ],
        }
        if safe is True:
            log.info("注册免确认工具(safe): %s (owner=%s)", tool_name, owner or "-")
        log.debug("注册工具: %s", tool_name)
        return func

    return decorator


def get_tool(name: str) -> Optional[dict]:
    """按名称获取工具元数据"""
    return _registry.get(name)


def list_tools() -> List[dict]:
    """列出全部已注册工具"""
    return list(_registry.values())


def has_tool(name: str) -> bool:
    """判断工具是否存在"""
    return name in _registry


def unregister(name: str) -> bool:
    """注销工具，MCP 重连时撤销已下线的工具；返回是否确有注销"""
    return _registry.pop(name, None) is not None


def unregister_owner(owner: str) -> List[str]:
    """注销某归属插件的全部工具并恢复被覆盖的内建工具，返回被注销的工具名列表"""
    if not owner:
        return []
    removed = [n for n, t in _registry.items() if t.get("owner") == owner]
    for n in removed:
        original = _overridden.pop(n, None)
        if original is not None:
            _registry[n] = original
        else:
            _registry.pop(n, None)
    # 被内建反覆盖时本插件条目留在 _overridden：卸载即清，避免复活已卸载的工具
    for n in [n for n, t in _overridden.items() if t.get("owner") == owner]:
        _overridden.pop(n, None)
    if removed:
        log.debug("注销 owner=%s 的工具: %s", owner, ",".join(removed))
    return removed


def unknown_tool_message(tool_name: str) -> str:
    """未知工具的结构化反馈：相近工具名建议 + 延迟加载激活提示，供模型自纠"""
    name = str(tool_name or "")
    lines = [f"工具不存在: {name}"]
    close = difflib.get_close_matches(name, list(_registry), n=3, cutoff=0.6)
    if close:
        lines.append("你是不是想用: " + ", ".join(close))
        lines.append(
            "若目标工具未出现在当前工具列表中，它可能是延迟加载工具："
            f"先调用 tool_search(query=\"select:{close[0]}\") 激活，再重试调用。"
        )
    else:
        lines.append(
            "请只调用当前工具列表中声明的工具；低频或 MCP 工具可能需要先经 "
            "tool_search 搜索并激活（query=\"select:<工具名>\"）。"
        )
    return "\n".join(lines)


def call(tool_name: str, **kwargs: Any) -> Any:
    """调用已注册工具；首参命名避开 kwargs 撞名，工具形参可含 name"""
    if tool_name not in _registry:
        log.warn("调用未注册工具: %s", tool_name)
        return unknown_tool_message(tool_name)
    started = time.monotonic()
    try:
        return _registry[tool_name]["func"](**kwargs)
    finally:
        log.debug("工具调用 %s 用时 %.3fs", tool_name, time.monotonic() - started)


# 调用说明参数：随每次工具调用的 arguments 传入，回合末作为该调用的留档记录，见 memory.finalize_turn
# 执行前会被剥除，不进入工具函数
DESCRIPTION_PARAM = {
    "type": "string",
    "description": "One-sentence note of what this tool call intends to do, kept as the record of this call",
}


def _with_description_param(schema: Optional[dict]) -> dict:
    """向工具参数 schema 注入公共 description 属性，幂等不覆盖已有定义"""
    base: dict = dict(schema or {"type": "object", "properties": {}, "required": []})
    props_raw = base.get("properties")
    properties: dict = dict(props_raw) if isinstance(props_raw, dict) else {}
    properties.setdefault("description", dict(DESCRIPTION_PARAM))
    base["properties"] = properties
    req_raw = base.get("required")
    required: list = list(req_raw) if isinstance(req_raw, list) else []
    if "description" not in required:
        required.append("description")
    base["required"] = required
    return base


# 常见模型先验参数名 → 本工具真实参数名。只在该工具确实声明目标参数时启用，
# 避免把其他工具的合法参数误映射。未知键仍然丢弃并提示。
_ARG_ALIASES: Dict[str, Dict[str, str]] = {
    "read": {"path": "file_path", "start_line": "offset"},
    "write": {"path": "file_path"},
    "edit_file": {"path": "file_path"},
    "delete_file": {"path": "file_path"},
    "search": {"context_lines": "context", "text": "pattern"},
    "glob": {"text": "pattern"},
}


_ACCEPTED_CACHE: Dict[str, tuple] = {}


def _accepted_params(tool: dict) -> tuple:
    """工具可接受的参数集合；函数含 **kwargs 时不裁剪未知键。

    结果按工具条目对象缓存：历史回放会对每个 tool_call 调用 sanitize，
    避免每轮请求重复 inspect.signature。
    """
    name = str(tool.get("name") or "")
    cached = _ACCEPTED_CACHE.get(name)
    if cached is not None and cached[0] is tool:
        return cached[1]
    schema = tool.get("schema") if isinstance(tool.get("schema"), dict) else {}
    raw_props = schema.get("properties") if isinstance(schema, dict) else None
    props = raw_props if isinstance(raw_props, dict) else {}
    accepted = set(props)
    accept_all = False
    func = tool.get("func")
    if callable(func):
        try:
            params = inspect.signature(func).parameters
            accepted.update(params)
            accept_all = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            pass
    result = (accepted, accept_all)
    _ACCEPTED_CACHE[name] = (tool, result)
    return result


# 参数校验错误条数上限：逐条列出供模型自纠，超限截断防错误本身撑爆上下文
MAX_ARG_ERRORS = 20
# handler 异常回喂字符上限：头尾各半保留，错误头尾通常最有信息量
MAX_ERROR_CHARS = 10000


def truncate_error_text(text: Any, cap: int = MAX_ERROR_CHARS) -> str:
    """超长错误文本头尾截断：保留首尾各半，中间标注省略字符数"""
    s = str(text or "")
    if cap <= 0 or len(s) <= cap:
        return s
    head = cap // 2
    tail = cap - head
    return f"{s[:head]}\n…[错误信息过长，省略中间 {len(s) - cap} 字符]…\n{s[-tail:]}"


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _scalar_coercible(value: Any, kind: str) -> bool:
    """标量容错口径：现有 handler 普遍 int()/float() 强转，数字字符串等可吃形态不误杀，
    只拦 handler 必然处理不了的结构性错误"""
    if kind == "string":
        return isinstance(value, (str, int, float)) and not isinstance(value, bool)
    if kind == "integer":
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        if isinstance(value, float):
            return value.is_integer()
        if isinstance(value, str):
            try:
                int(value.strip())
                return True
            except ValueError:
                return False
        return False
    if kind == "number":
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return True
        if isinstance(value, str):
            try:
                float(value.strip())
                return True
            except ValueError:
                return False
        return False
    if kind == "boolean":
        if isinstance(value, bool):
            return True
        if isinstance(value, int):
            return value in (0, 1)
        return isinstance(value, str) and value.strip().lower() in ("true", "false")
    return True


def _validate_value(path: str, value: Any, schema: Any, errors: list) -> None:
    """按 JSON Schema 子集递归校验单值，错误以 a.b[0] 路径逐条收集（上限内）"""
    if len(errors) >= MAX_ARG_ERRORS or not isinstance(schema, dict) or value is None:
        return
    enum = schema.get("enum")
    if isinstance(enum, list) and enum and value not in enum:
        errors.append(
            f"{path}: 值 {value!r} 不在允许枚举内（{', '.join(repr(e) for e in enum[:10])}）"
        )
        return
    kind = str(schema.get("type") or "").lower()
    if kind == "object":
        if not isinstance(value, dict):
            errors.append(f"{path}: 期望 object，实际 {_type_name(value)}")
            return
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        for key in required:
            if str(key) not in value:
                errors.append(f"{path}.{key}: 缺少必填参数")
                if len(errors) >= MAX_ARG_ERRORS:
                    return
        additional = schema.get("additionalProperties")
        for key, item in value.items():
            child = f"{path}.{key}"
            if key in props:
                _validate_value(child, item, props[key], errors)
            elif additional is False:
                errors.append(f"{child}: 未声明的参数")
            elif isinstance(additional, dict):
                _validate_value(child, item, additional, errors)
            if len(errors) >= MAX_ARG_ERRORS:
                return
    elif kind == "array":
        items = schema.get("items") if isinstance(schema.get("items"), dict) else {}
        # 弱模型单字符串容错：items 为 string 时 handler 按行/单值处理是既有行为，不误杀
        if isinstance(value, str) and str(items.get("type") or "").lower() == "string":
            return
        if not isinstance(value, (list, tuple)):
            errors.append(f"{path}: 期望 array，实际 {_type_name(value)}")
            return
        for idx, item in enumerate(value):
            _validate_value(f"{path}[{idx}]", item, items, errors)
            if len(errors) >= MAX_ARG_ERRORS:
                return
    elif kind in ("string", "integer", "number", "boolean"):
        if not _scalar_coercible(value, kind):
            errors.append(f"{path}: 期望 {kind}，实际 {_type_name(value)}（{value!r:.60}）")


def validate_args(tool_name: str, args: Any) -> List[str]:
    """按工具 schema 校验已清洗参数（含嵌套），返回带路径的错误列表（至多 MAX_ARG_ERRORS 条）。

    顶层必填缺失由 sanitize_args 的 missing 报告，此处不重复；未声明键已在清洗阶段丢弃，
    不在此报错。None 视为未提供（可选参数的既有语义）。
    """
    tool = _registry.get(tool_name)
    if tool is None or not isinstance(args, dict):
        return []
    schema = tool.get("schema") if isinstance(tool.get("schema"), dict) else {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return []
    errors: list = []
    for key, prop in props.items():
        if key in args:
            _validate_value(str(key), args[key], prop, errors)
        if len(errors) >= MAX_ARG_ERRORS:
            break
    return errors


def sanitize_args(tool_name: str, args: Any) -> dict:
    """按工具 schema + 函数签名清洗参数，不修改入参。

    返回:
        args      清洗后的参数（含别名映射）
        dropped   被丢弃的未声明键
        missing   缺失的必填参数
        aliases   实际应用的 {别名: 目标名}
        required  声明的必填参数
        allowed   允许的参数名
        errors    嵌套 schema 校验错误（带 a.b[0] 路径，见 validate_args）
    """
    result = {
        "args": dict(args) if isinstance(args, dict) else {},
        "dropped": [],
        "missing": [],
        "aliases": {},
        "required": [],
        "allowed": [],
        "errors": [],
    }
    tool = _registry.get(tool_name)
    if tool is None:
        return result
    clean = result["args"]
    schema = tool.get("schema") if isinstance(tool.get("schema"), dict) else {}
    raw_required = schema.get("required") if isinstance(schema, dict) else None
    required = [str(k) for k in (raw_required if isinstance(raw_required, list) else []) if str(k)]
    accepted, accept_all = _accepted_params(tool)
    result["required"] = required
    result["allowed"] = sorted(accepted, key=str)
    for alias, target in _ARG_ALIASES.get(tool_name, {}).items():
        if alias in clean and target not in clean and (accept_all or target in accepted):
            clean[target] = clean.pop(alias)
            result["aliases"][alias] = target
    if not accept_all:
        dropped = [k for k in clean if k not in accepted]
        for key in dropped:
            clean.pop(key, None)
        result["dropped"] = dropped
    result["missing"] = [k for k in required if k not in clean]
    result["errors"] = validate_args(tool_name, clean)
    return result


def _example_value(prop: Any) -> Any:
    if not isinstance(prop, dict):
        return "..."
    kind = str(prop.get("type") or "").lower()
    if kind == "integer":
        return 0
    if kind == "number":
        return 0.0
    if kind == "boolean":
        return False
    if kind == "array":
        return []
    if kind == "object":
        return {}
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    return "..."


def arg_error_message(tool_name: str, sanitized: dict, detail: str = "") -> str:
    """把参数校验结果转成模型可自纠的结构化错误（允许参数 + 必填 + 最小示例）"""
    missing = sanitized.get("missing") or []
    allowed = sanitized.get("allowed") or []
    required = sanitized.get("required") or []
    errors = sanitized.get("errors") or []
    detail = truncate_error_text(detail, 2000) if detail else ""
    lines = []
    if missing:
        suffix = f"（{detail}）" if detail else ""
        lines.append(f"工具参数错误: {tool_name} 缺少必填参数: {', '.join(missing)}{suffix}")
    elif errors:
        lines.append(f"工具参数错误: {tool_name} 参数校验失败（{len(errors)} 处）:")
        lines.extend(f"- {e}" for e in errors[:MAX_ARG_ERRORS])
        if detail:
            lines.append(detail)
    elif detail:
        lines.append(f"工具参数错误: {tool_name} 调用参数不合法: {detail}")
    else:
        lines.append(f"工具参数错误: {tool_name} 调用参数不合法")
    if allowed:
        lines.append("允许参数: " + ", ".join(str(k) for k in allowed))
    if required:
        lines.append("必填参数: " + ", ".join(str(k) for k in required))
    tool = _registry.get(tool_name) or {}
    schema = tool.get("schema") if isinstance(tool.get("schema"), dict) else {}
    raw_props = schema.get("properties") if isinstance(schema, dict) else None
    props = raw_props if isinstance(raw_props, dict) else {}
    keys = required or [k for k in props if k in allowed][:2]
    if keys:
        example = {str(k): _example_value(props.get(k)) for k in keys}
        lines.append("示例: " + json.dumps(example, ensure_ascii=False))
    lines.append("请只输出上述 schema 中声明的参数，不要枚举其他工具的参数。")
    return "\n".join(lines)


def get_tool_defs() -> List[dict]:
    """导出 OpenAI function calling 格式工具定义，自动注入公共 description 参数
    迭代用快照：MCP 工具经后台线程注册，防注册期间字典变更 RuntimeError"""
    defs = []
    for tool in list(_registry.values()):
        defs.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": _with_description_param(tool["schema"]),
                },
            }
        )
    return defs


MCP_OWNER_PREFIX = "mcp:"


def get_tool_defs_grouped() -> tuple:
    """按来源分组导出工具定义：(内置, MCP)

    MCP 工具注册时 owner="mcp:{server}"（core/mcp.py），据此拆分供分类预算计量；
    两组合并即 get_tool_defs() 的完整集合，发送顺序不变。"""
    builtin: List[dict] = []
    mcp: List[dict] = []
    for tool in list(_registry.values()):
        defn = {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": _with_description_param(tool["schema"]),
            },
        }
        if str(tool.get("owner") or "").startswith(MCP_OWNER_PREFIX):
            mcp.append(defn)
        else:
            builtin.append(defn)
    return builtin, mcp
