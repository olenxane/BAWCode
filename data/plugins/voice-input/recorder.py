"""持续监听 + VAD 自动分段的录音器（简化版，无 pre-buffer）。

设计要点：
- 单个 InputStream 持续运行
- 能量阈值 + 持续时长双条件判定静音
- onset 直接触发新段（无前缀缓冲）；段长达上限强制切
- 段产出通过回调抛出 (seq, wav_bytes)，由上层异步识别
"""
from __future__ import annotations

import io
import struct
import threading
import wave
from typing import Callable, List, Optional, Tuple


def pcm16_bytes_to_wav(pcm: bytes, sample_rate: int, channels: int = 1) -> bytes:
    """PCM16 LE 字节 → WAV 文件字节"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def _rms(pcm_bytes: bytes) -> float:
    """计算 PCM16 LE 字节流的 RMS 能量（归一化到 0-1）"""
    n = len(pcm_bytes) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm_bytes[: n * 2])
    total = 0
    for s in samples:
        total += s * s
    mean = total / n
    return (mean ** 0.5) / 32768.0


class StreamingVADRecorder:
    """持续录音 + VAD 自动分段产出 WAV 字节。

    用法：
        rec = StreamingVADRecorder(...)
        rec.on_segment = lambda seq, wav: print(seq, len(wav))
        rec.start()
        ...
        rec.stop()  # 返回最后未完成段（若有）；之后不再产生新段
    """

    def __init__(
        self,
        sample_rate: int = 16000,
        energy_threshold: float = 0.02,
        silence_ms: int = 600,
        max_segment_sec: int = 30,
        frame_ms: int = 30,
    ):
        self.sample_rate = int(sample_rate)
        self.energy_threshold = float(energy_threshold)
        self.silence_ms = int(silence_ms)
        self.max_segment_sec = int(max_segment_sec)
        self.frame_ms = int(frame_ms)
        self.frame_bytes = int(self.sample_rate * self.frame_ms / 1000) * 2
        self.silence_frames_needed = max(1, int(self.silence_ms / self.frame_ms))
        self.max_segment_frames = int(self.max_segment_sec * 1000 / self.frame_ms)

        self.on_segment: Optional[Callable[[int, bytes], None]] = None
        self.on_state: Optional[Callable[[str], None]] = None

        self._stream = None
        self._lock = threading.Lock()
        self._running = False
        self._seq = 0
        self._segment_frames: List[bytes] = []
        self._silence_run = 0
        self._segment_voiced = False

    def start(self) -> Tuple[bool, str]:
        if self._running:
            return False, "已在录音"
        try:
            import sounddevice as sd
        except Exception:
            return False, "sounddevice 未安装"
        try:
            self._stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=int(self.sample_rate * self.frame_ms / 1000),
                callback=self._callback,
            )
            self._stream.start()
        except Exception as e:
            self._stream = None
            return False, f"{type(e).__name__}: {e}"
        self._running = True
        return True, ""

    def stop(self) -> Optional[bytes]:
        """停止录音；返回未完成的最后一段 WAV 字节，无则 None"""
        with self._lock:
            self._running = False
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        with self._lock:
            if self._segment_frames and self._segment_voiced:
                pcm = b"".join(self._segment_frames)
                self._segment_frames = []
                self._segment_voiced = False
                self._silence_run = 0
                return pcm16_bytes_to_wav(pcm, self.sample_rate)
            self._segment_frames = []
            self._segment_voiced = False
            self._silence_run = 0
        return None

    def _callback(self, indata, frames, time_info, status):
        try:
            data = bytes(indata) if isinstance(indata, (bytes, bytearray, memoryview)) else indata.tobytes()
        except Exception:
            return
        if not self._running:
            return
        self._process_frame(data)

    def _process_frame(self, data: bytes):
        energy = _rms(data)
        is_speech = energy >= self.energy_threshold

        with self._lock:
            in_segment = bool(self._segment_frames) or self._segment_voiced

            if not in_segment:
                if is_speech:
                    self._segment_frames = [data]
                    self._segment_voiced = True
                    self._silence_run = 0
                    if self.on_state:
                        try:
                            self.on_state("speech")
                        except Exception:
                            pass
                return

            self._segment_frames.append(data)
            if is_speech:
                self._silence_run = 0
                self._segment_voiced = True
            else:
                self._silence_run += 1
                if self._silence_run == self.silence_frames_needed and self.on_state:
                    try:
                        self.on_state("silence")
                    except Exception:
                        pass

            seg_len_frames = len(self._segment_frames)
            should_cut = False
            if self._silence_run >= self.silence_frames_needed and self._segment_voiced:
                should_cut = True
            elif seg_len_frames >= self.max_segment_frames:
                should_cut = True

            if should_cut:
                trim = min(self._silence_run, len(self._segment_frames))
                body = self._segment_frames[: len(self._segment_frames) - trim] if trim else self._segment_frames
                pcm = b"".join(body)
                wav = pcm16_bytes_to_wav(pcm, self.sample_rate)
                seq = self._seq
                self._seq += 1
                self._segment_frames = []
                self._segment_voiced = False
                self._silence_run = 0
                cb = self.on_segment
                if cb:
                    # 只入队，识别由流水线异步执行；stop 返回前必须完成交接。
                    cb(seq, wav)
