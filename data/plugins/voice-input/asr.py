"""ASR 引擎：云端 DeepSeek 优先，本地 sherpa-onnx + SenseVoice 兜底。

公开接口：
  transcribe(wav_bytes, cfg) -> dict
    cfg: {"api_key","base_url","cloud_timeout_sec","local_enabled","local_model_dir"}
    返回 {"text","engine","duration_ms","error"}
"""

from __future__ import annotations

from pathlib import Path


# ---------------- 云端 DeepSeek ASR ----------------

def transcribe_cloud(wav_bytes: bytes, api_key: str, base_url: str,
                     timeout_sec: float = 8.0) -> dict:
    """DeepSeek /v1/tools/asr multipart 上传。

    返回 {"text","duration_ms"}；失败抛异常由上层归类。"""
    try:
        import requests
    except ImportError as e:
        raise RuntimeError(f"requests 未安装：{e}")

    if not api_key:
        raise RuntimeError("DeepSeek api_key 未配置")
    if not base_url:
        base_url = "https://api.deepseek.com/v1"
    url = base_url.rstrip("/") + "/tools/asr"

    files = {"file": ("speech.wav", wav_bytes, "audio/wav")}
    headers = {"Authorization": f"Bearer {api_key}"}
    resp = requests.post(url, files=files, headers=headers, timeout=timeout_sec)
    if resp.status_code != 200:
        # 400 格式错 / 413 超限 / 408 上传超时 / 429 并发超限 / 503 服务忙 / 504 识别超时
        try:
            err = resp.json()
            msg = err.get("error", {}).get("message") if isinstance(err, dict) else None
        except Exception:
            msg = None
        raise RuntimeError(f"HTTP {resp.status_code}: {msg or resp.text[:200]}")

    data = resp.json()
    text = str(data.get("text") or "").strip()
    if not text:
        raise RuntimeError("云端返回空文本")
    return {
        "text": text,
        "duration_ms": int(data.get("duration_ms") or 0),
    }


# ---------------- 本地 sherpa-onnx + SenseVoice ----------------

_local_recognizer_cache = {}


def _load_local_recognizer(model_dir: Path):
    """懒加载 sherpa-onnx SenseVoice 识别器；缓存复用"""
    key = str(model_dir)
    if key in _local_recognizer_cache:
        return _local_recognizer_cache[key]
    try:
        import sherpa_onnx
    except ImportError as e:
        raise RuntimeError(f"sherpa-onnx 未安装：pip install sherpa-onnx；{e}")

    model = model_dir / "model.onnx"
    tokens = model_dir / "tokens.txt"
    if not model.exists() or not tokens.exists():
        raise RuntimeError(
            f"本地模型未就绪：{model_dir} 缺 model.onnx 或 tokens.txt，"
            "请先 /say download 下载"
        )

    recog = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model),
        tokens=str(tokens),
        use_itn=True,
        num_threads=2,
    )
    _local_recognizer_cache[key] = recog
    return recog


def transcribe_local(wav_bytes: bytes, model_dir: Path) -> dict:
    """sherpa-onnx SenseVoice 本地识别；失败抛异常"""
    import io
    import wave

    recog = _load_local_recognizer(model_dir)

    # sherpa-onnx 需要 float32 数组，这里手工从 WAV 解出
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        if wf.getnchannels() != 1 or wf.getsampwidth() != 2:
            raise RuntimeError(
                f"WAV 格式不符（需单声道 PCM16）：ch={wf.getnchannels()} width={wf.getsampwidth()}"
            )
        sr = wf.getframerate()
        pcm = wf.readframes(wf.getnframes())

    # int16 LE → float32 [-1,1]，纯 Python 转换避免 numpy 依赖
    import array
    arr = array.array("h")
    arr.frombytes(pcm)
    if arr.itemsize != 2:
        # 兼容大小端异常平台（Windows x86/x64 都是 little-endian）
        arr.byteswap()
    samples = [s / 32768.0 for s in arr]

    stream = recog.create_stream()
    stream.accept_waveform(sr, samples)
    recog.decode_stream(stream)
    result = stream.result
    if callable(result):
        result = result()
    text = str(getattr(result, "text", "") or (result if isinstance(result, str) else "")).strip()
    if not text:
        raise RuntimeError("本地识别返回空文本")
    return {"text": text, "duration_ms": int(len(samples) / sr * 1000)}


# ---------------- 统一入口 ----------------

def transcribe(wav_bytes: bytes, cfg: dict) -> dict:
    """云端优先，失败回退本地；返回 {"text","engine","duration_ms","error"}

    error 字段在两路都失败时非空；engine ∈ {"cloud","local"}"""
    api_key = str(cfg.get("api_key") or "").strip()
    base_url = str(cfg.get("base_url") or "").strip()
    cloud_timeout = float(cfg.get("cloud_timeout_sec") or 8.0)
    local_enabled = bool(cfg.get("local_enabled", True))
    local_model_dir = cfg.get("local_model_dir")

    cloud_err = None
    if api_key:
        try:
            r = transcribe_cloud(wav_bytes, api_key, base_url, timeout_sec=cloud_timeout)
            return {"text": r["text"], "engine": "cloud",
                    "duration_ms": r["duration_ms"], "error": ""}
        except Exception as e:
            cloud_err = f"{type(e).__name__}: {e}"
    else:
        cloud_err = "DeepSeek api_key 未配置"

    if not local_enabled:
        return {"text": "", "engine": "", "duration_ms": 0,
                "error": f"云端识别失败（未启用本地兜底）：{cloud_err}"}

    if local_model_dir is None:
        return {"text": "", "engine": "", "duration_ms": 0,
                "error": f"云端失败 + 本地模型目录未配置：{cloud_err}"}

    try:
        r = transcribe_local(wav_bytes, Path(local_model_dir))
        return {"text": r["text"], "engine": "local",
                "duration_ms": r["duration_ms"], "error": "",
                "cloud_error": cloud_err}
    except Exception as e:
        local_err = f"{type(e).__name__}: {e}"
        return {"text": "", "engine": "", "duration_ms": 0,
                "error": f"云端失败：{cloud_err}\n本地失败：{local_err}"}
