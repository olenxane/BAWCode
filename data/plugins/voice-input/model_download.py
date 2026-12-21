"""本地模型下载：从 huggingface（或镜像）拉取 sherpa-onnx 模型文件。

下载目标：model_dir / {model.onnx, tokens.txt}
源：https://huggingface.co/csukuangfj/{model_name}/resolve/main/{file}
镜像：https://hf-mirror.com/csukuangfj/{model_name}/resolve/main/{file}
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Optional

# 下载地址列表：第一个能用就用；失败回退下一个
SOURCES = [
    "https://hf-mirror.com/csukuangfj/{model}/resolve/main/{file}",
    "https://huggingface.co/csukuangfj/{model}/resolve/main/{file}",
]

# 文件名映射：本地名 → 远端仓库里的实际文件名
# int8 版仓库内的量化模型叫 model.int8.onnx，落地统一改回 model.onnx 简化识别路径
REMOTE_NAME_MAP = {
    "model.onnx": "model.int8.onnx",
    "tokens.txt": "tokens.txt",
}

NEEDED_FILES = list(REMOTE_NAME_MAP.keys())


def is_model_ready(model_dir: Path) -> bool:
    """模型文件是否齐全"""
    return all((model_dir / f).exists() for f in NEEDED_FILES)


def download_model(model_name: str, model_dir: Path,
                   progress_cb: Optional[Callable[[str], None]] = None,
                   cancel_event: Optional[threading.Event] = None,
                   timeout_per_file: int = 600) -> tuple[bool, str]:
    """下载模型全部所需文件。

    progress_cb(msg)：进度回调（每个文件完成/失败时调用）
    cancel_event：取消信号；命中即中断
    返回 (ok, message)"""
    try:
        import requests
    except ImportError:
        return False, "requests 未安装"

    model_dir.mkdir(parents=True, exist_ok=True)

    def log(msg: str):
        if progress_cb:
            try:
                progress_cb(msg)
            except Exception:
                pass

    for fname in NEEDED_FILES:
        remote_fname = REMOTE_NAME_MAP.get(fname, fname)
        target = model_dir / fname
        if target.exists() and target.stat().st_size > 1000:
            log(f"已存在跳过：{fname}")
            continue

        # 选择可用源：先镜像后官方
        downloaded = False
        last_err = ""
        for url_tpl in SOURCES:
            if cancel_event is not None and cancel_event.is_set():
                return False, "已取消"
            url = url_tpl.format(model=model_name, file=remote_fname)
            tmp = target.with_suffix(target.suffix + ".part")
            try:
                log(f"下载 {fname} ← {url.split('/')[2]}…")
                with requests.get(url, stream=True, timeout=(10, timeout_per_file)) as r:
                    if r.status_code != 200:
                        last_err = f"HTTP {r.status_code}"
                        continue
                    total = int(r.headers.get("content-length") or 0)
                    received = 0
                    last_pct = -1
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1 << 18):
                            if cancel_event is not None and cancel_event.is_set():
                                break
                            if not chunk:
                                continue
                            f.write(chunk)
                            received += len(chunk)
                            if total:
                                pct = int(received * 100 / total)
                                # 每跨过一个 25% 刻度打一次，避免高频日志刷屏
                                if pct // 25 > last_pct // 25:
                                    log(f"  {fname} {pct}% ({received >> 20}/{total >> 20} MB)")
                                    last_pct = pct
                if cancel_event is not None and cancel_event.is_set():
                    tmp.unlink(missing_ok=True)
                    return False, "已取消"
                # 完整性粗检
                if not received or (total and received < total):
                    last_err = f"内容截断 {received}/{total}"
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
                    continue
                tmp.replace(target)
                log(f"✓ {fname} 完成（{target.stat().st_size >> 20} MB）")
                downloaded = True
                break
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
                continue

        if not downloaded:
            return False, f"下载 {fname} 失败：{last_err}"

    if not is_model_ready(model_dir):
        return False, "下载完成但模型文件不齐"
    return True, f"模型就绪：{model_dir}"
