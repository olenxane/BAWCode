#该脚本负责Agent的记忆部分，包含：1.llm参与的上下文压缩2.工具调用记录管理（白名单保留/回合末剥离/结果外置磁盘）3.长期记忆写入配置4.在agent对话时提供记忆补充内容
"""
上下文管理机制：
    1. 行内限额 + 结果外置
        每次工具调用生成call_id，description（目的概述），随消息保存
        单条结果有行内 token 上限：普通工具与大型工具（读写等）均默认4096tok（context.inline_limit_tokens_large 可调）
        超限部分写入data/toolcalls/{project_id}/{session_id}/，行内只保留部分未截断头部内容和剥离文件指针，在需要时模型可回读
    2. 回合中轻量维护
        在每次llm请求前进行的轻量级上下文维护，仅保留部分调用历史，保留的部分为：
            最近12轮常规工具调用
            同一份文件最近n次read调用

        未保护的非白名单结果就地改写为简明记录。激进模式下read/write的剥离频率会更高
    3. 回合末剥离
        白名单（默认 7 个计划/步骤/记忆类工具）完整跨回合保留；累计超32k时最老未保护项先外置。被剥的read记录会追加编辑新鲜度路标（为了避免幻觉）
        非白名单：content 改写为"[已省略·工具名] description call_id=… 完整输出: 路径"，消息本体保留
        额外：小于128 字符的短结果不剥（感觉收益不高）
        激进模式额外按工具轮次，read文件路径，本轮write规则整理
        思维链
    4. LLM上下文压缩
        达到压缩阈值时触发
        """
import copy
import hashlib
import html
import json
import os
import re
from datetime import datetime
from contextlib import contextmanager
from pathlib import Path
import threading
from typing import Callable, Dict, List, Optional, Union

from core import hooks
from core import prompt_loader
from core import session_store
from core import tokens as tokenmod
from core import toolstore
from core.log import get_logger
from wcwidth import wcwidth as _char_width

log = get_logger("memory")

_ROOT = Path(__file__).resolve().parent.parent

# 工具结果视为"已是简明记录"的长度阈值：拒绝原因/短错误不再剥离改写
_CONCISE_CONTENT_CHARS = 128

# 上下文优化模式枚举（config.context.aggressive_optimization）
CTX_MODE_STANDARD = 0    # 历史字节冻结：不做逐回合滑动剥离，仅压缩分级处稀疏批量清理（缓存友好）
CTX_MODE_AGGRESSIVE = 1  # 回合末滑动窗口剥离（原默认行为）
CTX_MODE_EXTREME = 2     # 每次请求前完整整理（原激进模式，无限 token 场景的性能优先取向）


def ctx_mode_of(config) -> int:
    """读取上下文优化模式"""
    raw = ((getattr(config, "data", None) or {}).get("context") or {}).get("aggressive_optimization", 0)
    if isinstance(raw, bool):
        return CTX_MODE_EXTREME if raw else CTX_MODE_STANDARD
    aliases = {"基础": 0, "激进": 1, "极端": 2, "standard": 0, "aggressive": 1, "extreme": 2}
    hit = aliases.get(str(raw).strip(), aliases.get(str(raw).strip().lower()))
    if hit is not None:
        return hit
    try:
        return min(max(int(str(raw).strip()[:1] or "0"), 0), 2)
    except (TypeError, ValueError):
        return CTX_MODE_STANDARD

# ----- 多模态消息（tool 结果可携带本地图片，content 用 OpenAI 数组形态） -----

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}
_IMAGE_MAX_BYTES = 4 * 1024 * 1024  # 单图原始字节上限（base64 后约 5.4MB，兼容主流网关请求体限制）
_IMAGE_DECODE_LIMIT = 32 * 1024 * 1024  # 允许尝试缩放的原图字节上限，超过直接拒绝
_IMAGE_MAX_COUNT = 4                # 单条工具结果最多携带图片数
_IMAGE_MAX_EDGE = 1568              # 读图缩放长边像素（context.image_max_edge 覆盖；0=不缩放）

AUDIO_SUFFIXES = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus", ".webm"}
_AUDIO_FORMAT = {
    ".mp3": "mp3",
    ".wav": "wav",
    ".ogg": "ogg",
    ".flac": "flac",
    ".m4a": "m4a",
    ".aac": "aac",
    ".opus": "opus",
    ".webm": "webm",
}
_AUDIO_MAX_MB_DEFAULT = 12
_AUDIO_MAX_COUNT = 2                # 单条工具结果最多携带音频数


def content_text(content) -> str:
    """消息 content 的纯文本部分：str 原样返回，数组形态拼接 text 片段"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(content or "")


def count_image_parts(content) -> int:
    """content 中图片块数量（str 恒为 0）"""
    if isinstance(content, list):
        return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "image_url")
    return 0


def count_audio_parts(content) -> int:
    """content 中音频块数量（str 恒为 0）"""
    if isinstance(content, list):
        return sum(1 for p in content if isinstance(p, dict) and p.get("type") == "input_audio")
    return 0


def count_media_parts(content) -> int:
    """content 中图片与音频块总数"""
    return count_image_parts(content) + count_audio_parts(content)


def media_tokens(content) -> int:
    """多模态块的常数计价（图片/音频均无法按尺寸或时长精确估算）"""
    return (
        tokenmod.IMAGE_TOKEN_ESTIMATE * count_image_parts(content)
        + tokenmod.AUDIO_TOKEN_ESTIMATE * count_audio_parts(content)
    )


def _shrink_image(raw: bytes, suffix: str, max_edge: int) -> bytes:
    """长边超过 max_edge 时等比缩小并按原格式重编码；无 Pillow/动图/解码失败/没变小都原样返回"""
    if max_edge <= 0 or suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        return raw
    try:
        import io
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            if max(img.size) <= max_edge:
                return raw
            scale = max_edge / max(img.size)
            small = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            if suffix in (".jpg", ".jpeg"):
                small.convert("RGB").save(buffer, "JPEG", quality=88)
            else:
                small.save(buffer, "PNG" if suffix == ".png" else "WEBP")
        # 缩放的目的是降分辨率（视觉 token 随像素走），不是省字节：平滑渐变类 PNG 重编码后
        # 可能比原文件还大，仍然采用；体积上限由调用方（_IMAGE_MAX_BYTES）兜底
        return buffer.getvalue()
    except Exception:
        return raw


def build_image_parts(paths, max_edge: Optional[int] = None) -> tuple:
    """本地图片路径列表 → API 图片块（data URL base64）；越界/缺失/超限项降级为文字说明。
    max_edge 为读图缩放长边像素（None 取模块默认，0=不缩放）。
    返回 (parts, notes)：parts 追加在 text 块之后，notes 由调用方并入正文说明"""
    import base64

    max_edge = _IMAGE_MAX_EDGE if max_edge is None else max_edge
    parts, notes = [], []
    path_list = [str(p) for p in (paths or []) if p]
    if len(path_list) > _IMAGE_MAX_COUNT:
        notes.append(f"仅加载前 {_IMAGE_MAX_COUNT} 张（共 {len(path_list)} 张）")
        path_list = path_list[:_IMAGE_MAX_COUNT]
    for raw in path_list:
        path = Path(raw)
        suffix = path.suffix.lower()
        if suffix not in _IMAGE_MIME:
            notes.append(f"{path.name}: 不支持的图片格式（{suffix or '无后缀'}）")
            continue
        try:
            # 先缩放再判上限：超大截图缩小后常能落进上限；原图过大（>32MB）仍直接拒绝，免得整张解码吃内存
            if path.stat().st_size > _IMAGE_DECODE_LIMIT:
                notes.append(f"{path.name}: 超过单图 {_IMAGE_DECODE_LIMIT // (1024 * 1024)}MB 上限")
                continue
            raw = _shrink_image(path.read_bytes(), suffix, max_edge)
            if len(raw) > _IMAGE_MAX_BYTES:
                notes.append(f"{path.name}: 超过单图 {_IMAGE_MAX_BYTES // (1024 * 1024)}MB 上限")
                continue
            data = base64.b64encode(raw).decode("ascii")
        except OSError as exc:
            notes.append(f"{path.name}: 读取失败（{exc.__class__.__name__}）")
            continue
        parts.append({"type": "image_url", "image_url": {"url": f"data:{_IMAGE_MIME[suffix]};base64,{data}"}})
    return parts, notes


def build_audio_parts(paths, max_bytes: Optional[int] = None) -> tuple:
    """本地音频路径列表 → API 音频块（OpenAI input_audio base64）；越界/缺失/超限项降级为文字说明。
    返回 (parts, notes)：parts 追加在 text 块之后，notes 由调用方并入正文说明"""
    import base64

    limit = max_bytes if max_bytes is not None else _AUDIO_MAX_MB_DEFAULT * 1024 * 1024
    parts, notes = [], []
    path_list = [str(p) for p in (paths or []) if p]
    if len(path_list) > _AUDIO_MAX_COUNT:
        notes.append(f"仅加载前 {_AUDIO_MAX_COUNT} 个音频（共 {len(path_list)} 个）")
        path_list = path_list[:_AUDIO_MAX_COUNT]
    for raw in path_list:
        path = Path(raw)
        suffix = path.suffix.lower()
        if suffix not in _AUDIO_FORMAT:
            notes.append(f"{path.name}: 不支持的音频格式（{suffix or '无后缀'}）")
            continue
        try:
            size = path.stat().st_size
            if size > limit:
                notes.append(f"{path.name}: 超过单音频 {max(1, limit // (1024 * 1024))}MB 上限")
                continue
            data = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError as exc:
            notes.append(f"{path.name}: 读取失败（{exc.__class__.__name__}）")
            continue
        parts.append({"type": "input_audio", "input_audio": {"data": data, "format": _AUDIO_FORMAT[suffix]}})
    return parts, notes

# 压缩摘要的 state_snapshot 结构节（与 core/prompts/compress.md 模板一一对应；程序按节解析校验）
_SNAPSHOT_SECTIONS = (
    "primary_request_and_intent",
    "key_technical_concepts",
    "files_and_code_sections",
    "errors_and_fixes",
    "problem_solving",
    "all_user_messages",
    "pending_tasks",
    "current_work",
    "next_step",
)

# 摘要必须携带的任务状态节：缺少任一项说明压缩丢掉了后续执行所需信息
_REQUIRED_SNAPSHOT_SECTIONS = (
    "primary_request_and_intent",
    "current_work",
    "next_step",
)

_COMPRESS_RETRY_HINT = (
    "\n\n注意：上一次输出无法被程序解析为 <state_snapshot> 结构，或缺少必需节。"
    "请重新输出：先 <analysis> 草稿，随后严格按模板输出 <state_snapshot> XML，"
    "XML 之外不要有任何文字（也不要代码围栏）。"
)


class SummaryCallError(RuntimeError):
    """摘要模型调用失败；压缩据此直接记失败，不再重试"""


def summary_llm_fn(llm) -> Callable[[str], str]:
    """把 llm.chat 包装成压缩用的 llm_fn；接口报错时抛 SummaryCallError，避免空串触发重试"""
    def call(prompt: str) -> str:
        result = llm.chat([{"role": "user", "content": prompt}]) or {}
        if result.get("error"):
            raise SummaryCallError(str(result["error"]))
        return result.get("content", "") or ""
    return call


def parse_state_snapshot(text: str) -> Optional[dict]:
    """解析压缩模型输出的 <state_snapshot> 结构；返回 {"sections": dict, "xml": str} 或 None

    剥除首尾代码围栏与 <analysis> 草稿块（参考 qwen-code 的草稿-定稿两段式）；
    至少 3 个节非空才认定有效——防止模型原样回显模板注释产出的空壳结构。
    """
    if not text or not text.strip():
        return None
    cleaned = re.sub(r"^\s*```[a-zA-Z]*\s*", "", text.strip())
    cleaned = re.sub(r"\s*```\s*$", "", cleaned)
    cleaned = re.sub(r"<analysis>.*?</analysis>", "", cleaned, flags=re.DOTALL)
    match = re.search(r"<state_snapshot>.*?</state_snapshot>", cleaned, flags=re.DOTALL)
    if not match:
        return None
    xml = match.group(0).strip()
    sections = {}
    for tag in _SNAPSHOT_SECTIONS:
        sm = re.search(rf"<{tag}>(.*?)</{tag}>", xml, flags=re.DOTALL)
        sections[tag] = sm.group(1).strip() if sm else ""
    if sum(1 for v in sections.values() if v) < 3:
        return None
    return {"sections": sections, "xml": xml}


def parse_required_snapshot(text: str) -> Optional[dict]:
    """解析摘要并校验必需的任务状态节；缺节视为不可用，避免压缩后丢失当前工作"""
    structured = parse_state_snapshot(text)
    if structured is None:
        return None
    if any(not structured["sections"].get(tag) for tag in _REQUIRED_SNAPSHOT_SECTIONS):
        return None
    return structured

# 会话级记忆单例，由 main 初始化
_session: Optional["Memory"] = None
_SESSION_OVERRIDE = threading.local()
_MEMORY_SESSION_OVERRIDE = threading.local()


@contextmanager
def bind_session(session):
    """在后台工具线程内绑定其启动时的会话，避免全局活动会话变化后误写新会话。"""
    previous = getattr(_SESSION_OVERRIDE, "value", None)
    _SESSION_OVERRIDE.value = session
    try:
        yield
    finally:
        _SESSION_OVERRIDE.value = previous


@contextmanager
def bind_memory_session(session):
    """仅给长期记忆工具（write/update/delete_memory）绑定会话：Agent 节点的独立
    上下文里记忆写目标必须是只读节点会话，不能落到可写的主会话；其他工具（计划/
    步骤工件等）仍走 get_session 路由到显示会话。"""
    previous = getattr(_MEMORY_SESSION_OVERRIDE, "value", None)
    _MEMORY_SESSION_OVERRIDE.value = session
    try:
        yield
    finally:
        _MEMORY_SESSION_OVERRIDE.value = previous


def get_memory_session() -> Optional["Memory"]:
    """记忆工具的会话解析：线程记忆绑定 > 线程会话绑定 > 全局会话"""
    return getattr(_MEMORY_SESSION_OVERRIDE, "value", None) or get_session()


def init_session(config, project_identity_data: Optional[dict] = None) -> "Memory":
    """初始化全局记忆会话"""
    global _session
    _session = Memory(config, project_identity=project_identity_data)
    try:
        session_store.prune_unused_sessions(_session.sessions_dir)
    except Exception as exc:
        log.warn("未使用会话清理失败: %r", exc)
    hooks.collect_hook(
        "session_start",
        {
            "project_id": getattr(_session, "project_id", ""),
            "session_id": getattr(_session, "session_id", ""),
            "workspace": str(getattr(_session, "workspace", "") or ""),
        },
    )
    return _session


def get_session() -> Optional["Memory"]:
    """获取当前线程绑定的会话，否则返回活动记忆会话"""
    return getattr(_SESSION_OVERRIDE, "value", None) or _session


def conv_block_bounds(messages: List[dict], idx: int) -> tuple:
    """消息 idx 所在"原子块"的闭区间 [start, end]：树回退的切割边界。

    - user/普通 assistant（无 tool_calls）：块就是自己
    - assistant(tool_calls)：向后吞掉连续 role=tool 结果（tool_call/tool_result 配对
      不可拆——截在中间 API 会因孤儿 tool 消息报错）
    - role=tool：向前归属其 assistant(tool_calls) 父块（同上再向后吞）
    假设 tool 结果紧跟其 assistant 消息（本项目的记录顺序）。
    """
    n = len(messages)
    if idx < 0 or idx >= n:
        return (idx, idx)
    start = end = idx
    if str(messages[idx].get("role")) == "tool":
        # 向前越过连续 tool 结果，归属紧邻的 assistant(tool_calls) 父块
        start = idx
        while start > 0 and str(messages[start - 1].get("role")) == "tool":
            start -= 1
        if start > 0:
            prev = messages[start - 1]
            if str(prev.get("role")) == "assistant" and prev.get("tool_calls"):
                start -= 1
    if str(messages[start].get("role")) == "assistant" and messages[start].get("tool_calls"):
        end = start
        while end + 1 < n and str(messages[end + 1].get("role")) == "tool":
            end += 1
    return (start, end)


class Memory:
    """Agent 记忆：消息、计划、步骤、长期记忆（md）"""

    def __init__(self, config, project_identity: Optional[dict] = None, isolated: bool = False):
        self.config = config
        # 隔离会话（后台工作流实例）：不动全局文件台账、不迁移/写记忆文件，
        # 长期记忆只读（save_longterm 拒写）——避免后台实例污染主会话状态
        self.memory_readonly = isolated
        memory_cfg = config.data.get("memory", {})
        self.longterm_path = _ROOT / memory_cfg.get("longterm_path", "data/memory.json")
        longterm_dir = memory_cfg.get("longterm_dir") or "data/memory"
        self.memory_dir = Path(longterm_dir) if Path(longterm_dir).is_absolute() else _ROOT / longterm_dir
        self.agent_md_path = self.memory_dir / "Agent.md"
        self.projects_dir = self.memory_dir / "Projects"
        self.project_identity = project_identity or {}
        self.project_id = self.project_identity.get("project_id") or ""
        self.workspace = Path(self.project_identity.get("workspace_path") or Path.cwd()).resolve()
        self.project_md_path = (
            self.projects_dir / f"{self.project_id}.md" if self.project_id else self.projects_dir / "_default.md"
        )
        self.auto_compress = memory_cfg.get("auto_compress", True)
        # 阈值与目标水位都限制在 (0,1]，避免异常配置导致永不触发或目标超过窗口
        self.compress_threshold = min(max(float(memory_cfg.get("compress_threshold", 0.8)), 0.1), 1.0)
        # 压缩管线：尾段保留预算（最近轮次原文）与摘要硬上限；连续失败熔断计数
        self.compress_keep_recent_tokens = int(memory_cfg.get("compress_keep_recent_tokens", 16384))
        self.compress_summary_max_tokens = int(memory_cfg.get("compress_summary_max_tokens", 10240))
        # 摘要软目标比例与压缩目标水位：目标水位用于动态收紧尾段预算
        self.compress_summary_ratio = max(0.01, float(memory_cfg.get("compress_summary_ratio", 0.06)))
        self.compress_target_ratio = min(max(float(memory_cfg.get("compress_target_ratio", 0.45)), 0.1), 0.95)
        self._compress_fail_streak = 0
        self._compress_noop_fingerprint = ""
        # usage 校准：API 真实 prompt_tokens / 本地估算 的滑动窗口比值（上限8条），
        # 压缩/维护/驱逐的水位判断统一乘该校正系数；模型切换即清空（分词器随模型变）
        self._calib_ratios: List[float] = []
        self._calib_model = ""
        # 上下文管理（core/toolstore.py）：白名单/预算/行内限额/回合末剥离保护
        ctx_cfg = config.data.get("context", {})
        self.tool_whitelist = set(ctx_cfg.get("tool_whitelist") or [])
        self.whitelist_budget_tokens = int(ctx_cfg.get("whitelist_budget_tokens", 32768))
        self.inline_limit_tokens = int(ctx_cfg.get("inline_limit_tokens", 4096))
        self.large_tools = set(ctx_cfg.get("large_tools") or ["read", "write", "edit_file"])
        self.inline_limit_tokens_large = int(ctx_cfg.get("inline_limit_tokens_large", 4096))
        self.inline_limit_tokens_read = int(ctx_cfg.get("inline_limit_tokens_read") or 0)
        self.strip_keep_recent = int(ctx_cfg.get("strip_keep_recent", 6))
        self.aggressive_optimization = ctx_mode_of(config) == CTX_MODE_EXTREME
        self.aggressive_keep_tool_rounds = int(ctx_cfg.get("aggressive_keep_tool_rounds", 12))
        self.mid_turn_maintenance_enabled = bool(ctx_cfg.get("mid_turn_maintenance", True))
        self.mid_turn_keep_tool_rounds = int(ctx_cfg.get("mid_turn_keep_tool_rounds", 12))
        self.mid_turn_keep_reads_per_file = int(ctx_cfg.get("mid_turn_keep_reads_per_file", 3))
        self.mid_turn_keep_thinking_rounds = int(ctx_cfg.get("mid_turn_keep_thinking_rounds", 3))
        # 完整请求预算：窗口扣除输出预留与安全余量后的输入上限
        self.request_safety_tokens = int(ctx_cfg.get("request_safety_tokens", 2048))
        # 工具结果折叠时保留的头尾摘要字符数；0=只保留指针
        self.strip_digest_chars = int(ctx_cfg.get("strip_digest_chars", 200))
        # 激进模式下每个文件保留的不同读取范围数
        self.aggressive_keep_reads_per_file = int(ctx_cfg.get("aggressive_keep_reads_per_file", 3))
        self._sync_image_cfg(ctx_cfg)
        self._sync_strip_cfg(ctx_cfg)
        if not isolated:
            toolstore.ledger_reset()  # 文件台账是会话级 RAM 状态，新会话从零开始
        self.sessions_dir = session_store.sessions_dir(config, self.project_id)
        self.session_id = session_store.new_session_id()
        self.session_created_at = datetime.now().isoformat(timespec="seconds")
        self.session_title = ""
        self.revision = 0
        self.cleared_at = ""
        self.activated_tools: List[str] = []
        self._context_reset = None
        self._llm_fn: Optional[Callable[[str], str]] = None
        self._dirty = False  # 有未落盘变更（自动保存节流门控，save_session 成功后复位）
        # 出站序列化缓存：消息 id → (消息对象, 修订计数, 映射结果)；对象修订号（_rev）在
        # 剥离/参数压缩/思考打标等就地改写时递增，未变化的历史命中缓存免重复 json 解析
        self._api_cache: Dict[int, tuple] = {}
        self.messages: List[dict] = []
        self.plan = {
            "title": "",
            "complexity": "low",
            "content": "",
            "status": "empty",
        }
        self.steps: List[dict] = []
        self.longterm = self._load_longterm()
        self._ensure_md_files()
        if not isolated:
            self._migrate_legacy_json()
            self.migrate_legacy_memory_files()
            # 系统提示词库初始化与旧人格迁移（含 memory/global/Persona.md 移出记忆注入）
            prompt_loader.ensure_system_prompt_library(config)
        self.ensure_memory_notice()
        log.info(
            "记忆会话已初始化: Agent.md=%s 项目记忆=%s 自动压缩=%s 阈值=%.0f%%",
            self.agent_md_path,
            self.project_md_path,
            self.auto_compress,
            self.compress_threshold * 100,
        )

    def _memory_dir(self) -> Path:
        return self.memory_dir

    def _load_longterm(self) -> dict:
        """读取长期记忆；优先 md，兼容旧 memory.json"""
        external = hooks.call_user_participating(
            "memory_read",
            {
                "path": str(self.longterm_path),
                "agent_md_path": str(self.agent_md_path),
                "project_md_path": str(self.project_md_path),
            },
            default=None,
        )
        if isinstance(external, dict) and external.get("memory"):
            log.debug("长期记忆来自外部接口")
            return external["memory"]
        data = {"facts": [], "project_notes": [], "updated_at": ""}
        if self.longterm_path.exists():
            raw = self.longterm_path.read_text(encoding="utf-8").strip()
            if raw:
                try:
                    loaded = json.loads(raw)
                    if isinstance(loaded, dict):
                        data.update(loaded)
                except json.JSONDecodeError as e:
                    log.error("长期记忆 JSON 解析失败 %s: %s", self.longterm_path, e)
        return data

    def _ensure_md_files(self) -> None:
        """只保证记忆目录存在：项目记忆按关键词落在 Projects/{pid}/，不再预建单文件"""
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)

    def _migrate_legacy_json(self) -> None:
        """旧 memory.json 的 facts/notes 迁入记忆文件

        已落入文件的条目同步从内存清除，防止 save_longterm 把它们原样写回
        memory.json（否则下次启动重复注入，md 文件永远无法退役）；有残留则
        保留待下次启动重试，不丢数据。"""
        facts = self.longterm.get("facts") or []
        notes = self.longterm.get("project_notes") or []
        if not facts and not notes:
            return
        facts_left = list(facts)
        global_dir = self.memory_dir_for("global")
        global_agent_path = (global_dir / "Agent.md") if global_dir else None
        if facts and global_agent_path is not None:
            try:
                text = global_agent_path.read_text(encoding="utf-8") if global_agent_path.exists() else ""
            except OSError:
                text = ""
            if "## 用户偏好" not in text:
                text = text.rstrip() + "\n\n## 用户偏好\n"
            for f in facts:
                line = f"- {f}"
                if line not in text:
                    text = text.replace("## 用户偏好", f"## 用户偏好\n{line}", 1)
            global_agent_path.parent.mkdir(parents=True, exist_ok=True)
            global_agent_path.write_text(text, encoding="utf-8")
            facts_left = []
        notes_left = list(notes)
        project_dir = self.memory_dir_for("project")
        if notes and project_dir is not None:
            project_dir.mkdir(parents=True, exist_ok=True)
            for note in notes:
                key = self.sanitize_keyword(str(note).splitlines()[0]) or "migrated"
                path = project_dir / f"{key}.md"
                try:
                    if not path.exists():
                        path.write_text(str(note), encoding="utf-8")
                    notes_left.remove(note)
                except OSError as e:
                    log.warn("迁移项目笔记失败 %s: %s", path, e)
        if not facts_left and not notes_left:
            backup = self.longterm_path.with_suffix(".json.bak")
            try:
                self.longterm_path.replace(backup)
                log.info("旧 memory.json 已迁移并备份: %s", backup)
            except OSError:
                log.warn("memory.json 备份失败")
        self.longterm["facts"] = facts_left
        self.longterm["project_notes"] = notes_left

    def save_longterm(self, external_handler=None) -> None:
        """写入长期记忆（md 为事实来源；json 仅作兼容快照）；隔离会话拒写（防后台实例污染全局记忆）"""
        if self.memory_readonly:
            log.debug("隔离会话拒绝写入长期记忆")
            return
        self.longterm["updated_at"] = datetime.now().isoformat(timespec="seconds")
        payload = {
            "memory": self.longterm,
            "path": str(self.longterm_path),
            "agent_md_path": str(self.agent_md_path),
            "project_md_path": str(self.project_md_path),
        }
        hooks.call_user_participating("memory_write", payload, handler=external_handler)
        self.longterm_path.parent.mkdir(parents=True, exist_ok=True)
        self.longterm_path.write_text(
            json.dumps(self.longterm, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._ensure_md_files()
        log.debug("长期记忆已保存: md=%s", self.agent_md_path)

    def read_agent_md(self) -> str:
        try:
            return self.agent_md_path.read_text(encoding="utf-8") if self.agent_md_path.exists() else ""
        except OSError:
            return ""

    def read_project_md(self) -> str:
        try:
            return self.project_md_path.read_text(encoding="utf-8") if self.project_md_path.exists() else ""
        except OSError:
            return ""

    def add_message(self, role: str, content: str, **extra) -> dict:
        """追加一条消息，extra 可含 type/tool_name/tool_call_id/tool_calls"""
        # 注入消息（协作收件箱/后台通知回填）不参与标题派生，也不算"第一条用户消息"：
        # 否则标题会被 [协作通知/信息板] 类噪音占掉，且真实首条输入再无机会派生标题
        is_first_user_message = role == "user" and not extra.get("injected") and not any(
            item.get("role") == "user" and not item.get("injected") for item in self.messages
        )
        if is_first_user_message and not self.session_title:
            if isinstance(content, str):
                title_text = content
            elif isinstance(content, list):
                title_text = " ".join(
                    str(part.get("text") or "")
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                )
            else:
                title_text = ""
            self.session_title = self._clip_title(" ".join(title_text.split()))
        message = {"role": role, "content": content}
        message.update(extra)
        # 回合打标：写入时若处于活跃回合则焊入不可变 turn_id——压缩后位置序号漂移，
        # 失败回合截断与树回退的快照联动都按 turn_id 锚定而非位置
        if "turn_id" not in extra:
            active = getattr(self, "active_turn_id", "") or ""
            if active:
                message["turn_id"] = active
        # 用户消息补充（RAG 召回/情绪提示等）写入时焊死为 user_supplement 字段：
        # 字节从此冻结，会话历史保持前缀缓存友好；出站时由 _api_session_item 拼进
        # content 的 <system> 块，存档与 UI 只见原始 content。插话/通知与隔离会话不焊。
        if role == "user" and not extra.get("injected") and not self.memory_readonly:
            supplement = self._collect_user_supplement(content)
            if supplement:
                message["user_supplement"] = supplement
        self.messages.append(message)
        self._dirty = True
        # message_added 观察链：外部同步/转发方消费（content 可能为多模态数组）；
        # 处理函数异常已在 hooks 内隔离，处理函数内不得再写会话消息（会递归）；
        # 隔离会话（工作流实例/节点上下文）不广播——内部交接内容不是用户消息
        if not self.memory_readonly:
            hooks.collect_hook("message_added", {"role": role, "content": content, **extra})
        # 插话与子代理通知不算新用户回合，否则熔断会在回合中途被清零
        if role == "user" and not extra.get("injected"):
            self._compress_noop_fingerprint = ""
            if self._compress_fail_streak:
                # 新用户回合复位压缩熔断：上轮的 API 故障可能已恢复，重试频率限制为每回合一轮
                self._compress_fail_streak = 0
                log.debug("新用户回合，压缩熔断计数复位")
        log.debug(
            "消息追加: role=%s type=%s call_id=%s 当前%d条",
            role,
            extra.get("type") or "-",
            extra.get("tool_call_id") or "-",
            len(self.messages),
        )
        return message

    def _collect_user_supplement(self, content) -> str:
        """收集用户消息补充文本（RAG 主动召回/情绪提示等插件贡献）

        user_message_supplement 观察链在消息写入时触发一次，结果焊死进消息字段，
        此后字节冻结——前缀缓存按字节比对，召回内容随消息走就不会再炸历史缓存。
        多模态数组取文本片段作为召回依据。处理函数异常已在 hooks 内隔离；
        重入防护：处理函数内再写 user 消息会递归触发本钩，直接放弃该次收集。"""
        if getattr(self, "_collecting_user_supplement", False):
            return ""
        self._collecting_user_supplement = True
        try:
            texts = [
                t for t in hooks.collect_hook(
                    "user_message_supplement",
                    {
                        "project_id": self.project_id,
                        "session_id": self.session_id,
                        "user_message": content_text(content),
                    },
                )
                if isinstance(t, str) and t.strip()
            ]
        except Exception as e:
            log.warn("用户消息补充收集失败: %s", e)
            return ""
        finally:
            self._collecting_user_supplement = False
        return "\n".join(texts)

    # ----- 分类记忆（多 md 文件） -----
    # global/{功能}.md 全局记忆：每个文件可追加多条记忆，启动时全量注入；
    # Projects/{pid}/{关键词}.md 项目记忆：仅注入关键词索引，正文按需 read_memory；
    # 旧单文件（data/memory/Agent.md、Projects/{pid}.md）启动时归并、拆分（.bak 留存）

    KEYWORD_MAX_LEN = 40

    @staticmethod
    def sanitize_keyword(keyword) -> str:
        """关键词清洗为合法文件名：非法字符替换为 -、空白折叠、去首尾点、截断"""
        cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]', "-", str(keyword or ""))
        cleaned = re.sub(r"\s+", "-", cleaned).strip().strip(".")
        return cleaned[: Memory.KEYWORD_MAX_LEN]

    def memory_dir_for(self, mtype: str) -> Optional[Path]:
        """关键词记忆目录：global=memory/global，project=Projects/{pid}"""
        if mtype == "global":
            return self.memory_dir / "global"
        if mtype == "project":
            return self.projects_dir / (self.project_id or "_default")
        return None

    def list_memory_keywords(self, mtype: str) -> List[str]:
        d = self.memory_dir_for(mtype)
        if d is None or not d.exists():
            return []
        return sorted(p.stem for p in d.glob("*.md"))

    def read_memory_file(self, mtype: str, keyword: str) -> Optional[str]:
        d = self.memory_dir_for(mtype)
        key = self.sanitize_keyword(keyword)
        if d is None or not key:
            return None
        path = d / f"{key}.md"
        if not path.exists():
            return None
        try:
            return path.read_text(encoding="utf-8")
        except OSError as e:
            log.warn("读取记忆失败 %s: %s", path, e)
            return None

    def write_memory_file(self, mtype: str, keyword: str, content) -> tuple:
        """创建或追加记忆；全局按功能文件追加，项目仍按关键词新建"""
        if self.memory_readonly:
            return "readonly", ""
        d = self.memory_dir_for(mtype)
        key = self.sanitize_keyword(keyword)
        if d is None or not key:
            return "invalid", ""
        path = d / f"{key}.md"
        try:
            d.mkdir(parents=True, exist_ok=True)
            if mtype == "global" and path.exists():
                existing = path.read_text(encoding="utf-8").rstrip()
                entry = str(content or "").strip()
                if entry and entry not in existing:
                    path.write_text(existing + "\n\n" + entry + "\n", encoding="utf-8")
                return "appended", key
            if path.exists():
                return "exists", key
            path.write_text(str(content or ""), encoding="utf-8")
        except OSError as e:
            log.error("写入记忆失败 %s: %s", path, e)
            return "error", key
        log.info("写入记忆(%s): %s -> %s", mtype, key, path)
        return "created", key

    def update_memory_file(self, mtype: str, keyword: str, content, new_keyword: str = "") -> tuple:
        """更新内容/改名；全局记忆按节合并（未提及的章节保留）；
        返回 (status, key)，status: ok/missing/conflict/invalid/error"""
        if self.memory_readonly:
            return "readonly", ""
        d = self.memory_dir_for(mtype)
        key = self.sanitize_keyword(keyword)
        if d is None or not key:
            return "invalid", ""
        path = d / f"{key}.md"
        if not path.exists():
            return "missing", key
        new_key = self.sanitize_keyword(new_keyword) if new_keyword else ""
        text = str(content or "")
        if mtype == "global":
            try:
                text = self._merge_memory_sections(path.read_text(encoding="utf-8"), text)
            except OSError as e:
                log.warn("全局记忆读取失败，按整体覆盖处理 %s: %s", path, e)
        try:
            if new_key and new_key != key:
                target = d / f"{new_key}.md"
                if target.exists():
                    return "conflict", new_key
                path.write_text(text, encoding="utf-8")
                path.rename(target)
                log.info("记忆已更新并改名(%s): %s -> %s", mtype, key, new_key)
                return "ok", new_key
            path.write_text(text, encoding="utf-8")
        except OSError as e:
            log.error("更新记忆失败 %s: %s", path, e)
            return "error", key
        log.info("记忆已更新(%s): %s", mtype, key)
        return "ok", key

    @staticmethod
    def _merge_memory_sections(existing: str, incoming: str) -> str:
        """全局记忆按 '## 节' 合并：只替换新内容里出现的同名节，其余节原样保留。

        新内容不含二级标题（单主题短文件）时按整体覆盖，保持旧有语义。
        """
        if not existing.strip():
            return incoming
        blocks = re.findall(r"^##[ \t]+(.+?)[ \t]*$(.*?)(?=^##[ \t]+|\Z)", incoming, flags=re.M | re.DOTALL)
        if not blocks:
            return incoming
        merged = existing.rstrip() + "\n"
        for name, body in blocks:
            section = f"## {name}\n{body.strip()}\n\n"
            pattern = re.compile(rf"^##[ \t]+{re.escape(name)}[ \t]*$.*?(?=^##[ \t]+|\Z)", flags=re.M | re.DOTALL)
            if pattern.search(merged):
                merged = pattern.sub(lambda _match: section, merged, count=1)
            else:
                merged = merged.rstrip() + "\n\n" + section
        return merged.rstrip() + "\n"

    def delete_memory_file(self, mtype: str, keyword: str) -> tuple:
        """删除关键词记忆；返回 (status, key)，status: deleted/missing/invalid/error"""
        if self.memory_readonly:
            return "readonly", ""
        d = self.memory_dir_for(mtype)
        key = self.sanitize_keyword(keyword)
        if d is None or not key:
            return "invalid", ""
        path = d / f"{key}.md"
        if not path.exists():
            return "missing", key
        try:
            path.unlink()
        except OSError as e:
            log.error("删除记忆失败 %s: %s", path, e)
            return "error", key
        log.info("删除关键词记忆(%s): %s", mtype, key)
        return "deleted", key

    @staticmethod
    def _parse_legacy_md_entries(text: str) -> List[str]:
        """旧长文按 '- ' 列表项拆条目（# 标题/空行切断段落）；
        无列表项但有实质正文段落时整文单条目兜底（纯标题空模板不迁移）"""
        entries: List[str] = []
        cur: List[str] = []
        has_body = False
        for line in (text or "").splitlines():
            s = line.strip()
            if s.startswith("- "):
                if cur:
                    entries.append("\n".join(cur).strip())
                    cur = []
                entries.append(s[2:].strip())
                has_body = True
            elif s.startswith("#") or not s:
                if cur:
                    entries.append("\n".join(cur).strip())
                    cur = []
            else:
                cur.append(s)
                has_body = True
        if cur:
            entries.append("\n".join(cur).strip())
        if not entries and has_body and (text or "").strip():
            entries = [text.strip()]
        return [e for e in entries if e]

    @staticmethod
    def _free_backup_path(source: Path) -> Path:
        """源文件退役备份名：同名 .bak 已存在时追加序号，避免旧备份永久阻塞退役"""
        backup = source.with_name(source.name + ".bak")
        index = 1
        while backup.exists():
            index += 1
            backup = source.with_name(f"{source.name}.{index}.bak")
        return backup

    def migrate_legacy_memory_files(self) -> None:
        """退役旧记忆单文件：旧全局 Agent.md 归并进 global/Agent.md，旧项目 md 拆分进关键词目录（源文件以 .bak 留存）。"""
        global_dir = self.memory_dir_for("global")
        if global_dir is not None and self.agent_md_path.exists():
            target = global_dir / "Agent.md"
            try:
                text = self.agent_md_path.read_text(encoding="utf-8").strip()
                if text:
                    global_dir.mkdir(parents=True, exist_ok=True)
                    existing = target.read_text(encoding="utf-8").strip() if target.exists() else ""
                    merged = existing or "# Agent 长期记忆（全局）"
                    if text not in merged:
                        merged += "\n\n" + text
                    target.write_text(merged.rstrip() + "\n", encoding="utf-8")
                self.agent_md_path.rename(self._free_backup_path(self.agent_md_path))
                log.info("旧全局记忆已归并: %s -> %s", self.agent_md_path, target)
            except OSError as e:
                log.warn("旧全局记忆迁移失败，源文件保留 %s: %s", self.agent_md_path, e)

        path = self.project_md_path
        if not path.exists():
            return
        project_dir = self.memory_dir_for("project")
        if project_dir is None or (project_dir.exists() and any(project_dir.glob("*.md"))):
            return
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            log.warn("旧记忆读取失败 %s: %s", path, e)
            return
        entries = self._parse_legacy_md_entries(text)
        if not entries:
            return
        project_dir.mkdir(parents=True, exist_ok=True)
        for item in entries:
            base = self.sanitize_keyword(item.splitlines()[0]) if item else ""
            key = base or "migrated"
            n = 1
            while (project_dir / f"{key}.md").exists():
                n += 1
                key = f"{base or 'migrated'}-{n}"
            try:
                (project_dir / f"{key}.md").write_text(item, encoding="utf-8")
            except OSError as e:
                log.warn("迁移项目记忆写入失败 %s: %s", key, e)
        backup = self._free_backup_path(path)
        try:
            path.rename(backup)
            log.info("旧项目记忆已迁移: %s -> %s（%d 条）", path, project_dir, len(entries))
        except OSError as e:
            log.warn("旧项目记忆备份失败 %s: %s", path, e)

    def ensure_memory_notice(self) -> None:
        """会话树注入全局记忆清单提示（幂等）：替换旧提示保持清单最新；无全局记忆不显示"""
        keywords = self.list_memory_keywords("global")
        if not keywords:
            return
        content = f"[已注入全局记忆文件 {len(keywords)} 个：{'、'.join(keywords)}]"
        for m in self.messages:
            if m.get("role") == "system" and str(m.get("content") or "").startswith("[已注入全局记忆"):
                m["content"] = content
                return
        self.add_message("system", content, type="help")

    def set_plan(self, title: str, content: str, complexity: str = "medium") -> dict:
        """更新任务计划"""
        self.plan = {
            "title": title,
            "complexity": complexity,
            "content": content,
            "status": "draft",
        }
        log.info("计划已设置: %s（复杂度=%s，%d字）", title, complexity, len(content))
        return self.plan

    def update_plan_status(self, status: str) -> None:
        self.plan["status"] = status
        log.debug("计划状态: %s", status)

    def set_steps(self, steps: List[Union[str, dict]]) -> None:
        """整体替换步骤列表（str 项归一化为 pending 状态 dict）"""
        normalized = []
        for index, item in enumerate(steps, start=1):
            if isinstance(item, str):
                normalized.append({"id": index, "title": item, "status": "pending", "detail": ""})
            else:
                step = dict(item)
                step.setdefault("id", index)
                step.setdefault("status", "pending")
                step.setdefault("detail", "")
                step.setdefault("title", step.get("name", f"步骤{index}"))
                normalized.append(step)
        self.steps = normalized
        log.info("步骤已设置: %d步", len(steps))

    def update_step_status(self, step_id: int, status: str, detail: str = "") -> Optional[dict]:
        """更新单步状态；用户参与型可挂 step_update 扩展点"""
        target = None
        for step in self.steps:
            if step.get("id") == step_id:
                step["status"] = status
                if detail:
                    step["detail"] = detail
                target = step
                break
        if target is None:
            log.warn("步骤状态更新失败，步骤不存在: id=%s status=%s", step_id, status)
        else:
            log.debug("步骤%d状态: %s %s", step_id, status, detail or "")
        if target is not None:
            hooks.call_user_participating("step_update", {"step": target}, default=None)
        return target

    def set_llm_fn(self, fn: Optional[Callable[[str], str]]) -> None:
        """注入上下文压缩用的 LLM 调用，供 build_messages 循环内自动压缩"""
        self._llm_fn = fn

    def estimate_token_chars(self) -> int:
        """粗估当前消息占用字符数（仅作 fallback，不直接与 token 阈值比较）"""
        total = 0
        for message in self.messages:
            total += len(content_text(message.get("content")))
        return total

    def estimate_context_tokens(self) -> int:
        """当前上下文 token 估计：优先 tiktoken，不可用时按字符粗折算"""
        return self._count_tokens(self.messages)

    # ----- 工具调用记录管理（白名单保留 / 回合末剥离 / 结果外置磁盘） -----

    def _inline_cap(self, tool_name: str) -> int:
        """单条工具结果的行内 token 上限：读写类工具放宽，read 单独更宽"""
        read_cap = getattr(self, "inline_limit_tokens_read", 0)
        if tool_name == "read" and read_cap > 0:
            return read_cap
        if tool_name in self.large_tools:
            return self.inline_limit_tokens_large
        return self.inline_limit_tokens

    @staticmethod
    def _fallback_description(call: dict) -> str:
        """模型未传 description 时的兜底简明记录：工具名+参数摘要"""
        name = str(call.get("name") or "tool")
        args = call.get("arguments") or {}
        try:
            summary = json.dumps(args, ensure_ascii=False)
        except (TypeError, ValueError):
            summary = str(args)
        summary = " ".join(summary.split())
        if len(summary) > 80:
            summary = summary[:77] + "..."
        return f"{name}({summary})" if summary and summary != "{}" else name

    def add_tool_result(self, call: dict, content, images=None, audios=None) -> dict:
        """记录一次工具调用结果：description 随消息留档，行内超限部分立即外置磁盘并附回读指针；
        images/audios 为本地多模态文件路径列表，与正文一并落为 API 数组形态 content（外置只落文本）"""
        tool_name = str(call.get("name") or "")
        call_id = str(call.get("id") or call.get("tool_call_id") or "")
        description = str(call.get("description") or "").strip() or self._fallback_description(call)
        args = call.get("arguments")
        if not isinstance(args, dict):
            args = {}
        # 命令工具通过字符串附带元数据，显示文本仍兼容旧接口；摘要必须在行内截断前生成，
        # 否则外置后的 content 尾部只是回读指针，不是原始输出的末行。
        exit_code = getattr(content, "exit_code", None)
        exit_status = getattr(content, "exit_status", None)
        if exit_status is None:
            exit_status = "未知" if tool_name in ("execute_command", "run_program") else "不适用"
        output_text = getattr(content, "output_text", None)
        if not isinstance(content, str):
            content = content_text(content)
        digest_text = content if output_text is None else output_text
        result_digest = self._result_digest(digest_text, exit_code, exit_status)
        read_fingerprint = hashlib.sha256(content.encode("utf-8")).hexdigest() if tool_name == "read" else ""
        timeline_snapshot = None
        if tool_name in ("write_plan", "update_plan", "generate_steps", "update_step_status"):
            try:
                snapshot = json.loads(content)
            except (json.JSONDecodeError, ValueError):
                snapshot = None
            if tool_name in ("write_plan", "update_plan") and isinstance(snapshot, dict):
                timeline_snapshot = snapshot
            elif tool_name == "generate_steps" and isinstance(snapshot, list) and all(
                isinstance(step, dict) for step in snapshot
            ):
                timeline_snapshot = snapshot
            elif tool_name == "update_step_status" and isinstance(snapshot, dict):
                timeline_snapshot = snapshot
        self._sync_image_cfg()
        image_parts, image_notes = build_image_parts(images, self.image_max_edge)
        if image_notes:
            content = (content.rstrip() + "\n" if content.strip() else "") + "[图片说明] " + "；".join(image_notes)
        ctx_cfg = (getattr(self.config, "data", {}) or {}).get("context", {}) if self.config else {}
        audio_max_mb = max(1, int(ctx_cfg.get("audio_max_mb", _AUDIO_MAX_MB_DEFAULT) or _AUDIO_MAX_MB_DEFAULT))
        audio_parts, audio_notes = build_audio_parts(audios, audio_max_mb * 1024 * 1024)
        if audio_notes:
            content = (content.rstrip() + "\n" if content.strip() else "") + "[音频说明] " + "；".join(audio_notes)
        total_lines = len(content.splitlines())
        cap = self._inline_cap(tool_name)
        persist_path = None
        if toolstore.count_tokens_safe(content, getattr(self.config, "model_name", "")) > cap:
            persist_path = toolstore.persist(
                self.config, self.project_id, self.session_id,
                call_id, tool_name, args, description, content,
            )
            # 外置失败也必须截断，否则单条结果可能撑爆上下文窗口；
            # 头尾双段保留——命令输出的报错与结论几乎恒在末尾，纯头部截断等于丢关键信息
            model_name = getattr(self.config, "model_name", "")
            if tool_name == "read" and not image_parts and not audio_parts:
                preview = toolstore.slice_read_head(content, cap, model_name, str(args.get("file_path") or ""))
            else:
                preview = toolstore.slice_head_tail(content, cap, model_name)
            content = f"{preview}\n\n[{toolstore.pointer_line(persist_path, total_lines)}]"
        # 数组形态：text 块在前，多模态块随后
        media_parts = image_parts + audio_parts
        message_content: Union[str, list] = (
            [{"type": "text", "text": content}] + media_parts if media_parts else content
        )
        extra = {
            "type": "tool",
            "tool_name": tool_name,
            "tool_call_id": call_id,
            "description": description,
            "exit_code": exit_code,
            "exit_status": exit_status,
            "result_digest": result_digest,
        }
        if timeline_snapshot is not None:
            extra["timeline_snapshot"] = timeline_snapshot
        if tool_name == "read":
            file_path = str((args or {}).get("file_path") or "")
            if file_path:
                extra["file_path"] = file_path  # 随消息留档，供回合末剥离记录附新鲜度状态
                extra["read_offset"] = (args or {}).get("offset") or 0
                extra["read_limit"] = (args or {}).get("limit") or 0
                extra["read_fingerprint"] = read_fingerprint
                if image_parts or audio_parts:
                    extra["image_read"] = True  # 图片/音频读取不进台账，剥离时不附编辑新鲜度提示，按张数规则保护
                if audio_parts:
                    extra["audio_read"] = True
        message = self.add_message("tool", message_content, **extra)
        if persist_path is not None:
            message["persisted"] = True
            message["persist_path"] = str(persist_path)
            message["total_lines"] = total_lines
        return message

    def _context_cfg(self) -> dict:
        """context 配置节；config.data 异常形态时回落空 dict"""
        data = getattr(self.config, "data", None)
        context = data.get("context") if isinstance(data, dict) else None
        return context if isinstance(context, dict) else {}

    def _sync_image_cfg(self, ctx_cfg: Optional[dict] = None) -> None:
        """图片相关配置：保留张数、读图缩放长边、单图 token 估算（后者同步到 tokens 模块全局）"""
        if ctx_cfg is None:
            ctx_cfg = self._context_cfg()
        self.keep_recent_images = max(0, int(ctx_cfg.get("keep_recent_images", 3)))
        self.image_max_edge = max(0, int(ctx_cfg.get("image_max_edge", _IMAGE_MAX_EDGE)))
        tokenmod.IMAGE_TOKEN_ESTIMATE = max(0, int(ctx_cfg.get("image_token_estimate", tokenmod.IMAGE_TOKEN_ESTIMATE)))
        tokenmod.AUDIO_TOKEN_ESTIMATE = max(0, int(ctx_cfg.get("audio_token_estimate", tokenmod.AUDIO_TOKEN_ESTIMATE)))

    def _sync_strip_cfg(self, ctx_cfg: Optional[dict] = None) -> None:
        """剥离联动配置：调用参数压缩阈值、受保护项兜底驱逐开关"""
        if ctx_cfg is None:
            ctx_cfg = self._context_cfg()
        self.strip_call_args_min_chars = max(0, int(ctx_cfg.get("strip_call_args_min_chars", 512)))
        self.evict_protected_overflow = bool(ctx_cfg.get("evict_protected_overflow", True))

    def mid_turn_maintenance(self, emergency: bool = False) -> None:
        """回合中工具结果维护：每次 LLM 请求前收敛早期的工具输出，防止单回合内上下文无界膨胀

        保护集：
        - strip_keep_recent 指定的最近工具条数（read/write 在激进模式下不受此保护）
        - 最近 mid_turn_keep_tool_rounds 个工具轮（仅保护其中的非 read/write 结果，
          与回合末口径一致，探索性读写在窗口外允许被剥）
        - 每个文件最近 mid_turn_keep_reads_per_file 次 read
        - 当前回合（最后一条 user 之后）的 write/delete_file 结果
        白名单超预算的最老未保护结果同样外置。
        思考滑窗（mid_turn_keep_thinking_rounds）独立于上述保护集：只保留最近 N 条
        assistant 思考出站，更旧的打 thinking_stripped 标仅留档。
        emergency=True 为 413 兜底路径：standard 的冻结让位于救命，执行完整维护（含常规剥离）。"""
        if not self.messages:
            return
        ctx_cfg = (getattr(self.config, "data", None) or {}).get("context") or {}
        mode = ctx_mode_of(self.config)
        self.aggressive_optimization = mode == CTX_MODE_EXTREME
        self.mid_turn_maintenance_enabled = bool(ctx_cfg.get("mid_turn_maintenance", self.mid_turn_maintenance_enabled))
        if not self.mid_turn_maintenance_enabled and not emergency:
            return
        self.aggressive_keep_tool_rounds = int(ctx_cfg.get("aggressive_keep_tool_rounds", 12))
        self.mid_turn_keep_tool_rounds = int(ctx_cfg.get("mid_turn_keep_tool_rounds", self.mid_turn_keep_tool_rounds))
        self.mid_turn_keep_reads_per_file = int(ctx_cfg.get("mid_turn_keep_reads_per_file", self.mid_turn_keep_reads_per_file))
        self.mid_turn_keep_thinking_rounds = int(
            ctx_cfg.get("mid_turn_keep_thinking_rounds", self.mid_turn_keep_thinking_rounds)
        )
        self.tool_whitelist = set(ctx_cfg.get("tool_whitelist", self.tool_whitelist) or [])
        self.whitelist_budget_tokens = int(ctx_cfg.get("whitelist_budget_tokens", self.whitelist_budget_tokens))
        self.strip_keep_recent = int(ctx_cfg.get("strip_keep_recent", self.strip_keep_recent))
        self.strip_digest_chars = int(
            ctx_cfg.get("strip_digest_chars", getattr(self, "strip_digest_chars", 200))
        )
        self._sync_image_cfg(ctx_cfg)
        self._sync_strip_cfg(ctx_cfg)
        model = getattr(self.config, "model_name", "")
        # 思考滑窗不依赖工具记录：没有工具结果的回合同样要收敛历史思考
        self._mid_turn_strip_old_thinking()
        tool_indexes = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]
        if not tool_indexes:
            return
        protected = self._mid_turn_protected_tool_indexes(tool_indexes)
        protected_images = self._protected_image_indexes(tool_indexes)
        stripped = 0
        for index in tool_indexes:
            message = self.messages[index]
            if message.get("stripped"):
                continue
            tool_name = message.get("tool_name")
            if message.get("image_read"):
                # 图片只受张数规则保护（不吃尾部条数/白名单），超龄原图转摘要+路径
                if index not in protected_images and self._strip_tool_message(
                    message, prefix="已省略·较早音频" if message.get("audio_read") else "已省略·较早图片", force=True
                ):
                    stripped += 1
                continue
            # 回合中不做常规剥离：非图片结果的剥离延迟到回合末 finalize_turn
            # （回合边界缓存本就断开，零作废成本）；413 紧急兜底解除本限制——
            # 请求发不出去时收缩比缓存更重要
            if not emergency:
                continue
            if index in protected or tool_name in self.tool_whitelist:
                continue
            if self._strip_tool_message(message, prefix="已省略·超限收敛", force=True):
                stripped += 1
        evicted = self._evict_whitelist_overflow(model, protected_indexes=protected)
        args_compacted = self._compact_stale_call_args(protected)
        if stripped or evicted or args_compacted:
            log.info(
                "回合中维护: 剥离图片记录%d条 白名单外置%d条 参数压缩%d条（保护最近%d轮；每文件最近%d次读取）",
                stripped, evicted, args_compacted, self.mid_turn_keep_tool_rounds,
                self.mid_turn_keep_reads_per_file,
            )

    def _mid_turn_strip_old_thinking(self) -> None:
        """回合中思考滑窗：只保留最近 mid_turn_keep_thinking_rounds 条思考出站

        超出窗口的最旧思考打 thinking_stripped 标，_api_session_item 不再并回正文，
        原文仍在消息里供 UI 与会话存档查看。0 表示关闭本项滑窗。"""
        keep = max(0, self.mid_turn_keep_thinking_rounds)
        if keep == 0:
            return
        indexes = [
            i for i, m in enumerate(self.messages)
            if m.get("role") == "assistant" and m.get("thinking") and not m.get("thinking_stripped")
        ]
        stripped = 0
        for index in indexes[:-keep]:
            self.messages[index]["thinking_stripped"] = True
            self.messages[index]["_rev"] = int(self.messages[index].get("_rev") or 0) + 1
            stripped += 1
        if stripped:
            log.info("回合中维护: 思维链剥离%d条（保留最近%d条思考）", stripped, keep)

    def _mid_turn_protected_tool_indexes(self, tool_indexes: List[int]) -> set:
        """回合中保护集：最近工具轮内的非读写结果、每文件最近 N 次 read、
        当前回合的 write/delete_file，外加 strip_keep_recent 最近条数。"""
        protected = set()
        if self.strip_keep_recent > 0:
            protected.update(tool_indexes[-self.strip_keep_recent:])
        # 工具轮次：与 _aggressive_protected_tool_indexes 同口径，按 assistant tool_calls 计数
        round_indexes = []
        tool_to_round = {}
        current_round = None
        last_user_index = max(
            (i for i, message in enumerate(self.messages) if message.get("role") == "user"),
            default=-1,
        )
        # 读取记录按“文件 + 读取范围”分组：同一文件的不同片段各自保留最新一次，
        # 避免读了 1-100 行再读 500-600 行时前一段被误判为重复读取
        reads_by_file = {}
        for index, message in enumerate(self.messages):
            if message.get("role") == "assistant" and message.get("tool_calls"):
                current_round = len(round_indexes)
                round_indexes.append(index)
            elif message.get("role") == "tool":
                if current_round is not None:
                    tool_to_round[index] = current_round
                tool_name = message.get("tool_name")
                if index > last_user_index and tool_name in ("write", "delete_file"):
                    protected.add(index)
                # 图片读取不进按文件分组（每张图是不同文件，会各自成为"最新"而永久受保护），改由张数规则管
                if tool_name == "read" and message.get("file_path") and not message.get("image_read"):
                    path = os.path.normcase(os.path.normpath(str(message["file_path"])))
                    scope = (message.get("read_offset") or 0, message.get("read_limit") or 0)
                    reads_by_file.setdefault(path, {})[scope] = index
        keep_rounds = max(0, self.mid_turn_keep_tool_rounds)
        recent_rounds = set(range(max(0, len(round_indexes) - keep_rounds), len(round_indexes)))
        for index, round_index in tool_to_round.items():
            if round_index in recent_rounds and self.messages[index].get("tool_name") not in ("read", "write"):
                protected.add(index)
        keep_reads = max(0, self.mid_turn_keep_reads_per_file)
        for scopes in reads_by_file.values():
            protected.update(sorted(scopes.values())[-keep_reads:] if keep_reads else [])
        return protected

    def _protected_image_indexes(self, tool_indexes: List[int]) -> set:
        """全会话最近 keep_recent_images 张图片读取受保护；两种模式、回合中/回合末共用"""
        keep = max(0, int(getattr(self, "keep_recent_images", 3)))
        images = [i for i in tool_indexes if self.messages[i].get("image_read")]
        return set(images[-keep:]) if keep else set()

    def finalize_turn(self) -> None:
        """回合末工具结果维护：aggressive 模式按白名单/最近消息规则剥离；extreme 模式额外按
        工具轮次、read 文件路径和本轮 write 规则整理；standard 模式不做常规滑动剥离
        （历史字节冻结，仅图片超龄与白名单超预算两类批量兜底）。thinking 字段同样在回合末剥离。"""
        if not self.messages:
            return
        ctx_cfg = (getattr(self.config, "data", None) or {}).get("context") or {}
        mode = ctx_mode_of(self.config)
        self.aggressive_optimization = mode == CTX_MODE_EXTREME
        self.aggressive_keep_tool_rounds = int(ctx_cfg.get("aggressive_keep_tool_rounds", 12))
        self.tool_whitelist = set(ctx_cfg.get("tool_whitelist", self.tool_whitelist) or [])
        self.whitelist_budget_tokens = int(ctx_cfg.get("whitelist_budget_tokens", self.whitelist_budget_tokens))
        self.strip_keep_recent = int(ctx_cfg.get("strip_keep_recent", self.strip_keep_recent))
        self.strip_digest_chars = int(
            ctx_cfg.get("strip_digest_chars", getattr(self, "strip_digest_chars", 200))
        )
        self.aggressive_keep_reads_per_file = int(
            ctx_cfg.get("aggressive_keep_reads_per_file", getattr(self, "aggressive_keep_reads_per_file", 3))
        )
        self._sync_image_cfg(ctx_cfg)
        self._sync_strip_cfg(ctx_cfg)
        model = getattr(self.config, "model_name", "")
        tool_indexes = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]
        recent_tool_indexes = tool_indexes[-self.strip_keep_recent:] if self.strip_keep_recent > 0 else []
        protected = {
            index for index in recent_tool_indexes
            if not self.aggressive_optimization
            or self.messages[index].get("tool_name") not in ("read", "write")
        }
        aggressive_protected = set()
        if self.aggressive_optimization:
            aggressive_protected = self._aggressive_protected_tool_indexes(tool_indexes)
        protected_images = self._protected_image_indexes(tool_indexes)
        stripped = 0
        for index in tool_indexes:
            message = self.messages[index]
            if message.get("stripped"):
                continue
            tool_name = message.get("tool_name")
            if message.get("image_read"):
                # 图片只受张数规则保护（不吃尾部条数/白名单），全模式一致：原图驻留成本过高
                if index not in protected_images and self._strip_tool_message(
                    message, prefix="已省略·较早音频" if message.get("audio_read") else "已省略·较早图片", force=True
                ):
                    stripped += 1
                continue
            if mode == CTX_MODE_STANDARD:
                # standard：常规工具结果不做逐回合滑动剥离，历史字节冻结保缓存
                continue
            if self.aggressive_optimization and tool_name in ("read", "write"):
                if index in aggressive_protected:
                    continue
                prefix = "已省略·较早读取" if tool_name == "read" else "已省略·较早写入"
                if self._strip_tool_message(message, prefix=prefix, force=True):
                    stripped += 1
                continue
            if index in protected or index in aggressive_protected:
                continue
            if tool_name in self.tool_whitelist:
                continue
            if self._strip_tool_message(message, prefix="已省略"):
                stripped += 1
        evicted = self._evict_whitelist_overflow(
            model,
            protected_indexes=protected | aggressive_protected,
        )
        args_compacted = self._compact_stale_call_args(set(recent_tool_indexes))
        # 一旦本回合末已发生回溯改写（外置或参数压缩），顺手折叠较旧的重复 execute_command 大输出
        # 与过早的用户消息 RAG 补充，避免额外破一次缓存
        exec_folded = 0
        if evicted or args_compacted or mode != CTX_MODE_STANDARD:
            exec_folded = self._fold_stale_exec_outputs(set(recent_tool_indexes) | protected | aggressive_protected, model)
        supp_stripped = self._strip_old_user_supplements(keep_recent_users=2)
        think_stripped = 0
        for message in self.messages:
            if (
                message.get("role") == "assistant"
                and message.get("thinking")
                and not message.get("thinking_stripped")
            ):
                message["thinking_stripped"] = True
                message["_rev"] = int(message.get("_rev") or 0) + 1
                think_stripped += 1
        if args_compacted or exec_folded or supp_stripped:
            log.info("回合末维护: 调用参数压缩%d条 旧命令折叠%d条 早期补充剥离%d条", args_compacted, exec_folded, supp_stripped)
        if stripped or evicted or think_stripped:
            log.info(
                "回合末维护: 剥离工具记录%d条 白名单外置%d条 思维链剥离%d条（模式%d 保护最近%d条；激进保护%d轮）",
                stripped, evicted, think_stripped, mode, self.strip_keep_recent,
                self.aggressive_keep_tool_rounds if self.aggressive_optimization else 0,
            )

    def _aggressive_protected_tool_indexes(self, tool_indexes: List[int]) -> set:
        """保护最近工具调用轮、本轮 write，以及每个文件最新一次 read。"""
        if not tool_indexes:
            return set()
        round_indexes = []
        tool_to_round = {}
        current_round = None
        last_user_index = max(
            (i for i, message in enumerate(self.messages) if message.get("role") == "user"),
            default=-1,
        )
        current_write_indexes = set()
        # 读取记录按“文件 + 读取范围”分组：同范围只保留最新一次（含文件改动后的重读），
        # 不同范围各自保留，避免只保护最后一个片段；图片读取不入组，由张数规则管
        reads_by_file = {}
        for index, message in enumerate(self.messages):
            if message.get("role") == "assistant" and message.get("tool_calls"):
                current_round = len(round_indexes)
                round_indexes.append(index)
            elif message.get("role") == "tool":
                if current_round is not None:
                    tool_to_round[index] = current_round
                if index > last_user_index and message.get("tool_name") == "write":
                    current_write_indexes.add(index)
                if message.get("tool_name") == "read" and message.get("file_path") and not message.get("image_read"):
                    path = os.path.normcase(os.path.normpath(str(message["file_path"])))
                    scope = (message.get("read_offset") or 0, message.get("read_limit") or 0)
                    reads_by_file.setdefault(path, {})[scope] = index
        keep_rounds = max(0, self.aggressive_keep_tool_rounds)
        recent_rounds = set(range(max(0, len(round_indexes) - keep_rounds), len(round_indexes)))
        protected = {
            index for index, round_index in tool_to_round.items()
            if round_index in recent_rounds
        }
        protected = {
            index for index in protected
            if self.messages[index].get("tool_name") not in ("read", "write")
        }
        protected.update(current_write_indexes)
        keep_reads = max(0, int(getattr(self, "aggressive_keep_reads_per_file", 3)))
        for scopes in reads_by_file.values():
            protected.update(sorted(scopes.values())[-keep_reads:] if keep_reads else [])
        return protected

    def _result_digest(self, text: str, exit_code=None, exit_status="不适用") -> str:
        """结果摘要保存退出码及输出首末行，中间内容不进入摘要。

        字符上限只约束输出片段，退出码和省略标记独立保留；多行输出均分首末行预算，
        首行从开头截取、末行从结尾截取，单行不重复。没有真实退出码时明确标注状态。
        """
        status = str(exit_code) if exit_code is not None else exit_status
        prefix = f"退出码: {status}"
        limit = max(0, int(getattr(self, "strip_digest_chars", 200)))
        if limit <= 0:
            return prefix
        lines = str(text or "").splitlines()
        if not lines:
            return f"{prefix}；输出: [无输出]"
        first = " ".join(lines[0].split())
        if len(lines) == 1:
            if len(first) > limit:
                first = first[:limit] + "…[截断]"
            return f"{prefix}；输出: {first or '[空行]'}"
        last = " ".join(lines[-1].split())
        first_budget = min(len(first), (limit + 1) // 2)
        last_budget = min(len(last), limit - first_budget)
        first_budget = min(len(first), limit - last_budget)
        first_text = first[:first_budget] if first_budget else ""
        last_text = last[-last_budget:] if last_budget else ""
        if len(first) > first_budget:
            first_text += "…[截断]"
        if len(last) > last_budget:
            last_text = "…[截断]" + last_text
        parts = [prefix, f"首行: {first_text or '[空行]'}"]
        if len(lines) > 2:
            parts.append(f"…[省略中间{len(lines) - 2}行]…")
        parts.append(f"末行: {last_text or '[空行]'}")
        return "；".join(parts)

    def _strip_tool_message(self, message: dict, prefix: str, force: bool = False) -> bool:
        """把单条 tool 消息改写为简明记录（description+结果摘要+call_id+落盘路径）；返回是否改写"""
        content = message.get("content") or ""
        text = content_text(content)
        # 带图片/音频的记录不受短文本守卫保护
        if not force and len(text) < _CONCISE_CONTENT_CHARS and not count_media_parts(content):
            return False
        call = self._find_tool_call(str(message.get("tool_call_id") or ""))
        call_args = call.get("arguments") if call else None
        if not message.get("persisted"):
            path = toolstore.persist(
                self.config, self.project_id, self.session_id,
                str(message.get("tool_call_id") or ""),
                str(message.get("tool_name") or ""),
                call_args if isinstance(call_args, dict) else {},
                str(message.get("description") or ""), text,
            )
            if path is None:
                return False
            message["persisted"] = True
            message["persist_path"] = str(path)
            message["total_lines"] = len(text.splitlines())
        parts = [f"[{prefix}·{message.get('tool_name') or 'tool'}]"]
        if message.get("description"):
            parts.append(str(message["description"]))
        digest = message.get("result_digest")
        if digest is None:
            # 旧会话没有预存摘要；已外置的结果优先读取完整正文，不能把指针当作末行。
            source_text = text
            if message.get("persist_path"):
                source_text = toolstore.read_persisted_content(
                    self.config, self.project_id, self.session_id, message["persist_path"],
                )
            exit_status = "未知" if message.get("tool_name") in ("execute_command", "run_program") else "不适用"
            digest = self._result_digest(
                source_text, message.get("exit_code"), message.get("exit_status") or exit_status,
            )
        is_plain_read = (
            message.get("tool_name") == "read" and message.get("file_path") and not message.get("image_read")
        )
        if digest and not is_plain_read:
            parts.append(f"[结果摘要] {digest}")
        if is_plain_read:
            # read 剥离升级为路标而非摘要：行数+结构锚点+新鲜度+窄读指引。
            # 通用首末行摘要对代码文件没有锚定价值（edit_file 用不了），是重读循环的成因
            source = text
            if message.get("persist_path"):
                persisted = toolstore.read_persisted_content(
                    self.config, self.project_id, self.session_id, message["persist_path"],
                )
                if persisted:
                    source = persisted
            src_lines = source.splitlines()
            # 文件总行数取 read 输出的元数据头（窄读/截断时片段行数不代表文件规模）：
            # "[第 a-b 行 / 共 N 行]" 与 "[已截断：共 N 行…]"；无头（整读或外置原文）退回行数
            file_total = 0
            if src_lines:
                hm = re.search(r"共\s*(\d+)\s*行", src_lines[0])
                if hm and src_lines[0].startswith("["):
                    file_total = int(hm.group(1))
            if not file_total:
                file_total = len(src_lines)
            anchors = []
            for ln, line in enumerate(src_lines, 1):
                if ln == 1 and line.startswith("["):
                    continue
                # read 输出带 "   N| " 行号前缀：优先取真实文件行号（截断读取时自行数行会错位）
                lm = re.match(r"\s*(\d+)\|\s?(.*)$", line)
                file_ln, text_line = (int(lm.group(1)), lm.group(2)) if lm else (ln, line)
                stripped_line = text_line.strip()
                m = re.match(r"(?:def|class|async def)\s+(\w+)", stripped_line)
                is_md = str(message.get("file_path") or "").lower().endswith((".md", ".markdown", ".rst", ".txt"))
                hm2 = re.match(r"#{1,3}\s+(.{1,30})", stripped_line) if is_md else None
                if m and not text_line.startswith((" ", "\t")):
                    anchors.append(f"L{file_ln}:{m.group(1)}")
                elif hm2:
                    anchors.append(f"L{file_ln}:{hm2.group(1).strip()}")
                if len(anchors) >= 14:
                    anchors.append("…")
                    break
            # 同一文件此前已有多条被剥离的 read 时，不再重复输出全套结构锚点
            norm_fp = os.path.normcase(os.path.normpath(str(message["file_path"])))
            has_newer_read = False
            found_self = False
            for m in self.messages:
                if m is message:
                    found_self = True
                    continue
                if found_self and m.get("role") == "tool" and m.get("tool_name") == "read" and m.get("file_path"):
                    if os.path.normcase(os.path.normpath(str(m["file_path"]))) == norm_fp:
                        has_newer_read = True
                        break
            parts.append(f"[{file_total}行]")
            if anchors and not has_newer_read:
                parts.append("结构: " + " ".join(anchors))
            parts.append(f"[{toolstore.ledger_fresh_hint(Path(message['file_path']))}]")
        if message.get("tool_call_id"):
            parts.append(f"call_id={message['tool_call_id']}")
        if message.get("persist_path"):
            parts.append(f"完整输出: {message['persist_path']}")
        message["content"] = " ".join(parts)
        message["stripped"] = True
        message["_rev"] = int(message.get("_rev") or 0) + 1  # 出站缓存失效标记
        self._compact_call_arguments(call, message)
        return True

    def _find_tool_call(self, call_id: str) -> Optional[dict]:
        """按 id 反查 assistant 消息里的工具调用（从新到旧，id 带随机后缀基本唯一）"""
        if not call_id:
            return None
        for m in reversed(self.messages):
            if m.get("role") != "assistant":
                continue
            for call in m.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id") == call_id:
                    return call
        return None

    def _compact_call_arguments(self, call: Optional[dict], result_message: dict) -> bool:
        """结果被剥离后，同步把对应调用参数里的大段字符串换成占位，保持参数仍是合法的 dict。

        write.content、edit_file.old_str/new_str 这类参数即正文，只剥结果等于没剥；
        原文已随结果外置文件的 arguments 头保留，占位里带指针供回读。"""
        min_chars = int(getattr(self, "strip_call_args_min_chars", 512))
        if min_chars <= 0 or not call or call.get("args_compacted"):
            return False
        args = call.get("arguments")
        if not isinstance(args, dict):
            return False
        pointer = result_message.get("persist_path") or ""
        changed = False
        compacted = dict(args)
        for key, value in args.items():
            if isinstance(value, str) and len(value) >= min_chars:
                note = f"[已省略·参数{key}共{len(value)}字符"
                compacted[key] = note + (f"，原文见 {pointer}" if pointer else "") + "]"
                changed = True
        if not changed:
            return False
        call["arguments"] = compacted
        call["args_compacted"] = True
        # 调用体挂在 assistant 消息里：其出站字节变了，同步失效该消息的缓存
        for owner in self.messages:
            if owner.get("role") == "assistant" and call in (owner.get("tool_calls") or []):
                owner["_rev"] = int(owner.get("_rev") or 0) + 1
                break
        return True

    def _compact_stale_call_args(self, skip_indexes: set) -> int:
        """回合末独立压缩过期调用的大参数，不依赖结果是否被剥离。

        write/edit_file 的结果只是短回执，_strip_tool_message 的短文本守卫不会放行，
        参数里的整份正文就永久驻留；这里先把原文外置再替换占位。skip_indexes 内的最近工具结果不动。
        改写是回溯性字节变更：可释放量低于 evict_min_release_tokens 时整体跳过，攒够再一次性处理。"""
        min_chars = int(getattr(self, "strip_call_args_min_chars", 512))
        if min_chars <= 0:
            return 0
        calls = {}
        for owner in self.messages:
            if owner.get("role") != "assistant":
                continue
            for call in owner.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    calls[call["id"]] = call
        model = getattr(self.config, "model_name", "")
        candidates = []
        releasable = 0
        for index, message in enumerate(self.messages):
            if message.get("role") != "tool" or index in skip_indexes:
                continue
            call = calls.get(str(message.get("tool_call_id") or ""))
            if call is None:
                continue
            args = call.get("arguments")
            if not isinstance(args, dict) or call.get("args_compacted"):
                continue
            big = [v for v in args.values() if isinstance(v, str) and len(v) >= min_chars]
            if not big:
                continue
            releasable += sum(toolstore.count_tokens_safe(v, model) for v in big)
            candidates.append((message, call, args))
        min_release = int(self._context_cfg().get("evict_min_release_tokens", 2048))
        if not candidates or self._calibrated(releasable) < min_release:
            return 0
        compacted = 0
        for message, call, args in candidates:
            if not message.get("persisted"):
                text = content_text(message.get("content") or "")
                path = toolstore.persist(
                    self.config, self.project_id, self.session_id,
                    str(message.get("tool_call_id") or ""),
                    str(message.get("tool_name") or ""),
                    args,
                    str(message.get("description") or ""), text,
                )
                if path is None:
                    continue
                message["persisted"] = True
                message["persist_path"] = str(path)
                message["total_lines"] = len(text.splitlines())
            if self._compact_call_arguments(call, message):
                compacted += 1
        return compacted

    def _fold_stale_exec_outputs(self, skip_indexes: set, model: str = "") -> int:
        """折叠较旧的 execute_command 大输出（>1000 token），保留最后一次运行输出。"""
        exec_indexes = [
            i for i, m in enumerate(self.messages)
            if m.get("role") == "tool"
            and m.get("tool_name") == "execute_command"
            and not m.get("stripped")
        ]
        if len(exec_indexes) <= 1:
            return 0
        folded = 0
        for idx in exec_indexes[:-1]:
            if idx in skip_indexes:
                continue
            msg = self.messages[idx]
            tokens = toolstore.count_tokens_safe(content_text(msg.get("content") or ""), model)
            if tokens < 1000:
                continue
            if self._strip_tool_message(msg, prefix="已省略·较早命令"):
                folded += 1
        return folded

    def _strip_old_user_supplements(self, keep_recent_users: int = 2) -> int:
        """剥离较早用户消息里的 RAG/插件补充块，防止过时召回永久占坑。"""
        user_indexes = [
            i for i, m in enumerate(self.messages)
            if m.get("role") == "user" and m.get("user_supplement")
        ]
        if len(user_indexes) <= keep_recent_users:
            return 0
        stripped = 0
        for idx in user_indexes[:-keep_recent_users]:
            self.messages[idx]["user_supplement"] = ""
            self.messages[idx]["_rev"] = int(self.messages[idx].get("_rev") or 0) + 1
            stripped += 1
        return stripped

    def _evict_protected_overflow(self, model: Optional[str], need_tokens: int) -> int:
        """完整请求逼近压缩阈值时，从受保护的未剥离工具结果里驱逐，至少释放 need_tokens。

        最后一个工具轮的结果不动（模型正在用）；先图片、再体积从大到小。返回驱逐条数。"""
        model = model or ""
        if not getattr(self, "evict_protected_overflow", True) or need_tokens <= 0:
            return 0
        last_round_start = max(
            (i for i, m in enumerate(self.messages) if m.get("role") == "assistant" and m.get("tool_calls")),
            default=-1,
        )
        candidates = []
        for index, message in enumerate(self.messages):
            if message.get("role") != "tool" or message.get("stripped") or index > last_round_start:
                continue
            content = message.get("content") or ""
            media = count_media_parts(content)
            tokens = toolstore.count_tokens_safe(content_text(content), model) + media_tokens(content)
            if tokens >= 256:
                candidates.append((0 if media else 1, -tokens, index, tokens))
        evicted = freed = 0
        for _kind, _neg, index, tokens in sorted(candidates):
            if freed >= need_tokens:
                break
            message = self.messages[index]
            if self._strip_tool_message(message, prefix="已省略·超预算驱逐", force=True):
                freed += tokens
                evicted += 1
        if evicted:
            log.info("受保护项兜底驱逐: %d条 释放约%d token（目标%d）", evicted, freed, need_tokens)
        return evicted

    def _evict_whitelist_overflow(self, model: str, protected_indexes=None) -> int:
        """白名单工具历史会话累计超预算时驱逐未保护结果。

        驱逐是一次回溯性字节变更：被改写消息之后的历史缓存全部作废，每次事件的
        成本与释放量无关、频次才是主成本——超线后一次性驱到预算一半水位（批量滞后），
        事件内按体积降序（用最少条数凑够释放量，小回执不值得一次缓存作废），
        需要释放的量低于最小门禁时跳过等积累。"""
        protected_indexes = protected_indexes or set()
        budget = self.whitelist_budget_tokens
        if budget <= 0:
            return 0
        ctx_cfg = self._context_cfg()
        hysteresis = min(max(float(ctx_cfg.get("whitelist_evict_hysteresis", 0.5)), 0.1), 0.9)
        min_release = int(ctx_cfg.get("evict_min_release_tokens", 2048))
        entries = []
        for index, message in enumerate(self.messages):
            if (
                message.get("role") == "tool"
                and message.get("tool_name") in self.tool_whitelist
                and not message.get("stripped")
                and index not in protected_indexes
            ):
                # 图片/音频块按常数计入预算防多模态记录挤占上下文
                tokens = toolstore.count_tokens_safe(content_text(message.get("content") or ""), model)
                tokens += media_tokens(message.get("content"))
                entries.append((index, tokens))
        protected_total = sum(
            toolstore.count_tokens_safe(content_text(message.get("content") or ""), model)
            + media_tokens(message.get("content"))
            for index, message in enumerate(self.messages)
            if index in protected_indexes
            and message.get("role") == "tool"
            and message.get("tool_name") in self.tool_whitelist
            and not message.get("stripped")
        )
        raw_total = sum(tokens for _, tokens in entries) + protected_total
        # 水位判断用校准口径（真实 usage 缩放），循环内扣减保持原始口径避免两套单位混算
        total = self._calibrated(raw_total)
        protected_calibrated = self._calibrated(protected_total)
        if total <= budget:
            return 0
        target = int(budget * hysteresis)
        # 受保护部分单独就超过目标水位时：驱逐全部未保护项也达不了标，
        # 驱逐量零贡献只白白作废缓存，直接不动历史
        if protected_calibrated >= target:
            return 0
        need = total - target
        if need < min_release:
            return 0
        evicted = 0
        remaining = total
        # 体积降序：凑够目标水位所需的最少条数
        for index, tokens in sorted(entries, key=lambda e: -e[1]):
            if remaining <= target:
                break
            message = self.messages[index]
            if self._strip_tool_message(message, prefix="白名单外置"):
                message["stripped"] = True
                remaining -= self._calibrated(tokens)
                evicted += 1
        return evicted

    # ----- 上下文压缩（轮次切尾 + 软目标摘要 + 校验 + 归档，失败不动历史） -----

    @staticmethod
    def _api_visible(item: dict) -> bool:
        """与 _api_session_item 同规则的可见性判断（UI 专用注入不参与压缩与轮次统计）"""
        return (item.get("type") or "") not in ("system_prompt", "help", "workflow_node", "subagent")

    def _count_tokens(self, messages: List[dict], model: Optional[str] = None) -> int:
        """tiktoken 计消息列表 token；不可用时字符数减半兜底（estimate_context_tokens 共用）

        先按 _api_session_item 转成实际出站消息（含 verbatim 回放的 reasoning 字段）再计入。"""
        from core import tokens as tokenmod

        model = model or str(getattr(self.config, "model_name", "") or "")
        replay = self._resolve_replay()
        reasoning_on = self._reasoning_on()
        payload = [
            out for out in (self._api_session_item(m, replay=replay, reasoning_on=reasoning_on) for m in messages)
            if out
        ]
        try:
            return tokenmod.count_message_tokens(payload, model)
        except Exception:
            chars = sum(len(content_text(m.get("content"))) for m in payload)
            return max(1, chars // 2)

    def record_usage_calibration(self, api_prompt_tokens, local_estimate: int, model: str = "") -> None:
        """写入一组 真实/本地 token 比值样本：API usage 是决策的唯一事实源，本地 tiktoken
        估算在中文/混合文本上偏差可达 ±20-40%，水位判断统一乘滑动均值校正。
        比值越界（0.3~3.0）视为异常样本（缓存读取口径差异/统计错误）丢弃；模型切换清空窗口。"""
        try:
            api = int(api_prompt_tokens or 0)
            local = int(local_estimate or 0)
        except (TypeError, ValueError):
            return
        if api <= 0 or local <= 0:
            return
        model = str(model or "")
        if model != getattr(self, "_calib_model", ""):
            self._calib_ratios = []
            self._calib_model = model
        ratio = api / local
        if not 0.3 <= ratio <= 3.0:
            log.debug("usage 校准样本越界丢弃: api=%d local=%d ratio=%.2f", api, local, ratio)
            return
        ratios = getattr(self, "_calib_ratios", None)
        if ratios is None:
            ratios = self._calib_ratios = []
        ratios.append(ratio)
        del ratios[:-8]

    def estimation_correction(self) -> float:
        """本地估算→真实 token 的校正系数；无样本返回 1.0（不缩放）"""
        ratios = getattr(self, "_calib_ratios", None) or []
        if not ratios:
            return 1.0
        return sum(ratios) / len(ratios)

    def _calibrated(self, tokens: int) -> int:
        """决策口径 token：本地估算 × 校正系数；仅在预算水位判断边界施加，
        不改 _count_tokens 原始口径（摘要上限/释放计量等仍用原始值，避免双重校准）"""
        if tokens <= 0:
            return tokens
        return int(tokens * self.estimation_correction())

    def _round_boundaries(self) -> List[int]:
        """轮次起始索引：一条可见 user 消息开启一轮，轮内包含完整的 tool_calls→tool 序列"""
        return [
            i
            for i, m in enumerate(self.messages)
            if m.get("role") == "user" and self._api_visible(m)
        ]

    def _atomic_blocks(self) -> List[tuple]:
        """按消息协议切原子块，assistant tool_calls 与其 tool 结果不可拆分

        UI 专用节点（子代理完成、工作流节点等）不进出站消息，但可能落在工具调用与
        结果之间。这里把它们并入当前块，避免按角色扫描时被隔断成孤儿 tool 消息。
        """
        blocks = []
        current = None
        for index, item in enumerate(self.messages):
            role = item.get("role")
            if not self._api_visible(item):
                # 不可见节点：有进行中的块就并入，否则自成一块
                if current is not None:
                    current = (current[0], index)
                else:
                    blocks.append((index, index))
                continue
            if current is not None:
                if role == "tool":
                    current = (current[0], index)
                    continue
                blocks.append(current)
                current = None
            if role == "assistant" and item.get("tool_calls"):
                current = (index, index)
            else:
                blocks.append((index, index))
        if current is not None:
            blocks.append(current)
        return blocks

    def _tail_start_index(self, budget_tokens: int) -> int:
        """定位未超预算轮次的尾段起点；超大最后一轮由 _compression_segments 处理"""
        boundaries = self._round_boundaries()
        if not boundaries:
            return len(self.messages)
        tail_start = boundaries[-1]
        accumulated = self._count_tokens(self.messages[tail_start:])
        for i in range(len(boundaries) - 2, -1, -1):
            start = boundaries[i]
            end = boundaries[i + 1]
            round_tokens = self._count_tokens(self.messages[start:end])
            if accumulated + round_tokens > budget_tokens:
                break
            accumulated += round_tokens
            tail_start = start
        return tail_start

    def _compression_segments(self, budget_tokens: int) -> tuple:
        """返回 (旧段, 尾段)，超大最后一轮按原子块保留当前请求与最近块"""
        boundaries = self._round_boundaries()
        if not boundaries:
            return list(self.messages), []
        latest_start = boundaries[-1]
        latest_tokens = self._count_tokens(self.messages[latest_start:])
        if latest_tokens <= budget_tokens:
            tail_start = self._tail_start_index(budget_tokens)
            return self.messages[:tail_start], self.messages[tail_start:]

        blocks = [block for block in self._atomic_blocks() if block[0] >= latest_start]
        if not blocks:
            return self.messages[:latest_start], self.messages[latest_start:]
        user_block = blocks[0]
        kept = {i for i in range(user_block[0], user_block[1] + 1)}
        accumulated = self._count_tokens(self.messages[user_block[0]:user_block[1] + 1])
        kept_blocks = 0
        for start, end in reversed(blocks[1:]):
            block_tokens = self._count_tokens(self.messages[start:end + 1])
            if kept_blocks and accumulated + block_tokens > budget_tokens:
                break
            kept.update(range(start, end + 1))
            accumulated += block_tokens
            kept_blocks += 1
        tail = [message for i, message in enumerate(self.messages) if i in kept]
        old_segment = [message for i, message in enumerate(self.messages) if i not in kept]
        log.debug(
            "最后一轮超尾段预算，按原子块切尾: 轮次%d token -> 尾段%d token，保留块%d个",
            latest_tokens, self._count_tokens(tail), kept_blocks,
        )
        return old_segment, tail

    def _message_fingerprint(self) -> str:
        """为同一条未变化历史生成稳定指纹，避免无效压缩重复调用模型"""
        raw = json.dumps(self.messages, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _has_real_history(messages: List[dict]) -> bool:
        """判断旧段是否含真实对话，避免只压缩 system/help/summary"""
        return any(
            m.get("role") in ("user", "assistant", "tool") and m.get("type") != "summary"
            for m in messages
        )

    @staticmethod
    def _summary_is_self_referential(summary_text: str, history_text: str) -> bool:
        """拒绝把压缩器指令本身伪装成历史摘要"""
        summary = html.unescape(summary_text or "").lower()
        history = html.unescape(history_text or "").lower()
        markers = (
            "你是 bawcode 的上下文压缩器",
            "严格按照 xml 结构输出",
            "xml 之外不要输出任何内容",
            "用户原话是最高优先级信号",
        )
        return any(marker in summary and marker not in history for marker in markers)

    def _summary_history_text(self, messages: List[dict]) -> str:
        """压缩输入文本：保留工具调用参数，避免文件路径与执行命令只存在于参数里

        content 只取纯文本部分，数组形态（图片块）直接内插会把 base64 整段拼进提示词。
        工具调用参数截断到固定长度，既保留关键信息又防止单个调用挤占摘要输入预算。
        """
        lines = []
        for message in messages:
            if not self._api_visible(message):
                continue
            text = content_text(message.get("content"))
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name") or (call.get("function") or {}).get("name") or "tool"
                    args = call.get("arguments")
                    try:
                        args_text = json.dumps(args, ensure_ascii=False) if not isinstance(args, str) else args
                    except (TypeError, ValueError):
                        args_text = str(args)
                    args_text = " ".join(str(args_text or "").split())
                    if len(args_text) > 600:
                        args_text = args_text[:600] + "…"
                    text = f"{text}\n[调用 {name} {args_text}]".strip()
            lines.append(f"{message.get('role')}: {text}")
        return "\n".join(lines)

    def _compress_fail(self, reason: str) -> str:
        """压缩失败统一出口：计数熔断，历史保持不变"""
        self._compress_fail_streak += 1
        suffix = "，自动压缩暂停" if self._compress_fail_streak >= 2 else ""
        log.warn(
            "压缩中止: %s，历史保持不变（连续失败%d次%s）",
            reason, self._compress_fail_streak, suffix,
        )
        return ""

    def _archive_old_segment(self, old_segment: List[dict]) -> Optional[Path]:
        """旧段原文归档落盘；失败返回 None，调用方据此保留原历史"""
        try:
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            path = self.sessions_dir / f"{self.session_id}-precompact-{ts}.json"
            data = {
                "version": session_store.SESSION_VERSION,
                "id": self.session_id,
                "kind": "precompact-archive",
                "archived_at": datetime.now().isoformat(timespec="seconds"),
                "message_count": len(old_segment),
                "messages": old_segment,
            }
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
            return path
        except OSError as e:
            log.warn("压缩归档写入失败，历史保持不变: %s", e)
            return None

    def _summarize_segment(
        self,
        old_segment: List[dict],
        llm_fn: Optional[Callable[[str], str]],
        external_handler=None,
        prior_summaries: Optional[List[dict]] = None,
    ) -> tuple:
        """压缩器调用+校验公共段：返回 (summary_msg, summary_text, summary_tokens)，失败 ("", "", 0)。

        prior_summaries 为追加式摘要链下已存在的摘要消息：其 XML 正文先于新增历史喂给压缩器，
        压缩器据此产出涵盖"旧摘要+新增段"的新摘要——输入从 O(全部历史) 降为 O(摘要+增量)。"""
        old_tokens = self._count_tokens(old_segment)
        history_text = self._summary_history_text(old_segment)
        prior_texts = []
        for message in prior_summaries or []:
            body = str(message.get("content") or "")
            # 剥掉注入壳（[上下文压缩摘要] 前缀与归档指针尾注），只留 XML 正文
            body = re.sub(r"^\[上下文压缩摘要[^\]]*\]\s*", "", body)
            body = re.sub(r"\n\n\[完整历史已归档:[^\]]*\](\n\[取用:[^\]]*\])?\s*$", "", body)
            if body.strip():
                prior_texts.append(body.strip())
        if prior_texts:
            history_text = (
                "## 既有摘要（此前历史的压缩结果，按时间先后排列，将其与新增历史合并为一份新摘要）\n"
                + "\n\n".join(prior_texts)
                + "\n\n## 新增对话历史\n"
                + history_text
            )
        summary = hooks.call_user_participating(
            "memory_compress",
            {"action": "compress", "history": history_text},
            handler=external_handler,
            default=None,
        )
        if isinstance(summary, dict) and summary.get("summary"):
            summary = summary["summary"]
        structured = None
        if isinstance(summary, str) and summary.strip():
            structured = parse_required_snapshot(summary)
        if not (isinstance(summary, str) and summary.strip()):
            if llm_fn is None:
                self._compress_fail("无钩子结果且未注入 llm_fn")
                return "", "", 0
            # 软目标：旧段 token 的固定比例，下限 300，上限取 compress_summary_max_tokens
            target = min(
                self.compress_summary_max_tokens,
                max(300, int(old_tokens * getattr(self, "compress_summary_ratio", 0.06))),
            )
            prompt = (
                prompt_loader.get_compress_prompt(target, config=self.config)
                + "\n\n## 对话历史\n"
                + history_text
            )
            try:
                summary = llm_fn(prompt)
            except SummaryCallError as e:
                self._compress_fail(f"摘要 LLM 调用失败 ({e})")
                return "", "", 0
            except Exception as e:
                self._compress_fail(f"摘要 LLM 调用异常 ({e})")
                return "", "", 0
            structured = parse_required_snapshot(summary)
            if structured is None:
                # 结构校验失败重试一次；仍失败走 _compress_fail 熔断，不可解析的摘要绝不入库
                try:
                    retry_summary = llm_fn(prompt + _COMPRESS_RETRY_HINT)
                except Exception as e:
                    self._compress_fail(f"摘要重试 LLM 调用异常 ({e})")
                    return "", "", 0
                retry_structured = parse_required_snapshot(retry_summary)
                if retry_structured is not None:
                    summary, structured = retry_summary, retry_structured
            if structured is None:
                self._compress_fail("摘要无法解析为完整 state_snapshot 结构（已重试一次）")
                return "", "", 0

        # 钩子提供的纯文本摘要保持既有契约（非结构化但可用）；LLM 路径必为结构化
        summary_text = structured["xml"] if structured is not None else summary.strip()
        if len(summary_text.strip()) < 50:
            self._compress_fail("摘要为空或过短")
            return "", "", 0
        if structured is not None and self._summary_is_self_referential(summary_text, history_text):
            self._compress_fail("摘要疑似复述压缩器指令，历史保持不变")
            return "", "", 0
        from core import tokens as tokenmod

        model = getattr(self.config, "model_name", "") or ""
        try:
            summary_tokens = tokenmod.count_tokens(summary_text, model)
        except Exception:
            summary_tokens = max(1, len(summary_text) // 2)
        if summary_tokens > self.compress_summary_max_tokens:
            self._compress_fail(
                f"摘要 {summary_tokens} token 超过上限 {self.compress_summary_max_tokens}"
            )
            return "", "", 0
        summary_msg = {
            "role": "system",
            "content": f"[上下文压缩摘要]\n{summary_text}",
            "type": "summary",
            "metadata": {
                "compressed_at": datetime.now().isoformat(timespec="seconds"),
                "archived_messages": len(old_segment),
                "structured": structured is not None,
            },
        }
        if structured is not None:
            summary_msg["sections"] = structured["sections"]
        return summary_msg, summary_text, summary_tokens

    def compress(
        self,
        llm_fn: Optional[Callable[[str], str]] = None,
        external_handler=None,
        keep_recent_tokens: Optional[int] = None,
    ) -> str:
        """上下文压缩：旧段 LLM 结构化摘要 + 保留预算内最近轮次原文

        管线：按轮次边界切尾（预算取 keep_recent_tokens，缺省 compress_keep_recent_tokens，
        至少保留最后一轮）→ 旧段摘要（含既有摘要链输入）→ 旧段归档落盘 → 新上下文 = [摘要] + 尾段。
        归档失败不替换历史：原始记录是唯一可追溯来源。
        """
        if not self.messages:
            return ""
        fingerprint = self._message_fingerprint()
        if fingerprint == self._compress_noop_fingerprint:
            log.debug("压缩跳过: 当前历史与上次无效压缩相同")
            return ""
        keep_budget = self.compress_keep_recent_tokens if keep_recent_tokens is None else keep_recent_tokens
        old_segment, tail = self._compression_segments(max(1, int(keep_budget)))
        if not old_segment:
            self._compress_noop_fingerprint = fingerprint
            log.debug("压缩跳过: 旧段为空（最近轮次已覆盖全部历史）")
            return ""
        if not self._has_real_history(old_segment):
            self._compress_noop_fingerprint = fingerprint
            log.debug("压缩跳过: 旧段没有可摘要的真实对话")
            return ""
        old_tokens = self._count_tokens(old_segment)
        before_tokens = self._count_tokens(self.messages)

        # 旧段里的既有摘要消息不作为普通历史参与输入（XML 混杂污染压缩器），
        # 分离后走 prior_summaries 合并通道；归档仍按完整 old_segment（摘要本体已是压缩产物，
        # 其覆盖的原始消息此前已归档，不重复归档摘要自身以外的内容）
        prior = [m for m in old_segment if m.get("type") == "summary"]
        compressible = [m for m in old_segment if m.get("type") != "summary"] or old_segment
        summary_msg, summary_text, summary_tokens = self._summarize_segment(
            compressible, llm_fn, external_handler, prior_summaries=prior
        )
        if not summary_text:
            # 暂时性失败（LLM 异常/结构校验失败/过短）不设 noop 指纹：
            # 指纹的语义是"这段历史压缩无意义"，而暂时性失败下次重试可能成功，
            # 设了指纹会让熔断计数永远不涨、失败被静默吞掉
            return ""
        summary_msg["metadata"]["retained_messages"] = len(tail)
        after_tokens = self._count_tokens([summary_msg] + tail)
        if after_tokens >= before_tokens:
            self._compress_noop_fingerprint = fingerprint
            self._compress_fail(f"压缩后上下文未变小（{before_tokens}->{after_tokens} token）")
            return ""

        # 先归档再替换：替换后旧段只存在于摘要，归档失败则保留原历史
        archive_path = self._archive_old_segment(old_segment)
        if archive_path is None:
            self._compress_fail("旧段归档失败，历史保持不变")
            return ""
        self._compress_fail_streak = 0
        summary_msg["content"] += (
            f"\n\n[完整历史已归档: {archive_path}]"
            "\n[取用: 用 recall_archive(pattern=关键词) 检索归档定位片段，再用 read 打开归档文件精读]"
        )
        self.messages = [summary_msg] + tail
        self._dirty = True
        log.info(
            "上下文压缩完成: 旧段%d条(约%d token) -> 摘要%d token(%s) + 尾段%d条原文，归档=%s",
            len(old_segment), old_tokens, summary_tokens,
            "结构化" if summary_msg.get("sections") else "纯文本", len(tail), archive_path.name,
        )
        return summary_text

    def compress_incremental(
        self,
        cut_index: int,
        llm_fn: Optional[Callable[[str], str]] = None,
        external_handler=None,
    ) -> bool:
        """增量压缩（追加式摘要链）：压缩 self.messages[:cut_index] 段，新摘要插入原位，
        既有摘要消息字节冻结不动；压缩输入 = 既有摘要正文 + 新增段（O(摘要+增量) 而非全量历史）。

        与 compress() 的差别：摘要放回原段位置而非队首、不消灭既有摘要、无 noop 指纹
        （增量段必然变化）。失败保持原历史不动。返回是否成功压缩。"""
        if cut_index <= 0 or cut_index > len(self.messages):
            return False
        # 摘要链语义：切段内的既有摘要消息不参与压缩、原位冻结；
        # 只有非摘要消息被压缩，新摘要插入被压缩段的首个位置
        segment_full = list(self.messages[:cut_index])
        to_compress = [m for m in segment_full if m.get("type") != "summary"]
        if not to_compress or not self._has_real_history(to_compress):
            log.debug("增量压缩跳过: 切段没有可摘要的真实对话")
            return False
        try:
            seg_fp = hashlib.sha256(
                json.dumps(to_compress, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest()
            if seg_fp and seg_fp == getattr(self, "_incremental_noop_fp", ""):
                log.debug("增量压缩跳过: 切段与上次无收益段相同")
                return False
        except (TypeError, ValueError):
            pass
        prior = [m for m in self.messages if m.get("type") == "summary"]
        old_tokens = self._count_tokens(to_compress)
        summary_msg, summary_text, summary_tokens = self._summarize_segment(
            to_compress, llm_fn, external_handler, prior_summaries=prior
        )
        if not summary_text:
            return False
        # 段级守卫：摘要必须显著小于被压缩段本身，否则压缩无收益只徒增改写。
        # 无收益的段设指纹记忆：内容未变时不再重复调 LLM（段随新消息增长变化后自然失效重试）
        if summary_tokens >= int(old_tokens * 0.9):
            try:
                seg_fp = hashlib.sha256(
                    json.dumps(to_compress, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()
                if seg_fp != getattr(self, "_incremental_noop_fp", ""):
                    log.warn("增量压缩放弃: 摘要%d token 相对切段%d token 无收益", summary_tokens, old_tokens)
                self._incremental_noop_fp = seg_fp
            except (TypeError, ValueError):
                pass
            return False
        archive_path = self._archive_old_segment(to_compress)
        if archive_path is None:
            self._compress_fail("增量切段归档失败，历史保持不变")
            return False
        self._compress_fail_streak = 0
        summary_msg["content"] += (
            f"\n\n[完整历史已归档: {archive_path}]"
            "\n[取用: 用 recall_archive(pattern=关键词) 检索归档定位片段，再用 read 打开归档文件精读]"
        )
        # 重建：既有摘要原位保留，被压缩消息替换为单个新摘要（插入首个被压缩消息的位置）
        rebuilt = []
        inserted = False
        for m in segment_full:
            if m.get("type") == "summary":
                rebuilt.append(m)
            elif not inserted:
                rebuilt.append(summary_msg)
                inserted = True
        self.messages = rebuilt + list(self.messages[cut_index:])
        self._dirty = True
        log.info(
            "增量压缩完成: 切段%d条(约%d token) -> 摘要%d token 插入原位（摘要链共%d份），归档=%s",
            len(to_compress), old_tokens, summary_tokens,
            sum(1 for m in self.messages if m.get("type") == "summary"), archive_path.name,
        )
        return True

    def _model_limits(self, model: Optional[str] = None) -> tuple:
        """本次调用模型的 (窗口, 输出上限)：指定模型时按配置查找，找不到回落激活模型"""
        from core.config import DEFAULT_CONTEXT_WINDOW

        # 窗口未知时按默认窗口算预算，否则自动压缩永远不触发
        window = int(getattr(self.config, "context_window", 0) or 0) or DEFAULT_CONTEXT_WINDOW
        max_tokens = int(getattr(self.config, "max_tokens", 0) or 0)
        if not model:
            return window, max_tokens
        # 每轮请求的预算判断走这里：万级模型下必须直查（list_models 全量展开是分配热点）
        find_model = getattr(self.config, "find_model", None)
        if not callable(find_model):
            return window, max_tokens
        row = find_model(model)
        if isinstance(row, dict):
            return int(row.get("context_window") or window), int(row.get("max_tokens") or max_tokens)
        return window, max_tokens

    def request_budget(self, model: Optional[str] = None) -> int:
        """本次请求可用输入预算：模型窗口扣除输出预留与安全余量

        输出预留取该模型的 max_tokens，但最多扣掉一半窗口，避免小窗口模型把输入预算压到 0。
        """
        window, max_tokens = self._model_limits(model)
        if window <= 0:
            return 0
        reserve = min(max(0, max_tokens), window // 2)
        safety = max(0, int(getattr(self, "request_safety_tokens", 2048)))
        return max(0, window - reserve - safety)

    def light_cleanup(self, model: Optional[str] = None, target_free_tokens: int = 0) -> int:
        """L1 轻微清理：一次性批量剥离最老的未保护非白名单工具结果，是 standard 模式唯一的
        常规历史改写点。滞后批量设计——只有压缩分级触发时才跑，不做逐回合滑动。

        保护集比回合中维护窄：L1 是压力下的批量收敛，模型只需要最近少量轮次的原文——
        固定保护最近 2 个工具轮（与当前回合 write/delete_file/每文件最近读取同口径）；
        图片超龄剥离在 finalize_turn 已覆盖，这里不重复。返回剥离条数。"""
        if not self.messages:
            return 0
        tool_indexes = [i for i, m in enumerate(self.messages) if m.get("role") == "tool"]
        if not tool_indexes:
            return 0
        keep_rounds_backup = self.mid_turn_keep_tool_rounds
        self.mid_turn_keep_tool_rounds = 2
        try:
            protected = self._mid_turn_protected_tool_indexes(tool_indexes)
        finally:
            self.mid_turn_keep_tool_rounds = keep_rounds_backup
        protected_images = self._protected_image_indexes(tool_indexes)
        # 最后一个工具轮的结果永不清理（模型正在用），与受保护驱逐兜底同口径
        last_round_start = max(
            (i for i, m in enumerate(self.messages) if m.get("role") == "assistant" and m.get("tool_calls")),
            default=-1,
        )
        stripped = freed = 0
        for index in tool_indexes:
            if target_free_tokens > 0 and freed >= target_free_tokens:
                break
            message = self.messages[index]
            if index > last_round_start:
                continue
            if message.get("stripped") or message.get("image_read"):
                continue
            if index in protected or index in protected_images:
                continue
            if message.get("tool_name") in self.tool_whitelist:
                continue
            tokens = toolstore.count_tokens_safe(content_text(message.get("content") or ""), model or "")
            # 小结果剥离无收益：一次缓存作废换不来几个 token；阈值与受保护驱逐兜底同口径
            if tokens < 256:
                continue
            if self._strip_tool_message(message, prefix="已省略·批量清理"):
                freed += tokens
                stripped += 1
        args_compacted = self._compact_stale_call_args(protected | protected_images)
        if stripped or args_compacted:
            log.info("L1 轻微清理: 批量剥离工具记录%d条 参数压缩%d条 释放约%d token", stripped, args_compacted, freed)
        return stripped + args_compacted

    def _compression_tiers(self) -> tuple:
        """分级压缩触发水位（占可用输入预算比例）；非法值回落默认并保证单调递增"""
        memory_cfg = (getattr(self.config, "data", None) or {}).get("memory") or {}
        try:
            light = float(memory_cfg.get("compress_light_ratio", 0.70))
            partial = float(memory_cfg.get("compress_partial_ratio", 0.85))
        except (TypeError, ValueError):
            light, partial = 0.70, 0.85
        # full 以用户配置的 compress_threshold 为准不被抬高（压低阈值提前压缩是有效配置）；
        # 反向保证 light ≤ partial ≤ full 单调，倒挂的配置按 full 收敛
        full = min(max(self.compress_threshold, 0.5), 1.0)
        light = min(max(light, 0.3), full)
        partial = min(max(partial, light), full)
        return light, partial, full

    def _partial_cut_index(self, oldest_fraction: float) -> int:
        """L2 部分压缩的切段点：多回合按轮次边界对齐，单长回合按原子块（tool_calls→tool）切段。"""
        frac = min(max(oldest_fraction, 0.2), 0.8)
        boundaries = self._round_boundaries()
        if len(boundaries) >= 4:
            keep_count = max(1, len(boundaries) - int(len(boundaries) * frac))
            cut_boundary = len(boundaries) - keep_count
            if cut_boundary > 0:
                return boundaries[cut_boundary]
        # 单长回合兜底：工具轮次充足时按原子块切前半段，避免被迫直接触发 L3 全量压缩
        blocks = self._atomic_blocks()
        if len(blocks) >= 12:
            cut_block = max(1, int(len(blocks) * frac))
            if cut_block < len(blocks) - 2:
                return blocks[cut_block][0]
        return 0

    def maybe_compress(
        self,
        llm_fn: Optional[Callable[[str], str]] = None,
        payload_tokens: int = 0,
        fixed_tokens: int = 0,
        model: Optional[str] = None,
    ) -> None:
        """分级压缩触发：L1 轻微清理（批量剥离）→ L2 部分压缩（最老一半轮次追加式摘要）
        → L3 全量压缩（压缩到目标水位）。

        payload_tokens 是包含系统提示、记忆补充、工具定义与历史在内的请求总量；
        未提供时退回只统计会话历史。fixed_tokens 是历史之外的固定开销，用于把
        压缩后的尾段预算压到目标水位以下。连续失败≥2次熔断，新用户回合复位。
        """
        if not self.auto_compress:
            return
        if self._compress_fail_streak >= 2:
            log.debug("自动压缩已熔断（连续失败%d次），跳过", self._compress_fail_streak)
            return
        if llm_fn is None:
            llm_fn = self._llm_fn
        budget = self.request_budget(model)
        if budget <= 0:
            return
        light_ratio, partial_ratio, full_ratio = self._compression_tiers()
        # build_messages 传入的 payload_tokens 已是校准口径；直接调用（回合末收尾）走此处补齐校准
        estimate = int(payload_tokens or self._calibrated(self.estimate_context_tokens()))
        light_line = int(budget * light_ratio)
        if estimate < light_line:
            log.debug("未达压缩阈值: 完整请求约%d token / L1线%d token", estimate, light_line)
            return
        # L1 轻微清理：所有超过清理线的请求先做批量剥离——便宜且往往足够
        self.light_cleanup(model=model)
        # L2 部分压缩：越线后最老一半轮次增量压缩为追加摘要
        if estimate >= int(budget * partial_ratio):
            memory_cfg = (getattr(self.config, "data", None) or {}).get("memory") or {}
            try:
                fraction = float(memory_cfg.get("compress_partial_oldest_fraction", 0.5))
            except (TypeError, ValueError):
                fraction = 0.5
            cut = self._partial_cut_index(fraction)
            if cut > 0:
                log.info("触发 L2 部分压缩: 完整请求约%d token，压缩最老%d条消息", estimate, cut)
                if self.compress_incremental(cut, llm_fn=llm_fn):
                    # L2 成功后本轮不再连锁 L3：避免一轮两次昂贵 LLM 压缩调用、
                    # 且 L3 会把 L2 刚产出的摘要立刻消灭；若 L2 不足以降到水位线下，
                    # 下一轮请求仍会重新评估触发
                    return
        # L3 全量压缩：达到全量线时压缩到目标水位（原 compress_threshold 语义）
        limit = int(budget * full_ratio)
        if estimate >= limit:
            target = int(budget * getattr(self, "compress_target_ratio", 0.45)) - max(0, int(fixed_tokens))
            keep_recent = max(512, min(int(getattr(self, "compress_keep_recent_tokens", 16384)), target))
            log.info(
                "触发 L3 全量压缩: 完整请求约%d token >= 阈值%d token（尾段预算%d token）",
                estimate, limit, keep_recent,
            )
            self.compress(llm_fn=llm_fn, keep_recent_tokens=keep_recent)

    def memory_prompt_variables(self) -> Dict[str, str]:
        """系统提示词记忆占位符内容（会话初始化时读一次，之后不再刷新）

        全局记忆全量注入（关键词做三级标题），项目记忆只注入关键词索引，
        正文由模型按需 read_memory 取用。"""
        global_blocks = []
        for kw in self.list_memory_keywords("global"):
            text = (self.read_memory_file("global", kw) or "").strip()
            if text:
                global_blocks.append(f"### {kw}\n{text}")
        global_text = "\n\n".join(global_blocks) if global_blocks else "（暂无全局记忆）"
        project_keywords = self.list_memory_keywords("project")
        index_text = "、".join(project_keywords) if project_keywords else "（暂无项目记忆）"
        return {"global_memory": global_text, "project_memory_index": index_text}

    def build_context_supplements(self) -> List[dict]:
        """队首补充：仅技能清单（字节低频变更，前缀缓存友好）

        缓存友好的出站结构要求队首只放字节级稳定的内容：
        计划/步骤状态随执行翻转，挪到队尾（build_plan_steps_tail）；
        RAG 召回等插件补充按 user 消息写入时焊死（user_supplement 字段），随历史出站。"""
        supplements = []
        # 技能元数据清单（core/skills.py）：每回合重建但内容基本不变（同字节不炸缓存），
        # 不进会话历史，故不参与回合末剥离与压缩；正文由模型按需 load_skill 取用
        try:
            from core import skills as skills_mod

            loader = skills_mod.get_loader(self.config)
            if loader is not None:
                listing = skills_mod.filtered_listing(loader)  # 工作流 skill 节点可过滤/关闭
                if listing:
                    supplements.append(
                        {
                            "role": "system",
                            "content": (
                                "[可用技能]\n"
                                "以下技能可按需加载完整操作指南：当任务匹配某技能时，"
                                "先调用 load_skill 工具读取其正文，遵循其中的流程与约定执行。\n"
                                + listing
                            ),
                            "type": "memory",
                        }
                    )
        except Exception as e:
            log.debug("技能清单注入失败: %s", e)
        return supplements

    def build_plan_steps_tail(self) -> Optional[dict]:
        """计划/步骤队尾块：组包时追加在消息列表最末尾

        状态随执行进度翻转（update_step_status 等），队尾位置反正每轮都长新消息、
        缓存本就断在那里，变更零额外代价；若留在队首，每次翻转都会让全部历史缓存作废。"""
        parts = []
        if self.plan.get("status") not in ("empty", ""):
            parts.append(
                f"当前计划[{self.plan.get('status')}]: {self.plan.get('title')}\n{self.plan.get('content')}"
            )
        if self.steps:
            step_lines = [f"{s.get('id')}. [{s.get('status')}] {s.get('title')}" for s in self.steps]
            parts.append("当前步骤:\n" + "\n".join(step_lines))
        if not parts:
            return None
        return {
            "role": "system",
            "content": "[计划与步骤]\n" + "\n".join(parts),
            "type": "memory",
        }

    def _active_model_row(self) -> Optional[dict]:
        """激活模型的配置行（不校验 api_key：回放档位属协议行为，与凭证无关；查询失败返回 None）"""
        try:
            name = getattr(self.config, "model_name", None) or self.config.active_model_name()
            return self.config.find_model(name)
        except Exception:
            return None

    def _resolve_replay(self) -> str:
        """思考出站档位：模型条目 reasoning_replay > provider advanced.reasoning_replay > verbatim"""
        from core.config import REASONING_REPLAY_OPTIONS

        row = self._active_model_row()
        if row:
            value = str(row.get("reasoning_replay") or "").strip().lower()
            if value in REASONING_REPLAY_OPTIONS:
                return value
            provider = self.config.find_provider(row.get("provider_id") or "") or {}
            adv_raw = provider.get("advanced")
            advanced = adv_raw if isinstance(adv_raw, dict) else {}
            value = str(advanced.get("reasoning_replay") or "").strip().lower()
            if value in REASONING_REPLAY_OPTIONS:
                return value
        default = str(
            ((getattr(self.config, "data", None) or {}).get("llm") or {}).get("reasoning_replay_default") or "").strip().lower()
        return default if default in REASONING_REPLAY_OPTIONS else "strip"

    def _reasoning_on(self) -> bool:
        """当前模型是否按reasoning模型出站

        与 chat() 实际发送的思考开关同口径：复用 _thinking_effort_of 解析最终 effort。"""
        from core.config import THINKING_OPTIONS, model_preset_defaults
        from core.llm import _thinking_effort_of

        row = self._active_model_row()
        if not row:
            return True
        provider = self.config.find_provider(row.get("provider_id") or "") or {}
        advanced = provider.get("advanced") if isinstance(provider.get("advanced"), dict) else {}
        effort = str(row.get("thinking_effort") or "").strip().lower()
        if effort not in THINKING_OPTIONS:
            effort = str(model_preset_defaults(row.get("model_id") or "").get("thinking_effort") or "").lower()
        final = _thinking_effort_of(
            effort, advanced, model_override=bool(row.get("thinking_effort_explicit", False)),
        )
        return final != "none"

    @staticmethod
    def _api_session_item(item: dict, replay: str = "verbatim", reasoning_on: bool = True) -> dict:
        """会话消息 → API 消息（DeepSeek Tool Calls 协议）

        思考出站三档（生产默认 strip，由 _resolve_replay 决定；本 helper 默认 verbatim
        仅供显式调用/单测）：
        verbatim=按留档的 thinking_field 原字段名回传，忽略 thinking_stripped（协议要求
        思考在场，如 DeepSeek tools 场景缺字段直接 400）；reasoning_on 时无思考的
        assistant 消息补空字段（DeepSeek 校验字段存在性，空串即可，pi-ai 同款）。
        merge=旧行为，窗口内并回 content。strip=不出站。
        """
        role = item.get("role") or "user"
        content = item.get("content") or ""
        mtype = item.get("type") or ""
        # UI 专用注入不进 API；subagent 节点夹在 tool_calls 与 tool 结果之间属协议错误，结果经完成通知入上下文
        if mtype in ("system_prompt", "help", "workflow_node", "subagent"):
            return {}
        # content 原样出站：str 或数组形态（多模态图片块）均透传
        out: dict = {"role": role, "content": content if isinstance(content, (str, list)) else str(content)}
        # 写入时焊死的用户消息补充（RAG 召回/情绪提示）拼进 content 开头 <system> 块：
        # 字段写入后不变，历史字节冻结；字段缺失的旧会话消息原样透传，天然兼容
        if role == "user":
            supplement = str(item.get("user_supplement") or "").strip()
            if supplement:
                block = f"<system>\n{supplement}\n</system>\n\n"
                if isinstance(out["content"], str):
                    out["content"] = block + out["content"]
                elif isinstance(out["content"], list):
                    out["content"] = [{"type": "text", "text": block}] + list(out["content"])
        if role == "tool":
            out["role"] = "tool"
            if item.get("tool_call_id"):
                out["tool_call_id"] = item["tool_call_id"]
            else:
                # 缺 id 的 tool 不进 API（降级为 system 会破坏 tool_calls 配对）
                return {}
        thinking = item.get("thinking")
        if role == "assistant" and (thinking or replay == "verbatim"):
            field = item.get("thinking_field") or "reasoning_content"
            if replay == "verbatim":
                if thinking:
                    out[field] = thinking
                elif reasoning_on:
                    out[field] = ""
            elif replay == "merge" and thinking and not item.get("thinking_stripped") and isinstance(out["content"], str):
                out["content"] = f"{thinking}\n\n{out['content']}" if out["content"] else thinking
            # strip：思考不出站
        if role == "assistant" and item.get("tool_calls"):
            import json as _json
            from uuid import uuid4

            calls = []
            for c in item["tool_calls"]:
                if not isinstance(c, dict):
                    continue
                fn_name = c.get("name") or (c.get("function") or {}).get("name") or ""
                args = c.get("arguments")
                if args is None:
                    args = (c.get("function") or {}).get("arguments") or "{}"
                try:
                    parsed = _json.loads(args) if isinstance(args, str) else args
                except (ValueError, TypeError):
                    parsed = None
                if isinstance(parsed, dict):
                    # 历史里可能残留模型幻觉出的全量参数；出站前按当前 schema 清洗，
                    # 避免模型把自己的畸形调用当成合法先例继续模仿。
                    try:
                        from core import register as _register
                        parsed = _register.sanitize_args(fn_name, parsed)["args"]
                    except Exception:
                        pass
                    args = _json.dumps(parsed, ensure_ascii=False)
                elif parsed is None:
                    log.warn("历史工具调用参数无法解析，出站置空: tool=%s", fn_name or "-")
                    args = "{}"
                else:
                    args = _json.dumps(parsed, ensure_ascii=False)
                calls.append(
                    {
                        "id": c.get("id") or f"call_{uuid4().hex[:12]}",
                        "type": "function",
                        "function": {"name": fn_name, "arguments": args},
                    }
                )
            if calls:
                out["tool_calls"] = calls
                if not out["content"]:
                    out["content"] = None
        return out

    def _payload_tokens(self, messages: List[dict], model: Optional[str] = None) -> int:
        """按出站形态计算消息列表 token；tiktoken 不可用时按字符数折半"""
        from core import tokens as tokenmod

        model = model or str(getattr(self.config, "model_name", "") or "")
        try:
            return tokenmod.count_message_tokens(messages, model)
        except Exception:
            chars = sum(len(content_text(m.get("content"))) for m in messages)
            return max(1, chars // 2)

    @staticmethod
    def _tool_defs_tokens(tools, model: Optional[str] = None) -> int:
        """工具定义 token：schema 作为请求的一部分计入预算"""
        from core import tokens as tokenmod

        return tokenmod.count_tool_defs_tokens(tools, model or "")

    @staticmethod
    def _drop_orphan_tools(messages: List[dict]) -> List[dict]:
        """丢弃没有对应 assistant tool_call 的 tool 消息，避免出站配对不完整

        缺失结果的调用由主循环 finally 与会话加载修复负责补齐，这里只处理孤儿结果。
        """
        call_ids = set()
        for message in messages:
            if message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    call_ids.add(call["id"])
        kept = []
        for message in messages:
            if message.get("role") == "tool" and message.get("tool_call_id") not in call_ids:
                log.warn("丢弃孤儿 tool 消息: tool=%s", message.get("tool_name") or "-")
                continue
            kept.append(message)
        return kept

    def _assemble_messages(self, extra_system: Optional[str] = None) -> List[dict]:
        """组装出站消息：system 提示 → 队首补充（技能清单）→ 会话历史 → 队尾计划/步骤块

        历史消息映射走出站缓存：未就地改写（_rev 不变）的消息复用上轮映射结果，
        免每轮全量 json 解析/参数清洗；改写点（剥离/参数压缩/思考打标）递增 _rev 失效。"""
        messages: List[dict] = []
        if extra_system:
            messages.append({"role": "system", "content": extra_system})
        messages.extend(self.build_context_supplements())
        replay = self._resolve_replay()
        reasoning_on = self._reasoning_on()
        cache_key_suffix = (replay, reasoning_on)
        for item in self.messages:
            key = id(item)
            rev = int(item.get("_rev") or 0)
            cached = self._api_cache.get(key)
            if cached is not None and cached[0] is item and cached[1] == rev and cached[2] == cache_key_suffix:
                mapped = copy.deepcopy(cached[3])
            else:
                # 缓存存原件，出站一律深拷贝：llm.py 的 400 reasoning 降级/413 缩图重发
                # 会就地改写 payload 消息，原件进 payload 首轮即被污染焊进缓存
                fresh = self._api_session_item(item, replay=replay, reasoning_on=reasoning_on)
                self._api_cache[key] = (item, rev, cache_key_suffix, fresh)
                mapped = copy.deepcopy(fresh)
            if mapped:
                messages.append(mapped)
        tail = self.build_plan_steps_tail()
        if tail:
            messages.append(tail)
        # 压缩替换历史后旧对象 id 成为死键：缓存规模远超现消息数时清表重建（廉价且稀少）
        if len(self._api_cache) > max(64, len(self.messages) * 2):
            self._api_cache.clear()
        return messages

    def assemble_payload(self, extra_system: Optional[str] = None) -> List[dict]:
        """无副作用出站组装：不触发维护/压缩/剥离判断，供回合管线完成后计量刷新

        与 build_messages 不同，本方法只读当前状态组包，绝不改写会话。"""
        return self._assemble_messages(extra_system)

    def build_messages(
        self,
        extra_system: Optional[str] = None,
        tools=None,
        model: Optional[str] = None,
    ) -> List[dict]:
        """组装发送给 LLM 的完整请求

        激进模式每次执行完整回合末维护，普通模式按预算触发回合中维护；随后按
        系统提示、记忆补充、工具定义与历史的完整预算判断压缩。替换历史后重新组装，
        最后清理没有对应调用的 tool 消息。
        """
        ctx_cfg = (getattr(self.config, "data", None) or {}).get("context") or {}
        mode = ctx_mode_of(self.config)
        extreme = mode == CTX_MODE_EXTREME
        # extreme 模式每次请求前执行完整回合末维护，包括剥离全部历史思考；
        # 不受预算水位或回合中维护开关影响，其余模式沿用预算触发规则。
        if extreme:
            self.finalize_turn()
        messages = self._assemble_messages(extra_system)
        tools_tokens = self._tool_defs_tokens(tools, model)
        payload_tokens = self._payload_tokens(messages, model) + tools_tokens
        # 预算充足时不改写已发送历史，保持前缀稳定以提高缓存命中；
        # 接近压缩阈值才做回合中收敛，收敛后再按完整请求判断是否压缩
        budget = self.request_budget(model)
        # 决策口径统一校准：本地估算 × usage 校正系数（真实 prompt_tokens 是唯一事实源）
        payload_tokens = self._calibrated(payload_tokens)
        # 回合中维护是回溯性字节变更（波前之后缓存全废），触发线贴近 L1 清理线：
        # 稀疏的批量事件优于每轮滴水式作废；standard 模式该函数内部直接返回（历史冻结）
        light_ratio, _, _ = self._compression_tiers()
        maintain_line = int(budget * light_ratio) if budget > 0 else 0
        if not extreme and (maintain_line <= 0 or payload_tokens >= maintain_line):
            self.mid_turn_maintenance()
            messages = self._assemble_messages(extra_system)
            payload_tokens = self._calibrated(self._payload_tokens(messages, model) + tools_tokens)
        # 保护集本身可能撑爆预算（图片/大 read 都是"最新"）：压缩前先驱逐受保护的大消息，
        # 压缩的尾段保留这些消息，不先驱逐则压缩后仍会超限
        limit = int(budget * self.compress_threshold) if budget > 0 else 0
        if limit > 0 and payload_tokens >= limit and self._evict_protected_overflow(model, payload_tokens - int(limit * 0.75)):
            messages = self._assemble_messages(extra_system)
            payload_tokens = self._calibrated(self._payload_tokens(messages, model) + tools_tokens)
        history_tokens = self._calibrated(self._count_tokens(self.messages, model))
        before_history = self.messages
        self.maybe_compress(
            llm_fn=self._llm_fn,
            payload_tokens=payload_tokens,
            fixed_tokens=max(0, payload_tokens - history_tokens),
            model=model,
        )
        if self.messages is not before_history:
            messages = self._assemble_messages(extra_system)
            budget = self.request_budget(model)
            remaining = self._calibrated(self._payload_tokens(messages, model) + tools_tokens)
            if budget > 0 and remaining >= int(budget * self.compress_threshold):
                log.warn(
                    "压缩后完整请求仍约%d token（预算%d），可能因固定内容或保护集过大",
                    remaining, budget,
                )
        return self._drop_orphan_tools(messages)

    # ----- 历史会话保存/切换 -----

    @staticmethod
    def _clip_title(text: str, limit: int = 30) -> str:
        """按显示宽度截断标题（中文占 2 列），超长补省略号"""
        out: List[str] = []
        used = 0
        for ch in text:
            cw = _char_width(ch)
            if cw < 0:  # wcwidth 对控制字符返回 -1，按 1 列记
                cw = 1
            if used + cw > limit - 1:
                return "".join(out) + "…"
            out.append(ch)
            used += cw
        return "".join(out)

    def rename_session(self, title: str) -> str:
        """手动命名当前会话（折叠空白，保留全量标题不截断，超长上限防滥用）；
        显示层（会话列表/状态栏）自行按宽度截断。随下次 save_session 落盘"""
        full = " ".join(str(title or "").split())[:200]
        self.session_title = full
        self._dirty = True
        log.info("会话已重命名: %s (id=%s)", self.session_title, self.session_id)
        return self.session_title

    def save_session(self) -> Optional[Path]:
        """自动保存当前会话；未使用的会话（0 条 user 消息且未清空过）不写盘，
        并顺手清掉盘上同 id 残留文件（新会话启动即注入的 system 提示不算使用）。"""
        if not self.revision and not session_store.session_has_user_turns({"messages": self.messages}):
            session_store.delete_session_data(self.sessions_dir, self.session_id)
            return None
        # 渲染层展开子代理节点时会把惰性读盘的 trace 写回消息做缓存——属运行时缓存
        # 而非会话数据，落盘前剔除，否则展开过一次就失去"trace 不内嵌"的全部收益
        persistable = []
        for m in self.messages:
            if m.get("type") == "subagent" and m.get("trace") and m.get("record_path"):
                persistable.append({k: v for k, v in m.items() if k != "trace"})
            else:
                persistable.append(m)
        data = {
            "version": session_store.SESSION_VERSION,
            "id": self.session_id,
            "title": self.session_title,
            "project_id": self.project_id,
            "created_at": self.session_created_at,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "message_count": len(self.messages),
            "messages": persistable,
            "plan": self.plan,
            "steps": self.steps,
            "revision": self.revision,
            "cleared_at": self.cleared_at,
            "activated_tools": list(self.activated_tools),
        }
        try:
            path = session_store.save_session_data(self.sessions_dir, data)
        except OSError as e:
            log.error("会话保存失败 %s: %s", self.session_id, e)
            return None
        self._dirty = False
        log.debug("会话已保存: %s (%d条消息)", path, len(self.messages))
        return path

    def switch_to(self, data: dict) -> None:
        """切换到历史会话：原地替换状态（main/ui 持有同一 Memory 实例，不可换对象）"""
        plan_default = {"title": "", "complexity": "low", "content": "", "status": "empty"}
        self.session_id = data.get("id") or session_store.new_session_id()
        self.session_created_at = data.get("created_at") or datetime.now().isoformat(timespec="seconds")
        self.session_title = data.get("title") or ""
        self.revision = session_store.revision_of(data)
        self.cleared_at = str(data.get("cleared_at") or "")
        raw_active = data.get("activated_tools")
        self.activated_tools = [str(n) for n in raw_active] if isinstance(raw_active, list) else []
        messages = data.get("messages")
        self.messages = list(messages) if isinstance(messages, list) else []
        plan = data.get("plan")
        self.plan = dict(plan) if isinstance(plan, dict) else plan_default
        steps = data.get("steps")
        self.steps = list(steps) if isinstance(steps, list) else []
        toolstore.ledger_reset()  # 台账不跨会话：resume 后首次 edit 需重新 read（安全优先）
        self._api_cache.clear()  # 旧会话消息对象不可再被缓存强引用（内存释放+防跨会话污染）
        try:
            from core import snapshot as snapshot_mod  # 惰性导入避免循环依赖

            snapshot_mod.ensure_resume_baseline(
                self.config, self.project_id, self.session_id
            )  # 过期快照被回收的会话补 0001 恢复锚点
        except Exception as exc:
            log.warn("恢复基线快照建立失败: %r", exc)
        if callable(self._context_reset):
            self._context_reset()
        self._reset_system_prompt_cache()
        self.ensure_memory_notice()
        self._dirty = True  # 换入的内容尚未以当前 id 落盘
        log.info("会话已切换: %s · id=%s · %d条消息", self.session_title, self.session_id, len(self.messages))

    def start_new_session(self) -> None:
        """开启新会话：旋转 ID 并清空对话状态（旧会话已落盘，可 /resume 切回）"""
        self.session_id = session_store.new_session_id()
        self.session_created_at = datetime.now().isoformat(timespec="seconds")
        self.session_title = ""
        self.revision = 0
        self.cleared_at = ""
        self.activated_tools = []
        self.messages.clear()
        self.plan = {"title": "", "complexity": "low", "content": "", "status": "empty"}
        self.steps = []
        self._dirty = False
        toolstore.ledger_reset()
        self._api_cache.clear()
        if callable(self._context_reset):
            self._context_reset()
        self._reset_system_prompt_cache()
        self.ensure_memory_notice()
        log.info("已开启新会话: %s", self.session_id)

    def set_context_reset(self, callback) -> None:
        """绑定宿主当前上下文计量重置回调。"""
        self._context_reset = callback

    def _reset_system_prompt_cache(self) -> None:
        """清空系统提示词会话缓存：记忆在会话初始化时读入并固定，
        切换/新建/清空会话视为重新初始化，下回合重新生成并读入最新记忆"""
        self.system_prompt_cache = {}
        self.system_prompt_parts_cache = {}

    def clear(self) -> dict:
        """清空当前会话内容并清理会话级衍生存储，保留 ID 与创建时间。"""
        result = session_store.clear_session_artifacts(self.config, self.project_id, self.session_id)
        toolstore.ledger_reset()
        self._api_cache.clear()
        self.messages.clear()
        self.plan = {"title": "", "complexity": "low", "content": "", "status": "empty"}
        self.steps = []
        self.session_title = ""
        self.revision += 1
        self.cleared_at = datetime.now().isoformat(timespec="seconds")
        self.activated_tools = []
        self._dirty = True
        if callable(self._context_reset):
            self._context_reset()
        self._reset_system_prompt_cache()
        self.ensure_memory_notice()
        saved = self.save_session()
        result["revision"] = self.revision
        result["persisted"] = saved is not None
        log.info("会话已清空: %s revision=%d", self.session_id, self.revision)
        return result
