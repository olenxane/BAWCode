#该脚本负责工具调用结果的外置存储：超限/被剥离的工具输出以调用id哈希为文件名落盘，供模型后续用 read 工具分批回读；提供 token 计量切片、原子写入与会话清理。
#文件命名格式：data/toolcalls/{project_id}/{session_id}/call-{sha256}.txt
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from core import tokens as token_mod
from core.log import get_logger

log = get_logger("toolstore")

_ROOT = Path(__file__).resolve().parent.parent

_HEADER_TITLE = "[BAWCode 工具调用记录]"


def store_dir(config, project_id: str, session_id: str) -> Path:
    """外置存储目录：data/toolcalls/{project_id}/{session_id}，project_id 为空回落 _default"""
    ctx_cfg = (getattr(config, "data", None) or {}).get("context", {})
    raw = ctx_cfg.get("persist_dir") or "data/toolcalls"
    base = Path(raw) if Path(raw).is_absolute() else _ROOT / raw
    return base / (project_id or "_default") / (session_id or "_default")


def count_tokens_safe(text: str, model: str = "") -> int:
    """token 计数兜底：tiktoken 不可用时按字符数折半，与 memory 退化口径一致"""
    if not text:
        return 0
    try:
        return token_mod.count_tokens(text, model)
    except Exception:
        return max(1, len(text) // 2)


def slice_to_tokens(text: str, cap: int, model: str = "") -> str:
    """截取不超过 cap tokens 的头部切片；tiktoken 缺失时退化为 cap*2 字符"""
    if cap <= 0 or not text:
        return ""
    try:
        enc = token_mod._encoding_for_model(model)
        if enc is None:
            raise RuntimeError("tiktoken 不可用")
        ids = enc.encode(text, disallowed_special=())
        if len(ids) <= cap:
            return text
        return enc.decode(ids[:cap])
    except Exception:
        keep = cap * 2
        return text if len(text) <= keep else text[:keep]


def slice_head_tail(text: str, cap: int, model: str = "", tail_ratio: float = 0.4) -> str:
    """头尾双段切片：头部占 (1-tail_ratio)、尾部占 tail_ratio，中间省略段标注字符数。

    命令输出的报错与结论几乎恒在末尾，纯头部截断把最有信息量的部分丢掉，
    模型只剩盲猜或全量重读两条路；尾部固定占比小头防头重脚轻。"""
    if cap <= 0 or not text:
        return ""
    tail_ratio = min(max(float(tail_ratio), 0.1), 0.8)
    try:
        enc = token_mod._encoding_for_model(model)
        if enc is None:
            raise RuntimeError("tiktoken 不可用")
        ids = enc.encode(text, disallowed_special=())
        if len(ids) <= cap:
            return text
        head_cap = max(1, int(cap * (1 - tail_ratio)))
        tail_cap = max(1, cap - head_cap)
        head = enc.decode(ids[:head_cap])
        tail = enc.decode(ids[-tail_cap:])
        omitted_chars = len(text) - len(head) - len(tail)
        return f"{head}\n…[省略中间约{max(0, omitted_chars)}字符]…\n{tail}"
    except Exception:
        keep = cap * 2
        if len(text) <= keep:
            return text
        head_keep = max(1, int(keep * (1 - tail_ratio)))
        tail_keep = max(1, keep - head_keep)
        omitted = len(text) - head_keep - tail_keep
        return f"{text[:head_keep]}\n…[省略中间约{max(0, omitted)}字符]…\n{text[-tail_keep:]}"


_READ_LINE_NO_RE = re.compile(r"^\s*(\d+)\| ?")


def slice_read_head(text: str, cap: int, model: str = "", file_path: str = "") -> str:
    """read 结果的行内切片：只留头部并在行边界截断，末尾给出按原文件行号续读的指令。

    源码的中间段对模型最有价值，头尾双段会把它丢掉；续读提示指向原文件与原行号，
    免去模型换算外置文件行号（外置文件前几行是元数据）的一步。"""
    if cap <= 0 or not text:
        return ""
    head = slice_to_tokens(text, cap, model)
    if len(head) >= len(text):
        return text
    cut = head.rfind("\n")
    if cut > 0:
        head = head[:cut]
    last_no = 0
    for line in reversed(head.splitlines()):
        match = _READ_LINE_NO_RE.match(line)
        if match:
            last_no = int(match.group(1))
            break
    if not last_no:
        return slice_head_tail(text, cap, model)
    target = file_path or "<file_path>"
    return (
        f"{head}\n…[行内仅显示至第{last_no}行（上限{cap} token），其后内容未展示；"
        f"继续读取: read(file_path={json.dumps(target, ensure_ascii=False)}, offset={last_no + 1}, limit=150)]"
    )


def persist(
    config,
    project_id: str,
    session_id: str,
    call_id: str,
    tool_name: str,
    arguments: dict,
    description: str,
    content: str,
) -> Optional[Path]:
    """以 call_id 的稳定哈希原子写入完整输出，兼容安全的旧文件名"""
    if not call_id:
        return None
    directory = store_dir(config, project_id, session_id)
    digest = hashlib.sha256(call_id.encode("utf-8")).hexdigest()
    path = directory / f"call-{digest[:16]}.txt"
    if path.exists():
        if path.is_file() and path.resolve().parent == directory.resolve():
            return path
        return None
    # 兼容旧版 64 位哈希文件名
    legacy_long = directory / f"call-{digest}.txt"
    if legacy_long.is_file() and legacy_long.resolve().parent == directory.resolve():
        return legacy_long
    # 旧记录直接定位，不遍历会话目录
    if re.fullmatch(r'[^\\/:*?"<>|\x00-\x1f]{1,200}', call_id) and call_id not in (".", ".."):
        legacy = directory / f"{call_id}.txt"
        if legacy.is_file() and legacy.resolve().parent == directory.resolve():
            return legacy
    content = content or ""
    header_lines = [
        _HEADER_TITLE,
        f"call_id: {call_id}",
        f"tool: {tool_name or '-'}",
        f"time: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"arguments: {json.dumps(arguments or {}, ensure_ascii=False)}",
        f"description: {description or '-'}",
        f"total_chars: {len(content)}",
        f"total_lines: {len(content.splitlines())}",
        "",
        "--- content ---",
    ]
    tmp = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, prefix=path.name + ".", suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            stream.write("\n".join(header_lines) + "\n" + content)
        os.replace(tmp, path)
    except OSError as e:
        log.error("工具输出外置失败 %s: %s", path, e)
        return None
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    log.debug("工具输出已外置: %s (%d字)", path, len(content))
    return path


def header_line_count() -> int:
    """外置文件元数据头行数，正文自该行+1 起，供指针提示分页起点"""
    return 10


def read_persisted_content(config, project_id: str, session_id: str, path: str) -> str:
    """读取当前会话工具外置记录正文；拒绝越出会话目录的路径。"""
    directory = store_dir(config, project_id, session_id).resolve()
    candidate = Path(path)
    try:
        if candidate.parent.resolve() != directory:
            return ""
        resolved = candidate.resolve(strict=True)
        if resolved.parent != directory or not resolved.is_file():
            return ""
        text = resolved.read_text(encoding="utf-8")
    except (OSError, RuntimeError):
        return ""
    marker = "\n--- content ---\n"
    _, found, content = text.partition(marker)
    return content if found else ""


def pointer_line(path: Optional[Path], total_lines: int) -> str:
    """行内消息中的落盘指针，模型据此用 read offset/limit 分批回读"""
    if path is None:
        return "完整输出外置失败，仅保留行内部分"
    start = header_line_count() + 1
    return (
        f"完整输出共{total_lines}行已保存: {path}"
        f"（文件前{header_line_count()}行为元数据，正文自第{start}行起，"
        f"可用 read 工具传 offset/limit 分批读取）"
    )


def clear_session(config, project_id: str, session_id: str, detailed: bool = False):
    """清理单个会话的全部外置记录，详细模式返回逐项结果。"""
    directory = store_dir(config, project_id, session_id)
    if directory.is_symlink():
        try:
            directory.unlink()
            return {"ok": True, "removed": 0, "errors": []} if detailed else 0
        except OSError as exc:
            result = {"ok": False, "removed": 0, "errors": [str(exc)]}
            return result if detailed else 0
    if not directory.exists():
        return {"ok": True, "removed": 0, "errors": []} if detailed else 0
    removed = 0
    errors = []

    def on_walk_error(exc):
        errors.append(str(exc))

    for root, dirs, files in os.walk(directory, topdown=False, onerror=on_walk_error):
        for name in files:
            path = Path(root) / name
            try:
                path.unlink()
                removed += 1
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
        for name in dirs:
            path = Path(root) / name
            try:
                if path.is_symlink():
                    path.unlink()
                else:
                    path.rmdir()
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
    try:
        directory.rmdir()
    except OSError as exc:
        errors.append(f"目录: {exc}")
    if not errors:
        try:
            directory.parent.rmdir()
        except OSError:
            pass
    if removed:
        log.info("已清理会话外置记录: %s (%d个文件)", directory, removed)
    result = {"ok": not errors, "removed": removed, "errors": errors}
    if errors:
        log.warn("外置记录清理不完整 %s: %s", directory, errors)
    return result if detailed else removed


# ----- 文件状态台账，edit/位置写入门禁 -----
# read/write/edit 成功后登记磁盘基线 md5+mtime+size+行数 与内存快照 LRU 上限；
# edit/位置 write 前校验三态：无记录拒绝要求先 read；新鲜放行，哪怕 read 内容已被剥离
# 或压缩——锚点是台账不是对话历史；内容漂移拒绝并附变更区间行号与窄读建议。
# 台账是会话级 RAM 状态，随会话生命周期在 memory.__init__/switch_to/start_new_session/clear 重置；
# 快照仅存内存，工具函数无 session 上下文，落盘版待台账持久化时一并考虑；
# LRU 淘汰后漂移检测退化为"已变化但无法给出区间"。
import difflib
import hashlib
import re as _re

_LEDGER_MAX_ENTRIES = 32
_LEDGER_SNAPSHOT_MAX_CHARS = 2_000_000
_LEDGER_DIFF_MAX_LINES = 20000
_ledger: dict = {}
_ledger_lock = threading.RLock()


def _ledger_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _file_md5(path: Path) -> str:
    return hashlib.md5(path.read_bytes()).hexdigest()


def ledger_reset() -> None:
    """清空台账，会话初始化/切换/清空时调用，防跨会话串状态"""
    with _ledger_lock:
        _ledger.clear()


def ledger_register(path: Path, text: str = "", source: str = "") -> None:
    """登记/更新文件基线：对磁盘现状取 md5 指纹，保存行数与文本快照供漂移时算 diff"""
    key = _ledger_key(path)
    try:
        st = path.stat()
    except OSError as e:
        log.warn("台账登记失败（文件不可 stat）: %s (%s)", path, e)
        return
    entry = {
        "md5": _file_md5(path),
        "mtime_ns": st.st_mtime_ns,
        "size": st.st_size,
        "total_lines": len((text or "").splitlines()),
        "source": source or "-",
        "snapshot": (text or "")[:_LEDGER_SNAPSHOT_MAX_CHARS] if text else "",
    }
    with _ledger_lock:
        _ledger.pop(key, None)  # 重插维持 LRU 新鲜度
        _ledger[key] = entry
        while len(_ledger) > _LEDGER_MAX_ENTRIES:
            _ledger.pop(next(iter(_ledger)))
    log.debug("台账登记: %s（来源=%s，%d行）", path, source or "-", entry["total_lines"])


def ledger_fresh_hint(path: Path) -> str:
    """剥离 read 记录时的新鲜度提示，仅比 mtime/size，不做全文哈希"""
    with _ledger_lock:
        entry = _ledger.get(_ledger_key(path))
    if entry is None:
        return "文件不在台账中，edit_file 前请先 read"
    try:
        st = path.stat()
    except OSError:
        return "文件已不存在，请先确认路径"
    if st.st_mtime_ns == entry["mtime_ns"] and st.st_size == entry["size"]:
        return "未变·可直接edit"
    return "已改·edit前请read"


def ledger_check(path: Path) -> Optional[str]:
    """edit/位置写入门禁：返回 None=放行，否则为拒绝消息，含原因、变更区间与窄读建议"""
    with _ledger_lock:
        entry = _ledger.get(_ledger_key(path))
    if entry is None:
        # 二进制文件 read 不登记，若照常引导先 read 会让模型在 edit 与 read 间死循环，先做 NUL 探测给终局答复
        try:
            with path.open("rb") as fh:
                if b"\x00" in fh.read(512):
                    return f"编辑被拒绝：{path} 是二进制文件，不支持编辑。"
        except OSError:
            pass
        return (
            f"编辑被拒绝：{path} 本次会话尚未 read 过。"
            "请先用 read 工具读取该文件（可用 offset/limit 分段），再执行编辑。"
        )
    try:
        st = path.stat()
    except OSError as e:
        return f"编辑被拒绝：无法获取文件状态（{e}），请重新 read 确认。"
    if st.st_mtime_ns == entry["mtime_ns"] and st.st_size == entry["size"]:
        return None
    current_md5 = _file_md5(path)
    if current_md5 == entry["md5"]:
        # 触碰未变内容即保存但无改动，刷新缓存口径避免下次重复全文哈希
        entry["mtime_ns"], entry["size"] = st.st_mtime_ns, st.st_size
        return None
    regions, changed = ledger_diff_regions(path)
    if regions:
        first = _re.match(r"L(\d+)", regions[0])
        start_line = int(first.group(1)) if first else 1
        suggest = f"建议 read offset={max(1, start_line - 3)} limit=40 核对后重试"
        return (
            f"编辑被拒绝：文件自上次读取后已变化"
            f"（{'、'.join(regions)}，共变更约{changed}行）。{suggest}"
        )
    return (
        f"编辑被拒绝：文件自上次读取后已变化"
        f"（md5 {entry['md5'][:8]}→{current_md5[:8]}，内容快照不可用，无法给出变更区间）。"
        "请重新 read 后重试。"
    )


def ledger_diff_regions(path: Path, max_regions: int = 5) -> tuple:
    """当前磁盘内容与上次快照的变更区间，新文件行号口径，附变更行数；快照不可用返回空"""
    with _ledger_lock:
        entry = _ledger.get(_ledger_key(path))
    old_text = (entry or {}).get("snapshot") or ""
    if not old_text:
        return [], 0
    try:
        raw = path.read_bytes()
    except OSError:
        return [], 0
    from core.tools import _decode_best_effort  # 惰性导入避免模块循环

    new_text, _enc, _ok = _decode_best_effort(raw)
    old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
    if max(len(old_lines), len(new_lines)) > _LEDGER_DIFF_MAX_LINES:
        return [], 0
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    regions, changed = [], 0
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        changed += max(a2 - a1, b2 - b1)
        if len(regions) < max_regions:
            # 以新文件行号报告，模型重读的是新文件；纯删除区间为空时报告插入位置
            regions.append(f"L{b1 + 1}-L{b2}" if b2 > b1 else f"L{b1 + 1}前")
    return regions, changed
