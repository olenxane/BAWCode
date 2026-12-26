# Agent 核心：LLM 调用、工具策略、token/余额
import hashlib
import json
import http.client
import re
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from typing import Any, List, Optional, cast

try:
    import openai
    HAS_OPENAI = True
except ImportError:
    openai = None
    HAS_OPENAI = False

try:
    import httpx
    HAS_HTTPX = True
except ImportError:
    httpx = None
    HAS_HTTPX = False

from core import hooks
from core import policy
from core import proc
from core import prompt_loader
from core import register
from core import tokens as tokenmod
from core.config import THINKING_OPTIONS, normalize_base_url
from core.log import get_logger

log = get_logger("llm")

# chat() 取消哨兵：异步回合中断时返回，调用方据此丢弃在途回合
CANCELLED = "__CANCELLED__"

# 命令审批上下文上限：只给审批模型单条命令的简短文本，避免长命令/参数挤占裁决注意力
APPROVAL_CONTEXT_CAP = 800

# 可自动重试的 HTTP 状态（限频/服务端瞬态）；其余 4xx（401 鉴权、404 模型不存在、
# 400 参数等确定性失败）不做自动重试，但同样进入错误态并允许用户 Ctrl+Y 手动重试
_RETRYABLE_STATUS = {408, 409, 429}


def _is_retryable_error(e: BaseException) -> bool:
    """判定异常是否属于可通过时间解除的瞬态错误，仅用于自动重试决策"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in _RETRYABLE_STATUS or 500 <= e.code <= 599
    # openai SDK：APIStatusError 族携带 status_code；超时/连接错误无码但属瞬态
    status = getattr(e, "status_code", None)
    if isinstance(status, int) and status > 0:
        return status in _RETRYABLE_STATUS or 500 <= status <= 599
    if type(e).__name__ in ("APITimeoutError", "APIConnectionError"):
        return True
    if type(e).__module__.split(".")[0] in {"httpx", "httpcore"}:
        if type(e).__name__ in {"ReadError", "ReadTimeout", "RemoteProtocolError", "WriteError", "WriteTimeout", "ConnectError", "ConnectTimeout", "PoolTimeout"}:
            return True
    # 无状态码的网络层异常
    return isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, http.client.IncompleteRead))


def _stream_unsupported(e: BaseException) -> bool:
    """只允许明确拒绝流式参数的 HTTP 错误降级"""
    status = e.code if isinstance(e, urllib.error.HTTPError) else getattr(e, "status_code", None)
    if status not in {400, 422, 501}:
        return False
    text = str(e) + " " + str(getattr(e, "body", "") or "")
    if isinstance(e, urllib.error.HTTPError):
        try:
            text += " " + e.read(8192).decode("utf-8", errors="replace")
        except Exception:
            pass
    text = text.lower()
    return ("stream" in text and any(marker in text for marker in (
        "not supported", "unsupported", "does not support", "unknown parameter",
        "unrecognized", "unexpected keyword", "not allowed", "不支持",
    )))


# 思考文本字段名各厂商不同，按序取首个非空
_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text", "thinking_content", "thinking")
# 会话历史回放允许透传出站的 reasoning 字段（_map_api_messages 白名单，assistant 限定）；
# reasoning_details 为 OpenRouter 结构化形态，存储路径不产出，留作透传兼容
REASONING_PASSTHROUGH_KEYS = ("reasoning_content", "reasoning", "reasoning_text", "reasoning_details", "thinking_content", "thinking")

def _reasoning_entry(mapping) -> tuple:
    """探测思考字段，返回 (wire 字段名, 值)；无则 ("", "")"""
    if not isinstance(mapping, dict):
        return "", ""
    for key in _REASONING_FIELDS:
        value = mapping.get(key)
        if value:
            return key, (value if isinstance(value, str) else str(value))
    return "", ""

def _reasoning_of(mapping) -> str:
    """从响应 message 或流式 delta 依次探测思考字段，取首个非空值"""
    return _reasoning_entry(mapping)[1]

def reasoning_field_of(response: dict) -> Optional[str]:
    """响应思考文本实际所在的 wire 字段名（与 _reasoning_of 同序探测），无则 None

    供会话留档 thinking_field，回放时按原字段名写回（pi-ai 同款机制）"""
    raw = response.get("raw") if isinstance(response, dict) else None
    choices = raw.get("choices") if isinstance(raw, dict) else None
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    if not isinstance(message, dict):
        return None
    return _reasoning_entry(message)[0] or None


# 中转站偶发把 GLM 分段特殊 token 以明文漏进 content（实测形态：思考 + <|close|>think<|sep|><|open|>response<|sep|> + 回复）；
# 漏出段改道思考侧，正文只留 response 之后的文本。标记串见即拆（正文裸写的概率趋近零，且误拆不丢文本只挪显示位）
_GLM_SEG_RE = re.compile(
    r"<\|open\|>\s*think\s*<\|sep\|>|<\|close\|>\s*think\s*<\|sep\|>|<\|open\|>\s*response\s*<\|sep\|>"
)
# R1/Qwen 系漏法：content 开头成对的 <think>/<thinking> 块。严格防误伤：开头（允许前导空白）+小写+开闭同名+必须闭合，
# 四条件缺一不动；正文中部、不成对、大小写变体一律视为正文
_THINK_PAIR_RE = re.compile(r"\A\s*<(think|thinking)>(.*?)</\1>", re.S)


def _split_leaked_thinking(text: str) -> tuple:
    """从 content 拆出漏出的思考文本 → (thinking, content)。

    GLM 标记走状态机按段拆；无标记时仅剥开头成对的 <think> 块，其余位置不碰。"""
    if not text:
        return "", text
    leaked = ""
    if _GLM_SEG_RE.search(text):
        think_parts, content_parts = [], []
        mode = "plain"  # plain=首标记前 / think / closed=思考已关（其后文本按协议属回复侧）/ response
        pos = 0
        for m in _GLM_SEG_RE.finditer(text):
            before = text[pos:m.start()]
            if mode == "think":
                think_parts.append(before)
            elif mode in ("closed", "response"):
                content_parts.append(before)
            else:
                # plain 段归属由首标记语义定：close 开头即实测形态（标记前的裸文本是思考）
                (think_parts if m.group(0).startswith("<|close|>") else content_parts).append(before)
            pos = m.end()
            seg = m.group(0)
            if seg.startswith("<|open|>think") and mode != "response":
                mode = "think"
            elif seg.startswith("<|close|>") and mode in ("think", "plain"):
                mode = "closed"
            elif seg.startswith("<|open|>response") and mode != "response":
                mode = "response"
        tail = text[pos:]
        (think_parts if mode == "think" else content_parts).append(tail)
        text, leaked = "".join(content_parts), "".join(think_parts)
    pair = _THINK_PAIR_RE.match(text)
    if pair:
        leaked = leaked + ("\n" + pair.group(2) if leaked else pair.group(2))
        text = text[pair.end():].lstrip()
    return leaked, text


# 413 请求体过大的渐进缩重参数：每步相对原图再缩 10%，压到 50% 后转回合间维护兜底
_PAYLOAD_SHRINK_MAX = 5
_PAYLOAD_SHRINK_STEP = 0.10
_PAYLOAD_SHRINK_FLOOR = 0.50
_PAYLOAD_TOO_LARGE_MARKERS = ("entity too large", "payload too large", "content too large")

# schema 严格端点对未知消息字段的 400 特征词（qwen-code 实证 Cerebras 返回 wrong_api_format）
_REASONING_REJECT_MARKERS = (
    "wrong_api_format", "unknown field", "unexpected field", "unexpected property",
    "additional property", "unknown parameter", "unrecognized", "unexpected keyword",
    "extra field", "extra_fields",
)


def _is_reasoning_schema_rejection(e: BaseException) -> bool:
    """端点对 messages[].reasoning_* 字段做 schema 校验拒收的 400/422 判定"""
    status = e.code if isinstance(e, urllib.error.HTTPError) else getattr(e, "status_code", None)
    if status not in {400, 422}:
        return False
    text = str(e) + " " + str(getattr(e, "body", "") or "")
    if isinstance(e, urllib.error.HTTPError):
        try:
            text += " " + e.read(8192).decode("utf-8", errors="replace")
        except Exception:
            pass
    text = text.lower()
    return any(marker in text for marker in _REASONING_REJECT_MARKERS)


def _has_reasoning_key(messages) -> bool:
    """出站消息里是否携带 reasoning 字段（verbatim 回放产物）"""
    for m in messages or []:
        if isinstance(m, dict) and any(m.get(k) for k in REASONING_PASSTHROUGH_KEYS):
            return True
    return False


def _strip_reasoning_keys(messages) -> None:
    """就地剥掉所有消息上的 reasoning 字段（400 拒收后的一次性降级重发）"""
    for m in messages or []:
        if isinstance(m, dict):
            for key in REASONING_PASSTHROUGH_KEYS:
                m.pop(key, None)


def _is_payload_too_large(e: BaseException) -> bool:
    """HTTP 413 / 请求体过大判定：网关裸 413（nginx 无 provider 措辞）与包装异常都认；
    urllib HTTPError 顺带读响应体补判，无状态码的包装错误按短语兜底"""
    status = e.code if isinstance(e, urllib.error.HTTPError) else getattr(e, "status_code", None)
    if status == 413:
        return True
    text = str(e)
    if isinstance(e, urllib.error.HTTPError):
        try:
            text += " " + e.read(8192).decode("utf-8", errors="replace")
        except Exception:
            pass
    tl = text.lower()
    return any(marker in tl for marker in _PAYLOAD_TOO_LARGE_MARKERS) or (
        not isinstance(status, int) and "too large" in tl
    )


def _rescale_data_url(url: str, scale: float) -> Optional[str]:
    """data URL 图片按 scale 缩边重编码（JPEG/PNG/WebP，JPEG 转 RGB）；失败或无须缩返回 None"""
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        return None
    try:
        import base64
        import io
        from PIL import Image

        head, b64 = url.split(";base64,", 1)
        mime = head[5:]
        with Image.open(io.BytesIO(base64.b64decode(b64))) as img:
            w, h = img.size
            nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
            if nw >= w and nh >= h:
                return None
            small = img.resize((nw, nh), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            if "jpeg" in mime or "jpg" in mime:
                small.convert("RGB").save(buf, "JPEG", quality=88)
                out_mime = "image/jpeg"
            elif "webp" in mime:
                small.save(buf, "WEBP")
                out_mime = "image/webp"
            else:
                # 其余格式统一重出 PNG（gif 只取首帧），mime 一并改写保证自洽
                small.save(buf, "PNG")
                out_mime = "image/png"
        return f"data:{out_mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
    except Exception:
        return None


def _shrink_payload_images(messages: list, scale: float, originals: dict) -> int:
    """把当前回合（最后一条 user 起）的 image_url 块按 scale 相对原图缩边；
    当前回合无图时全量兜底。originals 记录原 URL 保证逐次相对原图而非逐级压缩；
    复制 part 对象再改写，避免污染会话存档里的共享块。返回实际处理的图片数"""
    def _img_parts(content) -> list:
        if not isinstance(content, list):
            return []
        return [
            (i, p) for i, p in enumerate(content)
            if isinstance(p, dict) and p.get("type") == "image_url"
            and isinstance((p.get("image_url") or {}).get("url"), str)
            and (p["image_url"]["url"]).startswith("data:")
        ]

    targets, cur = [], []
    for m in messages or []:
        if m.get("role") == "user":
            cur = []
        if _img_parts(m.get("content")):
            cur.append(m)
    targets = cur or [m for m in messages or [] if _img_parts(m.get("content"))]

    done = 0
    for m in targets:
        new_c = None
        for i, p in _img_parts(m.get("content")):
            iu = p.get("image_url") or {}
            base = originals.get(id(p)) or iu.get("url")
            if not isinstance(base, str) or not base:
                continue
            new_url = _rescale_data_url(base, scale)
            if not new_url:
                continue
            if new_c is None:
                new_c = list(m["content"])  # 复制列表与块，不动会话共享对象
                m["content"] = new_c
            np_ = dict(p)
            np_["image_url"] = {**iu, "url": new_url}
            new_c[i] = np_
            originals[id(np_)] = base
            done += 1
    return done


def _tri_state(value) -> Optional[bool]:
    """高级设置开关三态解析：None=跟随；字符串布尔（手写配置）按文本容错"""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
        return None
    return value if isinstance(value, bool) else None


def _thinking_effort_of(model_effort, advanced, model_override=False) -> str:
    """解析最终思考强度；none 表示请求关闭思考。

    显式 /effort 模型值优先于提供商强度覆盖；提供商关闭开关仍保持最高优先级。
    """
    mode = _tri_state((advanced or {}).get("thinking_enabled"))
    if mode is False:
        return "none"
    model_value = str(model_effort or "none").strip().lower()
    if model_override:
        return model_value if model_value in THINKING_OPTIONS else "none"
    override = str((advanced or {}).get("thinking_effort") or "").strip().lower()
    if override in THINKING_OPTIONS:
        return override
    if mode is True and model_value == "none":
        return "high"
    return model_value if model_value in THINKING_OPTIONS else "none"


def get_system_prompt(config=None, files: Optional[List[str]] = None, **kwargs) -> str:
    """从 core/prompts 加载系统提示词（占位符替换）；files 覆盖默认文件组"""
    return prompt_loader.get_system_prompt(config=config, files=files, **kwargs)

class _StreamAggregate:
    """流式 chunk 聚合器：content/reasoning_content/tool_calls 增量累积，
    产出伪 OpenAI 响应（复用 _normalize 第三分支做 arguments 解析/id 补齐/reasoning 分流）。
    parts 列表 + 末次 join，规避 str += 的 O(n²)。"""

    def __init__(self, on_delta=None):
        self.on_delta = on_delta
        self.content_parts: list = []
        self.reasoning_parts: list = []
        self.reasoning_field: Optional[str] = None  # 首个思考增量所在的 wire 字段名
        self.tool_buckets: dict = {}
        self.tool_order: list = []
        self.usage = None
        self.error: Optional[Exception] = None
        self.finished = False
        self.finish_reason: Optional[str] = None
        self.dropped_chunks = 0
        self.produced = 0      # 已回调增量数

    def _emit(self, kind: str, piece: str) -> None:
        if not piece:
            return
        if self.on_delta is not None:
            try:
                self.on_delta(kind, piece)
            except Exception as e:
                log.warn("流式回调异常（忽略）: %s", e)
        self.produced += 1

    def add_reasoning(self, piece: str, field: Optional[str] = None) -> None:
        if not piece:
            return
        if field and not self.reasoning_field:
            self.reasoning_field = field
        self.reasoning_parts.append(piece)
        self._emit("reasoning", piece)

    def add_content(self, piece: str) -> None:
        if not piece:
            return
        self.content_parts.append(piece)
        self._emit("content", piece)

    def add_tool_delta(self, index: int, call_delta: dict) -> None:
        bucket = self.tool_buckets.get(index)
        if bucket is None:
            bucket = {"id": "", "name": "", "arguments": ""}
            self.tool_buckets[index] = bucket
            self.tool_order.append(index)
        if call_delta.get("id"):
            bucket["id"] = call_delta["id"]
        fn = call_delta.get("function") or {}
        if fn.get("name"):
            bucket["name"] += fn["name"]
        if fn.get("arguments"):
            bucket["arguments"] += fn["arguments"]

    def set_usage(self, usage) -> None:
        if usage:
            self.usage = usage

    @property
    def produced_any(self) -> bool:
        return self.produced > 0 or bool(self.tool_buckets)

    def to_response(self) -> dict:
        tool_calls = [
            {
                "id": self.tool_buckets[index]["id"],
                "type": "function",
                "function": {
                    "name": self.tool_buckets[index]["name"],
                    "arguments": self.tool_buckets[index]["arguments"] or "{}",
                },
            }
            for index in self.tool_order
        ]
        return {
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "".join(self.content_parts),
                        self.reasoning_field or "reasoning_content": "".join(self.reasoning_parts),
                        "tool_calls": tool_calls,
                    },
                    "finish_reason": self.finish_reason or ("tool_calls" if tool_calls else "stop"),
                }
            ],
            "usage": self.usage or {},
        }


class LLM:
    def __init__(self, config):
        self.config = config
        self.meter = tokenmod.TokenMeter(config.model_name)
        self.meter.context_window = getattr(config, "context_window", 0) or 0
        self.meter.model = config.model_name
        self.client = None
        self._client_provider_id = None
        # 在途流登记册：并发子代理可能同时多条流在飞，取消时逐条关闭
        self._inflight_resps: set = set()
        self._inflight_lock = threading.Lock()
        self._cancel = threading.Event()
        self._build_client()

    # ----- 取消（异步回合中断） -----

    def cancel(self) -> None:
        """请求中断：置标记并关闭在途连接（openai SDK/httpx 与 urllib SSE 句柄均立即生效）。

        并发子代理可能同时有多条在途流，全部登记在册、逐个关闭。"""
        self._cancel.set()
        client = self.client
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception:
                pass
        self.client = None
        self._client_provider_id = None
        with self._inflight_lock:
            resps = list(self._inflight_resps)
            self._inflight_resps.clear()
        for resp in resps:
            try:
                resp.close()
            except Exception:
                pass
        log.info("LLM 请求取消：已关闭 %d 条在途连接", len(resps))

    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def reset_cancel(self) -> None:
        self._cancel.clear()

    def _build_client(self, provider_id: Optional[str] = None, api_key: Optional[str] = None,
                      base_url: Optional[str] = None) -> None:
        """构建 OpenAI 兼容客户端；可按 provider 指定 key/base_url"""
        self.client = None
        pid = provider_id or getattr(self.config, "provider_id", None) or self.config.data.get("active_provider_id")
        key = api_key if api_key is not None else getattr(self.config, "api_key", "")
        base = base_url if base_url is not None else getattr(self.config, "base_url", "") or ""
        base = normalize_base_url(base or "")
        timeout = self._request_timeout() or None  # 0/负值=不限时 → None
        if HAS_OPENAI and key:
            try:
                # max_retries=0：重试统一由外层 retry_times 控制（避免 SDK 默认 2 次叠加成 12 次最坏重试）；
                # timeout 是单次请求整体超时（含流式迭代）
                kwargs = {"api_key": key, "base_url": base, "max_retries": 0, "timeout": timeout}
                # 中转站/网关常在空闲 30-60s 后静默掐断 keep-alive 连接（不发 close_notify），
                # httpx 连接池默认永久保留空闲连接，复用僵尸连接时请求写入已关闭 socket，
                # 表现为 Connection error 且请求从未到达服务端。客户端先于服务端淘汰空闲连接即可免疫。
                try:
                    expiry = float(((self.config.data or {}).get("llm") or {}).get("keepalive_expiry", 25))
                except (TypeError, ValueError):
                    expiry = 25.0
                if HAS_HTTPX and expiry > 0:
                    kwargs["http_client"] = httpx.Client(
                        limits=httpx.Limits(
                            max_connections=100,
                            max_keepalive_connections=20,
                            keepalive_expiry=expiry,
                        ),
                        timeout=timeout,
                    )
                self.client = openai.OpenAI(**kwargs)  # type: ignore[union-attr]
                self._client_provider_id = pid
                log.debug("OpenAI 客户端已构建 provider=%s base=%s", pid, base)
            except Exception as e:
                self.client = None
                log.warn("OpenAI 客户端构建失败: %s", e)
        else:
            log.debug(
                "未构建 OpenAI 客户端: openai=%s api_key=%s provider=%s",
                HAS_OPENAI,
                bool(key),
                pid,
            )

    def refresh_from_config(self, config) -> None:
        self.config = config
        self.meter.set_model(config.model_name, getattr(config, "context_window", 0) or 0)
        self._build_client()
        self.query_balance()

    def resolve_request(self, model: Optional[str] = None) -> dict:
        """按任务/激活模型解析该次请求的 provider 凭证与 model_id

        DeepSeek/SenseNova 等多 provider 场景：model 属于谁就用谁的 api_key/base_url，
        """
        cfg = self.config
        name = model or getattr(cfg, "model_name", None) or cfg.active_model_name()
        #先直查；都未命中且为model_id形式时，用生成器计数判定歧义
        row = cfg.resolve_model_row(name)
        if row is None:
            row = cfg.find_model(name)
        if row is None:
            hits = 0
            for provider in cfg.providers():
                for m in provider.get("models") or []:
                    if (m.get("model_id") or "") == name:
                        hits += 1
                        if hits > 1:
                            return {"ok": False, "model_name": name, "error": f"模型 ID 有歧义，请使用完整 model_name: {name}"}
        if row is None or not row.get("api_key"):
            active_name = cfg.active_model_name()
            active_row = cfg.find_model(active_name)
            if active_row and active_row.get("api_key"):
                log.warn("模型 %s 不可用（无凭证/未找到），回退 %s", name, active_name)
                row = active_row
            else:
                log.warn("模型 %s 不可用，且激活模型亦无凭证", name)
                return {
                    "model_id": getattr(cfg, "model", "") or "",
                    "api_key": getattr(cfg, "api_key", "") or "",
                    "base_url": normalize_base_url(getattr(cfg, "base_url", "") or ""),
                    "provider_id": getattr(cfg, "provider_id", "") or "",
                    "temperature": getattr(cfg, "temperature", 1.0),
                    "max_tokens": getattr(cfg, "max_tokens", 2048),
                    "model_name": name,
                    "advanced": {},
                    "ok": False,
                }
        provider = cfg.find_provider(row.get("provider_id") or "") or {}
        advanced = provider.get("advanced")
        return {
            "model_id": row.get("model_id") or "",
            "api_key": row.get("api_key") or "",
            "base_url": normalize_base_url(row.get("base_url") or ""),
            "provider_id": row.get("provider_id") or "",
            # 0 是合法配置值（贪心解码），判缺省用 is None 而非 or
            "temperature": getattr(cfg, "temperature", 1.0) if row.get("temperature") is None else row.get("temperature"),
            "max_tokens": row.get("max_tokens") or getattr(cfg, "max_tokens", 2048),
            "model_name": row.get("model_name") or name,
            "thinking_effort": row.get("thinking_effort") or "none",
            "thinking_effort_explicit": bool(row.get("thinking_effort_explicit", False)),
            # 提供商级高级设置（请求携带温度/思考覆盖/思考字段名），缺省为空 dict
            "advanced": advanced if isinstance(advanced, dict) else {},
            "ok": True,
        }

    def _headers(self, req: Optional[dict] = None) -> dict:
        key = (req or {}).get("api_key") or getattr(self.config, "api_key", "")
        return {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }

    def _chat_url(self, req: Optional[dict] = None) -> str:
        base = (req or {}).get("base_url") or getattr(self.config, "base_url", "") or ""
        return f"{normalize_base_url(base or '')}/chat/completions"

    def _http_chat(self, payload: dict, req: Optional[dict] = None) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._chat_url(req), data=body, headers=self._headers(req), method="POST"
        )
        with urllib.request.urlopen(request, timeout=self._request_timeout() or None) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _request_timeout(self) -> float:
        """单次 LLM 请求超时秒数（llm.request_timeout，默认 180；<=0 不限时→回落 None）"""
        try:
            value = float((self.config.data or {}).get("llm", {}).get("request_timeout", 180))
        except (TypeError, ValueError):
            value = 180.0
        return value if value > 0 else 0.0

    # ----- 流式（SSE）：双路径聚合，产出伪 OpenAI 响应复用 _normalize -----

    @staticmethod
    def _feed_chunk(agg: "_StreamAggregate", data: dict) -> None:
        """把单个 SSE chunk / SDK chunk / 完整响应 dict 喂给聚合器（delta 与 message 形态兼容）"""
        if data.get("usage"):
            agg.set_usage(data["usage"])
        choices = data.get("choices") or []
        if not choices:
            return  # usage 终块 choices 为空
        head = choices[0] or {}
        if head.get("finish_reason") is not None:
            agg.finished = True
            agg.finish_reason = str(head.get("finish_reason") or "")
        delta = head.get("delta") or head.get("message") or {}
        field, reasoning_value = _reasoning_entry(delta)
        agg.add_reasoning(reasoning_value, field=field)
        agg.add_content(delta.get("content") or "")
        for i, tc in enumerate(delta.get("tool_calls") or []):
            if isinstance(tc, dict):
                # 流式 delta 带 index；完整响应无 index 时按位置分桶
                idx = tc.get("index")
                agg.add_tool_delta(idx if isinstance(idx, int) else i, tc)

    def _finish_stream(self, agg: "_StreamAggregate", exc: Optional[Exception]) -> Optional["_StreamAggregate"]:
        """保存原始异常，由 chat 统一分类和重试"""
        if self._cancel.is_set():
            return None
        if exc is None and not agg.finished:
            exc = ConnectionError("流式响应意外结束，未收到完成标记")
        if exc is None:
            return agg
        if agg.produced_any:
            agg.error = exc
            log.warn("流式传输中断，已产出 %d 片: %s", agg.produced, exc)
            return agg
        raise exc

    def _sdk_payload(self, payload: dict, req: Optional[dict] = None) -> dict:
        """把 OpenAI SDK 不认识的请求体键移入 extra_body"""
        body = dict(payload)
        advanced = (req or {}).get("advanced") or {}
        sdk_fields = {
            "model", "messages", "max_tokens", "max_completion_tokens", "temperature", "top_p", "n",
            "stream", "stop", "presence_penalty", "frequency_penalty", "logit_bias", "user",
            "response_format", "seed", "tools", "tool_choice", "parallel_tool_calls", "functions",
            "function_call", "stream_options", "service_tier", "reasoning_effort", "extra_body",
            "logprobs", "top_logprobs", "modalities", "prediction", "audio", "metadata", "store",
            "prompt_cache_key", "safety_identifier",
        }
        thinking_keys = {
            str(advanced.get("thinking_effort_field") or "reasoning_effort").strip() or "reasoning_effort",
            str(advanced.get("thinking_enabled_field") or "enable_thinking").strip() or "enable_thinking",
        }
        custom_body = advanced.get("custom_body")
        custom_body = custom_body if isinstance(custom_body, list) else []
        custom_keys = {
            str(item.get("key") or "").strip()
            for item in custom_body
            if isinstance(item, dict) and item.get("enabled", True)
        }
        extension_keys = thinking_keys | (custom_keys - sdk_fields)
        extra = {key: body.pop(key) for key in extension_keys if key in body}
        if extra:
            existing = body.pop("extra_body", None)
            body["extra_body"] = {**(existing if isinstance(existing, dict) else {}), **extra}
        return body

    def _include_stream_usage(self, req: Optional[dict]) -> bool:
        """是否携带 stream_options.include_usage；部分中转/本地端点会因此挂起，
        可在 provider.advanced.send_stream_options=false 关闭（默认开启）"""
        advanced = (req or {}).get("advanced") or {}
        return advanced.get("send_stream_options", True) is not False

    def _native_chat_stream(self, payload: dict, req: dict, on_delta) -> Optional["_StreamAggregate"]:
        """openai SDK 流式：逐 chunk 聚合并回调增量；返回 None 表示已取消"""
        agg = _StreamAggregate(on_delta)
        kwargs = dict(self._sdk_payload(payload, req))
        kwargs["stream"] = True
        if self._include_stream_usage(req):
            kwargs["stream_options"] = {"include_usage": True}
        resp = self.client.chat.completions.create(**kwargs)  # type: ignore[union-attr]
        with self._inflight_lock:
            self._inflight_resps.add(resp)
        try:
            for chunk in resp:
                if self._cancel.is_set():
                    return None
                data = chunk.model_dump() if hasattr(chunk, "model_dump") else chunk
                self._feed_chunk(agg, data if isinstance(data, dict) else {})
            return self._finish_stream(agg, None)
        except Exception as e:
            return self._finish_stream(agg, e)
        finally:
            with self._inflight_lock:
                self._inflight_resps.discard(resp)
            try:
                resp.close()
            except Exception:
                pass

    def _http_chat_stream(self, payload: dict, req: Optional[dict], on_delta) -> Optional["_StreamAggregate"]:
        """urllib 降级流式：SSE 行迭代解析（timeout=120 语义自动变为块间超时）；None 表示已取消"""
        agg = _StreamAggregate(on_delta)
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        if self._include_stream_usage(req):
            stream_payload["stream_options"] = {"include_usage": True}
        body = json.dumps(stream_payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self._chat_url(req), data=body, headers=self._headers(req), method="POST"
        )
        resp = urllib.request.urlopen(request, timeout=self._request_timeout() or None)
        with self._inflight_lock:
            self._inflight_resps.add(resp)
        try:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" not in content_type:
                self._feed_chunk(agg, json.loads(resp.read().decode("utf-8")))
                agg.finished = True
                return self._finish_stream(agg, None)
            dropped = 0
            for raw_line in resp:
                if self._cancel.is_set():
                    return None
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data_text = line[5:].strip()
                if data_text == "[DONE]":
                    agg.finished = True
                    break
                try:
                    data = json.loads(data_text)
                except json.JSONDecodeError:
                    dropped += 1
                    continue
                self._feed_chunk(agg, data)
            if dropped:
                agg.dropped_chunks = dropped
                log.warn("流式响应解析失败 %d 片", dropped)
                if agg.tool_buckets:
                    agg.error = ConnectionError(
                        f"流式响应解析失败 {dropped} 片，工具调用参数可能不完整"
                    )
            return self._finish_stream(agg, None)
        except Exception as e:
            return self._finish_stream(agg, e)
        finally:
            with self._inflight_lock:
                self._inflight_resps.discard(resp)
            try:
                resp.close()
            except Exception:
                pass

    def _native_chat(self, payload: dict, req: Optional[dict] = None, on_delta=None):
        req = req or {}
        provider_id = req.get("provider_id")
        api_key = req.get("api_key")
        base_url = req.get("base_url")
        if HAS_OPENAI and api_key:
            if self.client is None or self._client_provider_id != provider_id:
                self._build_client(provider_id=provider_id, api_key=api_key, base_url=base_url)
            if self.client is not None:
                if on_delta is not None:
                    return self._native_chat_stream(payload, req, on_delta)
                client = self.client
                resp = client.chat.completions.create(**self._sdk_payload(payload, req))
                return resp.model_dump() if hasattr(resp, "model_dump") else resp
        if on_delta is not None:
            return self._http_chat_stream(payload, req, on_delta)
        return self._http_chat(payload, req)

    def query_balance(self) -> Optional[float]:
        """余额查询：provider.balance_url 支持时写入 meter；否则 None"""
        url = getattr(self.config, "balance_url", "") or ""
        if not url:
            self.meter.set_balance(None)
            return None
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            log.warn("余额查询失败: %s", e)
            self.meter.set_balance(None)
            return None
        amount = None
        currency = ""
        if isinstance(data, dict):
            for key in ("balance", "total_balance", "available_balance", "amount", "credit"):
                if key in data and data[key] is not None:
                    try:
                        amount = float(data[key])
                        break
                    except (TypeError, ValueError):
                        continue
            for key in ("currency", "unit"):
                if data.get(key):
                    currency = str(data[key])
            if amount is None and isinstance(data.get("data"), dict):
                inner = data["data"]
                for key in ("balance", "available_balance", "total_balance"):
                    if key in inner:
                        try:
                            amount = float(inner[key])
                            break
                        except (TypeError, ValueError):
                            continue
        if amount is not None:
            log.info("余额查询成功: %s%s", amount, currency)
        else:
            log.debug("余额接口未返回可识别字段")
        self.meter.set_balance(amount, currency=currency, source="api")
        return amount

    @staticmethod
    def _ensure_call_id(call_id: Any) -> str:
        """
        确保 tool_call_id 符合模型 API 约束（通常 ≤64 字符）。
        BAWCode 内部 id 形如 call-{uuid}#{hex32}（74字符），直接发送会触发 400。
        压缩策略确定性（同输入必同输出），保证 tool_call / tool_result 配对不错乱。
        """
        if not call_id:
            return f"call_{uuid.uuid4().hex[:12]}"
        s = str(call_id)
        if len(s) <= 64:
            return s
        # 压缩：保留前缀 + sha1 摘要，输出长度固定 64
        digest = hashlib.sha1(s.encode("utf-8")).hexdigest()  # 40 hex
        # 64 - 40 - 1（连接符）= 23 字符前缀
        prefix = s[:23]
        return f"{prefix}#{digest}"

    @staticmethod
    def _map_api_messages(messages: List[dict]) -> List[dict]:
        """组装 DeepSeek/OpenAI Tool Calls 协议消息，透传 tool_call_id / tool_calls"""
        out: List[dict] = []
        for m in messages or []:
            role = m.get("role") or "user"
            content = m.get("content")
            if content is None:
                content = ""
            # content 原样出站：str 或数组形态（多模态图片块）均透传
            item: dict = {"role": role, "content": content if isinstance(content, (str, list)) else str(content)}
            if m.get("name"):
                item["name"] = m["name"]
            if role == "assistant":
                # verbatim 回放的 reasoning 字段白名单透传（_api_session_item 按 thinking_field 产出）
                for key in REASONING_PASSTHROUGH_KEYS:
                    value = m.get(key)
                    if value:
                        item[key] = value
            if role == "tool":
                # DeepSeek：tool 消息必须携带 tool_call_id；缺 id 不降级为 system（会破坏配对）
                tcid = m.get("tool_call_id")
                if tcid:
                    # 与 assistant 出站 tool_calls 同步压缩，保证配对
                    item["tool_call_id"] = LLM._ensure_call_id(tcid)
                else:
                    log.warn("丢弃无 tool_call_id 的 tool 消息: tool=%s", m.get("tool_name") or m.get("name") or "tool")
                    continue
            if role == "assistant" and m.get("tool_calls"):
                calls = []
                for c in m["tool_calls"]:
                    if not isinstance(c, dict):
                        continue
                    fn_name = c.get("name") or (c.get("function") or {}).get("name") or ""
                    args = c.get("arguments")
                    if args is None:
                        args = (c.get("function") or {}).get("arguments") or "{}"
                    try:
                        parsed = json.loads(args) if isinstance(args, str) else args
                        if isinstance(parsed, dict):
                            parsed = register.sanitize_args(fn_name, parsed)["args"]
                        args = json.dumps(parsed, ensure_ascii=False) if isinstance(parsed, (dict, list)) else "{}"
                    except (json.JSONDecodeError, TypeError, ValueError):
                        args = "{}"
                    calls.append(
                        {
                            "id": LLM._ensure_call_id(c.get("id")),
                            "type": "function",
                            "function": {"name": fn_name, "arguments": args},
                        }
                    )
                if calls:
                    item["tool_calls"] = calls
                    if not item["content"]:
                        item["content"] = None
            out.append(item)
        return out

    def chat(
        self,
        messages: List[dict],
        tools: Optional[List[dict]] = None,
        temperature: Optional[float] = None,
        model: Optional[str] = None,
        on_delta=None,
        on_payload_overflow=None,
    ) -> dict:
        """调用 LLM

        相关处理：
        HTTP 413（请求体过大）走渐进缩图重发：本轮图片每步相对原图再缩 10%、最多 5 次；仍超则调 on_payload_overflow() 做回合间维护换一组新消息再发一次。
        失败尝试不计成功用量，不返回未完成工具调用。
        """
        if self._cancel.is_set():
            return {"content": "", "tool_calls": [], "error": CANCELLED}
        self.meter.measure_context(messages)
        req = self.resolve_request(model)
        if req.get("error"):
            return {"content": "", "tool_calls": [], "error": req["error"], "error_fatal": True}
        advanced = req.get("advanced") or {}
        if not isinstance(advanced, dict):
            advanced = {}
        model_id = req.get("model_id") or req.get("model_name") or ""
        payload = {
            "model": model_id,
            "messages": self._map_api_messages(messages),
            "max_tokens": int(req.get("max_tokens") or 2048),
        }
        # 温度默认不携带（避免中转/厂商因固定温度报错或限制采样）；高级设置勾选
        # "携带温度"或调用方显式传入时才发送
        if temperature is not None:
            payload["temperature"] = temperature
        elif _tri_state(advanced.get("send_temperature")):
            payload["temperature"] = req.get("temperature", 1.0)
        effort = _thinking_effort_of(
            req.get("thinking_effort"), advanced,
            model_override=bool(req.get("thinking_effort_explicit", False)),
        )
        effort_field = str(advanced.get("thinking_effort_field") or "reasoning_effort").strip() or "reasoning_effort"
        enabled_field = str(advanced.get("thinking_enabled_field") or "enable_thinking").strip() or "enable_thinking"
        disable_intent = (
            _tri_state(advanced.get("thinking_enabled")) is False
            or str(advanced.get("thinking_effort") or "").strip().lower() == "none"
            or (bool(req.get("thinking_effort_explicit", False))
                and str(req.get("thinking_effort") or "").strip().lower() == "none")
            or "thinking_effort_field" in advanced
            or "thinking_enabled_field" in advanced
        )
        if effort != "none":
            payload[effort_field] = effort
            payload[enabled_field] = True
        elif disable_intent:
            payload[effort_field] = "none"
            payload[enabled_field] = False
        if tools:
            payload["tools"] = tools
            # DeepSeek 思考模式不支持 required/指定 function，固定 auto
            payload["tool_choice"] = "auto"
        custom_body = advanced.get("custom_body")
        custom_body = custom_body if isinstance(custom_body, list) else []
        preset_items = {
            preset: next(
                (row for row in custom_body if isinstance(row, dict) and row.get("preset") == preset),
                None,
            )
            for preset in ("thinking_effort", "thinking_enabled")
        }
        preset_values = {
            preset: payload.pop(default_key, None)
            for preset, default_key in (
                ("thinking_effort", effort_field),
                ("thinking_enabled", enabled_field),
            )
            if preset_items[preset] is not None
        }
        for preset, default_key in (
            ("thinking_effort", effort_field),
            ("thinking_enabled", enabled_field),
        ):
            item = preset_items[preset]
            if not item or not item.get("enabled", True):
                continue
            key = str(item.get("key") or default_key).strip()
            if not key:
                continue
            value = preset_values[preset] if item.get("inherit", True) else item.get("value")
            if value is not None or not item.get("inherit", True):
                payload[key] = value
        for item in custom_body:
            if not isinstance(item, dict) or item.get("preset") or not item.get("enabled", True):
                continue
            key = str(item.get("key") or "").strip()
            if key:
                payload[key] = item.get("value")
        streaming = bool(on_delta) and bool((self.config.data or {}).get("llm", {}).get("stream", True))
        if not req.get("api_key"):
            log.warn("未配置可用 api_key，LLM 请求被拒绝 model=%s", model_id)
            hooked = hooks.call_hook(
                "llm_request", {"messages": messages, "tools": tools, "payload": payload}, default=None
            )
            if hooked is None:
                return {"content": "", "tool_calls": [], "error": "未配置 api_key", "error_fatal": True}
            return self._normalize(hooked, keep_reasoning=bool(tools))

        retry_times = int(self.config.data.get("llm", {}).get("retry_times", 3))
        retry_delay = float(self.config.data.get("llm", {}).get("retry_delay", 1.0))
        attempt = 0
        args_retry = 0
        last_error = None
        error_fatal = False
        shrink_step = 0          # 413 渐进缩图已用步数（不占用网络重试预算）
        maintenance_used = False  # 回合间维护一次性标记
        reasoning_degrade_used = False  # reasoning 字段被端点拒收后剥键重发的一次性标记
        img_originals: dict = {}  # id(part)→原图 URL，逐次缩放相对原图
        start = time.monotonic()
        log.debug(
            "LLM 请求 provider=%s model=%s messages=%d tools=%d",
            req.get("provider_id"),
            model_id,
            len(payload["messages"]),
            len(tools or []),
        )
        while attempt <= max(retry_times, 0):
            if self._cancel.is_set():
                return {"content": "", "tool_calls": [], "error": CANCELLED}
            try:
                external = hooks.call_hook(
                    "llm_request",
                    {"messages": messages, "tools": tools, "payload": payload},
                    default=None,
                )
                if external is not None:
                    data = external  # 外部 hook 整段转发，保持非流式语义
                elif streaming:
                    try:
                        agg: Optional["_StreamAggregate"] = self._native_chat(payload, req, on_delta=on_delta)  # type: ignore[assignment]
                    except Exception as stream_err:
                        if self._cancel.is_set():
                            return {"content": "", "tool_calls": [], "error": CANCELLED}
                        if not _stream_unsupported(stream_err):
                            raise
                        log.warn("服务端拒绝流式参数，降级非流式: %s", stream_err)
                        streaming = False
                        data = self._native_chat(payload, req)
                    else:
                        if agg is None or self._cancel.is_set():
                            return {"content": "", "tool_calls": [], "error": CANCELLED}
                        if agg.error:
                            # 清空失败尝试，避免直播拼接和半成品工具执行
                            if on_delta is not None:
                                try:
                                    on_delta("reset", "")
                                except Exception as callback_err:
                                    log.warn("流式重置回调异常: %s", callback_err)
                            raise agg.error
                        data = agg.to_response()
                else:
                    data = self._native_chat(payload, req)
                result = self._normalize(data, keep_reasoning=bool(tools))
                raw_result = result.get("raw")
                usage = raw_result.get("usage") if isinstance(raw_result, dict) else None
                self.meter.record_api_usage(usage)
                self._account_completion(result)
                log.info(
                    "LLM 响应 model=%s content=%d字 tool_calls=%d 用时=%.2fs（第%d次尝试）",
                    model_id,
                    len(result.get("content") or ""),
                    len(result.get("tool_calls") or []),
                    time.monotonic() - start,
                    attempt + 1,
                )
                bad_args = [
                    c for c in (result.get("tool_calls") or [])
                    if isinstance(c, dict) and c.get("args_error")
                ]
                truncated = str(result.get("finish_reason") or "") == "length"
                if (bad_args or truncated) and args_retry < 1 and result.get("tool_calls"):
                    args_retry += 1
                    log.warn(
                        "工具调用参数不完整（finish_reason=%s，解析失败=%d），重试一次",
                        result.get("finish_reason") or "-", len(bad_args),
                    )
                    if on_delta is not None:
                        try:
                            on_delta("reset", "")
                        except Exception as callback_err:
                            log.warn("流式重置回调异常: %s", callback_err)
                    retry_messages = list(payload.get("messages") or [])
                    notice = {
                        "role": "system",
                        "content": (
                            "上一次工具调用参数不是完整 JSON 或输出被截断。"
                            "请只输出当前工具 schema 中声明的参数，保持 JSON 完整；"
                            "不要枚举其他工具的参数。"
                        ),
                    }
                    insert_at = 0
                    for idx, msg in enumerate(retry_messages):
                        if isinstance(msg, dict) and msg.get("role") == "system":
                            insert_at = idx + 1
                        else:
                            break
                    retry_messages.insert(insert_at, notice)
                    payload["messages"] = retry_messages
                    continue
                return result
            except Exception as e:
                if self._cancel.is_set():
                    return {"content": "", "tool_calls": [], "error": CANCELLED}
                last_error = e
                attempt += 1
                log.warn("LLM 调用失败(第%d/%d次): %s", attempt, max(retry_times, 0) + 1, e)
                log.debug("异常详情:\n%s", traceback.format_exc())
                if _is_payload_too_large(e):
                    # 渐进缩图重发：每步相对原图再缩10%、最多5次到 50%
                    if shrink_step < _PAYLOAD_SHRINK_MAX:
                        scale = max(
                            _PAYLOAD_SHRINK_FLOOR,
                            round(1.0 - _PAYLOAD_SHRINK_STEP * (shrink_step + 1), 2),
                        )
                        n_img = _shrink_payload_images(
                            cast(list, payload.get("messages") or []), scale, img_originals
                        )
                        if n_img:
                            shrink_step += 1
                            log.warn(
                                "请求体超限(413)，图片缩至原尺寸%d%%重发（第%d/%d次，缩 %d 张）",
                                int(scale * 100), shrink_step, _PAYLOAD_SHRINK_MAX, n_img,
                            )
                            attempt -= 1
                            continue
                    if callable(on_payload_overflow) and not maintenance_used:
                        maintenance_used = True
                        try:
                            new_messages = on_payload_overflow()
                        except Exception as mw:
                            log.warn("回合间维护回调失败: %s", mw)
                            new_messages = None
                        if new_messages:
                            payload["messages"] = new_messages
                            img_originals.clear()
                            log.warn("请求体仍超限，执行回合间维护后重发一次")
                            attempt -= 1
                            continue
                if (
                    not reasoning_degrade_used
                    and _has_reasoning_key(payload.get("messages"))
                    and _is_reasoning_schema_rejection(e)
                ):
                    reasoning_degrade_used = True
                    _strip_reasoning_keys(payload.get("messages"))
                    attempt -= 1
                    log.warn("端点拒收 reasoning 字段，剥离后重发一次: %s", e)
                    continue
                if not _is_retryable_error(e):
                    # 401/404/400 等确定性失败：不做自动重试；error_fatal 供回合层跳过
                    error_fatal = True
                    log.error("不可自动重试的错误（%s.%s），终止自动重试", type(e).__module__, type(e).__name__)
                    break
                if attempt > max(retry_times, 0):
                    break
                if retry_delay > 0 and self._cancel.wait(retry_delay * attempt):
                    return {"content": "", "tool_calls": [], "error": CANCELLED}
                if self._cancel.is_set():
                    return {"content": "", "tool_calls": [], "error": CANCELLED}
                self._build_client(
                    provider_id=req.get("provider_id"),
                    api_key=req.get("api_key"),
                    base_url=req.get("base_url"),
                )
        log.error("LLM 调用最终失败: %s", last_error)
        error_text = f"LLM 调用失败: {last_error}"
        if last_error is not None and _is_payload_too_large(last_error):
            error_text += "请求体超网关体积上限"
        # 错误性质分类透出：transient=网络瞬态（自动重试预算耗尽），fatal=确定性错误；
        # 供无用户交互的后台调用方（bee 协作智能体/子代理）决定是否值得长等待重发。
        # error_fatal 仅在 _is_retryable_error 为 False 时置位，故二者互补
        error_kind = "fatal" if error_fatal else "transient"
        return {
            "content": "",
            "tool_calls": [],
            "error": error_text,
            "error_fatal": error_fatal,
            "error_kind": error_kind,
        }

    def _normalize(self, data: Any, keep_reasoning: bool = False) -> dict:
        """归一化响应；思考字段固定按 _REASONING_FIELDS 顺序探测"""
        if isinstance(data, dict) and data.get("content") is not None and "tool_calls" in data:
            normalized_calls = []
            for c in data.get("tool_calls") or []:
                if not isinstance(c, dict):
                    continue
                normalized_calls.append({**c, "id": self._ensure_call_id(c.get("id"))})
            leaked, content = _split_leaked_thinking(data.get("content") or "")
            return {
                "content": content,
                "reasoning": leaked,
                "tool_calls": normalized_calls,
                "raw": data.get("raw", data),
                "error": data.get("error"),
                "error_fatal": bool(data.get("error_fatal")),
                "error_kind": str(data.get("error_kind") or ""),
                "finish_reason": data.get("finish_reason") or "tool_calls",
            }
        if isinstance(data, dict) and data.get("error") and "choices" not in data:
            return {
                "content": "",
                "tool_calls": [],
                "raw": data,
                "error": data.get("error"),
                "error_fatal": bool(data.get("error_fatal")),
                "error_kind": str(data.get("error_kind") or ""),
            }
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            return {
                "content": str(data.get("result", data)) if isinstance(data, dict) else str(data),
                "tool_calls": [],
                "raw": data if isinstance(data, dict) else {},
            }
        message = choices[0].get("message", {})
        tool_calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            raw_args = function.get("arguments")
            if raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
                raw_args = "{}"
            args_error = False
            raw_text = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    args_error = True
                    args = {}
            except (json.JSONDecodeError, TypeError, ValueError):
                args_error = True
                args = {}
                log.warn(
                    "工具参数 JSON 解析失败: tool=%s len=%d head=%r tail=%r",
                    function.get("name") or "-", len(raw_text),
                    raw_text[:160], raw_text[-160:],
                )
            call_item = {
                "id": self._ensure_call_id(call.get("id")),
                "name": function.get("name"),
                "arguments": args,
                "type": call.get("type") or "function",
            }
            if args_error:
                call_item["args_error"] = True
            tool_calls.append(call_item)
        content = message.get("content") or ""
        reasoning = _reasoning_of(message)
        leaked, content = _split_leaked_thinking(content)
        if leaked:
            reasoning = f"{reasoning}\n{leaked}" if reasoning else leaked
        if reasoning and not content and not keep_reasoning:
            # 无工具的内部文本调用（计划/压缩/判定/refine）：仅思考时顶替 content，保住下游取得到文本；
            # agent 工具轮（keep_reasoning=True）不顶替——思考进 thinking 字段，回合末可整体剥离
            content = reasoning
            reasoning = ""
        # 思考与正文并存时 reasoning 单独返回，由调用方以 thinking 字段随消息留档
        return {
            "content": content,
            "reasoning": reasoning,
            "tool_calls": tool_calls,
            "raw": data,
            "finish_reason": choices[0].get("finish_reason") or "stop",
        }

    def _account_completion(self, result: dict) -> None:
        """本地分词累计本轮输出 token（正文+思考），供提示行实时显示"""
        text = str(result.get("content") or "") + str(result.get("reasoning") or "")
        self.meter.add_turn_output(self.meter.count_text(text))

    def evaluate_tool(self, tool_name: str, args: dict) -> tuple:
        action, reason = policy.evaluate(tool_name, args, getattr(self.config, "mode", policy.MODE_AUTO))
        log.debug("工具策略 %s -> %s(%s)", tool_name, action, reason)
        return action, reason

    def approve_tool_call(self, call: dict) -> bool:
        """自动模式的调用审批：只把单条命令/工具调用的简短上下文交给模型裁决，
        不带对话历史；异常、错误或含糊答复一律拒绝（fail-closed）"""
        name = str(call.get("name") or "")
        args = call.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        context = policy.command_text(name, args)
        if not context.strip():
            context = f"{name} {json.dumps(args, ensure_ascii=False, sort_keys=True)}"
        # 附带 execute_command 接收到的 description（模型对命令意图的自述），供审批模型参考；
        # 主路径 description 已被调用循环剥离到 call 顶层，args 内形态留给提权等直传路径
        description = str(call.get("description") or args.get("description") or "").strip()
        if description and name == "execute_command":
            context = f"{context}\n说明: {description}"
        context = context.strip()[:APPROVAL_CONTEXT_CAP]
        if not context:
            return False
        result = self.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "你是调用安全审批器。只依据给出的单条命令或工具调用判断能否执行："
                        "拒绝破坏性、操作完全不可逆的命令。"
                        "只允许输出 APPROVE 或 REJECT，不要执行命令，不要调用工具。"
                    ),
                },
                {"role": "user", "content": context},
            ]
        )
        if result.get("error") or result.get("tool_calls"):
            log.warn("命令审批失败关闭: %s", result.get("error") or "审批模型返回工具调用")
            return False
        return str(result.get("content") or "").strip().upper() == "APPROVE"

    def execute_approved_tool(self, call: dict) -> dict:
        """确认通过后执行单个工具；before_tool 钩子可改写 args 或拒绝执行。

        参数在执行前按工具 schema 清洗：未声明键丢弃并提示，常见别名自动映射；
        必填缺失或参数 JSON 解析失败时返回带允许参数/示例的结构化错误，不进入工具本体。
        """
        name = call.get("name")
        args = call.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        description = str(call.get("description") or args.get("description") or "")
        args = {k: v for k, v in args.items() if k != "description"}
        args_error = bool(call.get("args_error"))
        dropped_args: list = []
        applied_aliases: dict = {}
        # before_tool（变换链）：返回 {"args": {...}} 改写参数；
        # 返回 {"decision": "deny", "message": "..."} 拒绝执行（不进工具本体）
        if not args_error:
            hooked = hooks.call_hook(
                "before_tool", {"name": name, "args": args, "description": description}, default=None
            )
            if isinstance(hooked, dict):
                if str(hooked.get("decision") or "").lower() in ("deny", "denied", "block", "blocked"):
                    message = str(hooked.get("message") or f"工具 {name} 被 before_tool 钩子拒绝")
                    log.info("工具 %s 被 before_tool 钩子拒绝: %s", name, message)
                    return {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "tool_name": name,
                        "content": message,
                        "type": "tool",
                        "outcome": "denied",
                    }
                if isinstance(hooked.get("args"), dict):
                    args = hooked["args"]
        log.info("执行工具 %s（已确认）", name)
        started = time.monotonic()
        outcome = "ok"
        if args_error:
            sanitized = register.sanitize_args(str(name or ""), {})
            output = register.arg_error_message(
                str(name or ""), sanitized,
                detail="参数不是合法 JSON（可能输出被截断）",
            )
            outcome = "invalid_arguments"
            log.error("工具 %s 参数 JSON 不完整，拒绝执行", name)
        elif not register.has_tool(name or ""):
            output = register.unknown_tool_message(str(name or ""))
            outcome = "tool_not_found"
            log.warn("调用未注册工具: %s", name)
        else:
            sanitized = register.sanitize_args(str(name or ""), args)
            dropped_args = sanitized["dropped"]
            applied_aliases = sanitized["aliases"]
            if sanitized["missing"] or sanitized.get("errors"):
                output = register.arg_error_message(str(name or ""), sanitized)
                outcome = "invalid_arguments"
                log.error(
                    "工具 %s 参数不合法: 缺失=%s 校验=%s",
                    name, sanitized["missing"], sanitized.get("errors"),
                )
            else:
                args = sanitized["args"]
                if dropped_args or applied_aliases:
                    log.warn(
                        "工具 %s 参数清洗: 忽略=%s 别名=%s", name,
                        dropped_args or "-", applied_aliases or "-",
                    )
                # 工具执行期下发本 LLM 的取消事件：命令等待据此提前终止（子代理各持独立事件）
                proc.set_cancel(getattr(self, "_cancel", None))
                try:
                    output = register.call(str(name or ""), **args)
                    log.debug("工具 %s 完成，用时 %.2fs", name, time.monotonic() - started)
                except TypeError as e:
                    output = register.arg_error_message(str(name or ""), sanitized, detail=str(e))
                    outcome = "invalid_arguments"
                    log.error("工具 %s 参数错误: %s", name, e)
                except Exception as e:
                    # 异常原文回喂但头尾限额：超长 traceback 不撑爆上下文，头尾保留定位信息
                    output = f"工具执行错误: {register.truncate_error_text(e)}"
                    outcome = "execution_error"
                    log.error("工具 %s 执行错误: %s", name, e)
                finally:
                    proc.clear_cancel()
        if isinstance(output, dict):
            exit_code = output.get("exit_code")
            exit_status = str(output.get("exit_status") or "")
        else:
            exit_code = getattr(output, "exit_code", None)
            exit_status = str(getattr(output, "exit_status", "") or "")
        if outcome == "ok":
            if isinstance(exit_code, int) and exit_code != 0:
                outcome = "nonzero_exit"
            elif exit_status in ("超时", "已中断"):
                outcome = "timeout" if exit_status == "超时" else "cancelled"
        # 多模态约定：工具返回 dict 可带 "images"/"audios"（本地文件路径列表），摘出随消息携带，
        # 由 add_tool_result 落为 API 数组形态 content；正文取 content 键，无则序列化其余键
        images = None
        audios = None
        if isinstance(output, dict) and (
            (isinstance(output.get("images"), list) and output["images"])
            or (isinstance(output.get("audios"), list) and output["audios"])
        ):
            if isinstance(output.get("images"), list) and output["images"]:
                images = [str(p) for p in output["images"] if p]
            if isinstance(output.get("audios"), list) and output["audios"]:
                audios = [str(p) for p in output["audios"] if p]
            output = {k: v for k, v in output.items() if k not in ("images", "audios")}
            text = output["content"] if isinstance(output.get("content"), str) else json.dumps(output, ensure_ascii=False)
        else:
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        note_parts = []
        if dropped_args:
            note_parts.append("已忽略未声明参数: " + ", ".join(str(k) for k in dropped_args))
        if applied_aliases:
            note_parts.append(
                "已映射别名: " + ", ".join(f"{k}->{v}" for k, v in applied_aliases.items())
            )
        if note_parts:
            note = "\n[参数提示] " + "；".join(note_parts)
            if hasattr(text, "exit_code"):
                text = cast(Any, type(text))(
                    str(text) + note,
                    exit_code=getattr(text, "exit_code", None),
                    output_text=(getattr(text, "output_text", None) or str(text)) + note,
                    exit_status=getattr(text, "exit_status", "未知"),
                )
            else:
                text = str(text) + note
        if outcome == "ok":
            try:
                from core.tools import tool_failure_hint
                if tool_failure_hint(str(text)):
                    outcome = "tool_reported_failure"
            except Exception:
                pass
        hooks.collect_hook(
            "after_tool",
            {"name": name, "args": args, "output": text, "outcome": outcome,
             "exit_code": exit_code, "exit_status": exit_status,
             "dropped_args": dropped_args, "applied_aliases": applied_aliases,
             "elapsed": round(time.monotonic() - started, 3), "description": description},
        )
        result = {
            "role": "tool",
            "tool_call_id": call.get("id"),
            "tool_name": name,
            "content": text,
            "type": "tool",
            "outcome": outcome,
        }
        if dropped_args:
            result["dropped_args"] = dropped_args
        if applied_aliases:
            result["applied_aliases"] = applied_aliases
        if images:
            result["images"] = images
        if audios:
            result["audios"] = audios
        return result

    def refine_prompt(self, prompt: str) -> str:
        external = hooks.call_hook("prompt_refine", {"prompt": prompt}, default=None)
        if isinstance(external, dict) and external.get("prompt"):
            log.debug("prompt_refine 外部接口生效")
            return external["prompt"]
        if isinstance(external, str) and external:
            log.debug("prompt_refine 外部接口生效")
            return external
        if not getattr(self.config, "api_key", ""):
            return prompt
        result = self.chat(
            [
                {"role": "system", "content": "完善用户的编码任务提示，只输出完善后的 prompt。"},
                {"role": "user", "content": prompt},
            ]
        )
        return result.get("content") or prompt

    def generate_plan(self, prompt: str, model: Optional[str] = None, messages: Optional[List[dict]] = None) -> dict:
        external = hooks.call_hook("plan_generate", {"prompt": prompt, "messages": messages or []}, default=None)
        if isinstance(external, dict) and external.get("content"):
            log.info("计划生成（外部接口）: %s", external.get("title", "任务计划"))
            return {
                "title": external.get("title", "任务计划"),
                "content": external["content"],
                "complexity": "high",
            }
        plan_model = model
        if plan_model is None and hasattr(self.config, "get_task_model"):
            plan_model = self.config.get_task_model("plan")
        try:
            system = prompt_loader.get_plan_prompt(prompt, config=self.config)
        except Exception as e:
            log.warn("加载 plan.md 失败: %s", e)
            system = "输出 markdown 计划：目标、步骤、风险、验收。不要执行任务。"
        context = list(messages) if messages is not None else [{"role": "user", "content": prompt}]
        system_parts = [str(m.get("content") or "") for m in context if m.get("role") == "system"]
        system_parts.append(system)
        payload = [{"role": "system", "content": "\n\n".join(p for p in system_parts if p)}]
        payload.extend(m for m in context if m.get("role") != "system")
        result = self.chat(payload, model=plan_model)
        log.info("计划生成: %d字（model=%s）", len(result.get("content") or ""), plan_model or self.config.model)
        # error 透出给工作流判断计划是否生成成功，供重试与中断
        return {
            "title": "任务计划",
            "content": result.get("content") or "暂无计划",
            "complexity": "high",
            "error": result.get("error") or "",
        }

    def confirm_plan(self, plan: dict, action: str, feedback: str = "") -> dict:
        external = hooks.call_hook("plan_confirm", {"plan": plan, "action": action, "feedback": feedback}, default=None)
        if isinstance(external, dict) and external.get("plan"):
            return external["plan"]
        if action == "confirm":
            plan["status"] = "confirmed"
            return plan
        if action == "manual_edit":
            if feedback:
                plan["content"] = feedback
            plan["status"] = "draft"
            return plan
        if action == "llm_modify":
            result = self.chat(
                [
                    {"role": "system", "content": "根据反馈修改计划，输出完整 markdown。"},
                    {"role": "user", "content": f"原计划:\n{plan.get('content')}\n\n反馈:\n{feedback}"},
                ]
            )
            if result.get("content"):
                plan["content"] = result["content"]
            plan["status"] = "draft"
            return plan
        return plan
