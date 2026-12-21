# -*- coding: utf-8 -*-
"""Windows UI Automation 后端：可选的结构化窗口观测与原生控件操作。"""
import os
from contextlib import contextmanager
from typing import Iterator

try:
    import comtypes
    from comtypes import GUID
except ImportError as _e:
    comtypes = None
    GUID = None
    _IMPORT_ERROR = str(_e)


class UiaUnavailable(RuntimeError):
    pass


class UiaElementNotFound(RuntimeError):
    pass


class UiaPatternUnavailable(RuntimeError):
    pass


class UiaAmbiguous(RuntimeError):
    pass


_CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_CONTROL_TYPE_NAMES = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
}
_CONTROL_TYPE_IDS = {name.casefold(): value for value, name in _CONTROL_TYPE_NAMES.items()}
_CONTROL_TYPE_IDS.update({
    "checkbox": 50002,
    "listitem": 50007,
    "menuitem": 50011,
    "tabitem": 50019,
    "treeitem": 50024,
})
_PATTERN_NAMES = (
    ("Invoke", "UIA_InvokePatternId", "IUIAutomationInvokePattern"),
    ("Value", "UIA_ValuePatternId", "IUIAutomationValuePattern"),
    ("SelectionItem", "UIA_SelectionItemPatternId", "IUIAutomationSelectionItemPattern"),
    ("Selection", "UIA_SelectionPatternId", "IUIAutomationSelectionPattern"),
    ("Scroll", "UIA_ScrollPatternId", "IUIAutomationScrollPattern"),
    ("ScrollItem", "UIA_ScrollItemPatternId", "IUIAutomationScrollItemPattern"),
    ("Toggle", "UIA_TogglePatternId", "IUIAutomationTogglePattern"),
    ("ExpandCollapse", "UIA_ExpandCollapsePatternId", "IUIAutomationExpandCollapsePattern"),
)


def cu_uia_available() -> bool:
    """判断当前进程是否具备 Windows UIA 的基础依赖。"""
    return os.name == "nt" and comtypes is not None


@contextmanager
def _uia_session() -> Iterator[tuple]:
    if not cu_uia_available():
        detail = "仅支持 Windows" if os.name != "nt" else f"缺少 comtypes：{_IMPORT_ERROR}"
        raise UiaUnavailable(f"Windows UI Automation 不可用（{detail}）")
    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
        from comtypes import client

        client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient

        automation = client.CreateObject(
            GUID(_CLSID_CUIAUTOMATION), interface=UIAutomationClient.IUIAutomation
        )
        yield automation, UIAutomationClient
    except UiaUnavailable:
        raise
    except Exception as exc:
        raise UiaUnavailable(f"Windows UI Automation 初始化失败：{type(exc).__name__}: {exc}") from exc
    finally:
        if initialized:
            comtypes.CoUninitialize()


def _safe_current(element, name: str, default=None):
    try:
        return getattr(element, name)
    except Exception:
        return default


def _rect_dict(rect) -> dict | None:
    if rect is None:
        return None
    try:
        left, top = int(rect.left), int(rect.top)
        right, bottom = int(rect.right), int(rect.bottom)
    except Exception:
        return None
    return {"x": left, "y": top, "w": max(0, right - left), "h": max(0, bottom - top)}


def _control_type_name(value) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return str(value or "Unknown")
    return _CONTROL_TYPE_NAMES.get(number, str(number))


def _element_patterns(element, module) -> list:
    result = []
    for name, pattern_id_name, _interface_name in _PATTERN_NAMES:
        pattern_id = getattr(module, pattern_id_name, None)
        if pattern_id is None:
            continue
        try:
            pattern = element.GetCurrentPattern(pattern_id)
            if bool(pattern):
                result.append(name)
        except Exception:
            pass
    return result


def _element_info(element, module, depth: int | None = None) -> dict:
    info = {
        "name": str(_safe_current(element, "CurrentName", "") or ""),
        "control_type": _control_type_name(_safe_current(element, "CurrentControlType", "")),
        "automation_id": str(_safe_current(element, "CurrentAutomationId", "") or ""),
        "class_name": str(_safe_current(element, "CurrentClassName", "") or ""),
        "rect": _rect_dict(_safe_current(element, "CurrentBoundingRectangle")),
        "hwnd": int(_safe_current(element, "CurrentNativeWindowHandle", 0) or 0),
        "process_id": int(_safe_current(element, "CurrentProcessId", 0) or 0),
        "enabled": bool(_safe_current(element, "CurrentIsEnabled", False)),
        "offscreen": bool(_safe_current(element, "CurrentIsOffscreen", False)),
        "keyboard_focusable": bool(_safe_current(element, "CurrentIsKeyboardFocusable", False)),
        "password": bool(_safe_current(element, "CurrentIsPassword", False)),
        "patterns": _element_patterns(element, module),
    }
    if depth is not None:
        info["depth"] = depth
    return info


def _control_type_value(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("control_type 不能是布尔值")
    try:
        return int(value)
    except (TypeError, ValueError):
        key = str(value).strip().casefold().replace(" ", "").replace("-", "")
        if key in _CONTROL_TYPE_IDS:
            return _CONTROL_TYPE_IDS[key]
        raise ValueError(f"未知 control_type：{value!r}")


def _query_conditions(automation, module, query: dict):
    conditions = []
    exact_name = str(query.get("name") or "")
    if exact_name:
        conditions.append(automation.CreatePropertyCondition(module.UIA_NamePropertyId, exact_name))
    automation_id = str(query.get("automation_id") or "")
    if automation_id:
        conditions.append(automation.CreatePropertyCondition(module.UIA_AutomationIdPropertyId, automation_id))
    class_name = str(query.get("class_name") or "")
    if class_name:
        conditions.append(automation.CreatePropertyCondition(module.UIA_ClassNamePropertyId, class_name))
    control_type = _control_type_value(query.get("control_type"))
    if control_type is not None:
        conditions.append(automation.CreatePropertyCondition(module.UIA_ControlTypePropertyId, control_type))
    if not conditions:
        return automation.CreateTrueCondition()
    condition = conditions[0]
    for next_condition in conditions[1:]:
        condition = automation.CreateAndCondition(condition, next_condition)
    return condition


def _root_for_hwnd(automation, hwnd) :
    try:
        hwnd = int(hwnd)
    except (TypeError, ValueError):
        raise ValueError(f"hwnd 需要整数，得到 {hwnd!r}")
    if hwnd <= 0:
        raise ValueError(f"hwnd 需要正整数，得到 {hwnd!r}")
    element = automation.ElementFromHandle(hwnd)
    if not element:
        raise UiaElementNotFound(f"无法从 hwnd={hwnd} 获取 UIA 元素")
    return element


def _array_elements(array, limit: int):
    try:
        length = min(int(array.Length), limit)
    except Exception:
        return []
    result = []
    for index in range(length):
        try:
            element = array.GetElement(index)
        except Exception:
            continue
        if element is not None and bool(element):
            result.append(element)
    return result


def _find_element_objects(automation, module, hwnd, query: dict | None, max_results: int = 20):
    query = query if isinstance(query, dict) else {}
    max_results = max(1, min(int(max_results), 200))
    root = _root_for_hwnd(automation, hwnd)
    condition = _query_conditions(automation, module, query)
    array = root.FindAll(module.TreeScope_Subtree, condition)
    name_contains = str(query.get("name_contains") or "").strip().casefold()
    result = []
    scan_limit = 1000 if name_contains else max_results
    for element in _array_elements(array, scan_limit):
        info = _element_info(element, module)
        if name_contains and name_contains not in info["name"].casefold():
            continue
        result.append((element, info))
        if len(result) >= max_results:
            break
    return result


def cu_uia_find(hwnd, query: dict | None = None, max_results: int = 20) -> list:
    """在指定窗口的 UIA 后代元素中查找并返回结构化摘要。"""
    with _uia_session() as (automation, module):
        return [info for _element, info in _find_element_objects(automation, module, hwnd, query, max_results)]


def cu_uia_tree(hwnd, max_depth: int = 2, max_nodes: int = 200) -> list:
    """返回指定窗口的有限深度 UIA 子树，避免一次展开整个桌面。"""
    max_depth = max(0, min(int(max_depth), 8))
    max_nodes = max(1, min(int(max_nodes), 1000))
    with _uia_session() as (automation, module):
        root = _root_for_hwnd(automation, hwnd)
        result = []
        true_condition = automation.CreateTrueCondition()

        def walk(element, depth: int) -> None:
            if len(result) >= max_nodes:
                return
            result.append(_element_info(element, module, depth))
            if depth >= max_depth:
                return
            children = element.FindAll(module.TreeScope_Children, true_condition)
            for child in _array_elements(children, max_nodes - len(result)):
                walk(child, depth + 1)
                if len(result) >= max_nodes:
                    return

        walk(root, 0)
        return result


def _choose_element(matches: list, index=None):
    if not matches:
        raise UiaElementNotFound("没有匹配的 UIA 元素")
    if index is None and len(matches) > 1:
        candidates = "; ".join(
            f"{i}: {item[1].get('name') or '(无名称)'} [{item[1].get('control_type')}]"
            for i, item in enumerate(matches[:20])
        )
        raise UiaAmbiguous(f"匹配到 {len(matches)} 个 UIA 元素，请给 index 消歧：{candidates}")
    if index is None:
        return matches[0]
    try:
        index = int(index)
    except (TypeError, ValueError):
        raise ValueError(f"index 需要整数，得到 {index!r}")
    if not 0 <= index < len(matches):
        raise ValueError(f"index={index} 越界（共 {len(matches)} 个匹配）")
    return matches[index]


def _current_pattern(element, module, pattern_id_name: str, interface_name: str):
    pattern_id = getattr(module, pattern_id_name, None)
    interface = getattr(module, interface_name, None)
    if pattern_id is None or interface is None:
        return None
    try:
        pattern = element.GetCurrentPattern(pattern_id)
        if not bool(pattern):
            return None
        return pattern.QueryInterface(interface)
    except Exception:
        return None


def cu_uia_invoke(hwnd, query: dict | None = None, index=None) -> dict:
    """查找一个支持 InvokePattern 的元素并调用。"""
    with _uia_session() as (automation, module):
        matches = _find_element_objects(automation, module, hwnd, query, 200)
        element, info = _choose_element(matches, index)
        pattern = _current_pattern(element, module, "UIA_InvokePatternId", "IUIAutomationInvokePattern")
        if pattern is None:
            raise UiaPatternUnavailable(
                f"元素「{info.get('name') or '(无名称)'}」不支持 InvokePattern；可用模式：{','.join(info['patterns']) or '无'}"
            )
        pattern.Invoke()
        return info


def _element_click_point(element, info: dict) -> tuple:
    try:
        result = element.GetClickablePoint()
        if isinstance(result, tuple):
            point = result[0] if result else None
            got = result[1] if len(result) > 1 else True
        else:
            point, got = result, True
        if point is not None and bool(int(got)):
            return int(point.x), int(point.y), "UIA GetClickablePoint"
    except Exception:
        pass
    rect = info.get("rect")
    if rect and rect.get("w", 0) > 0 and rect.get("h", 0) > 0 and not info.get("offscreen"):
        return rect["x"] + rect["w"] // 2, rect["y"] + rect["h"] // 2, "元素矩形中心"
    raise UiaPatternUnavailable(
        f"元素「{info.get('name') or '(无名称)'}」没有可用点击点或有效矩形"
    )


def cu_uia_click(hwnd, query: dict | None = None, index=None) -> tuple:
    """查找元素并返回适用于 pyautogui 的虚拟屏绝对点击坐标。"""
    with _uia_session() as (automation, module):
        matches = _find_element_objects(automation, module, hwnd, query, 200)
        element, info = _choose_element(matches, index)
        x, y, source = _element_click_point(element, info)
        return info, x, y, source


def cu_uia_set_value(hwnd, value: str, query: dict | None = None, index=None) -> dict:
    """查找一个支持 ValuePattern 的元素并设置值。"""
    with _uia_session() as (automation, module):
        matches = _find_element_objects(automation, module, hwnd, query, 200)
        element, info = _choose_element(matches, index)
        if info.get("password"):
            raise UiaPatternUnavailable("拒绝向密码控件写入值")
        pattern = _current_pattern(element, module, "UIA_ValuePatternId", "IUIAutomationValuePattern")
        if pattern is None:
            raise UiaPatternUnavailable(
                f"元素「{info.get('name') or '(无名称)'}」不支持 ValuePattern；可用模式：{','.join(info['patterns']) or '无'}"
            )
        pattern.SetValue(str(value))
        return info
