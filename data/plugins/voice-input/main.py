"""voice-input 插件：伪流式语音输入。

Ctrl+R 或 /say 进入/退出监听会话；VAD 自动切段并发识别；
按段序 append 到输入框末尾；云端 DeepSeek ASR 优先，失败回退本地 sherpa-onnx。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from bawcode_sdk import PluginContext
from bawcode_sdk.events import UI_HOTKEY

from .asr import transcribe
from .model_download import download_model, is_model_ready
from .recorder import StreamingVADRecorder

_HELP = (
    "语音输入指令：\n"
    "  /say          · 进入/退出监听会话（同 Ctrl+R）\n"
    "  /say status   · 查看状态\n"
    "  /say cancel   · 立即停止并丢弃未完成识别\n"
    "  /say download · 下载/校验本地识别模型"
)


class SegmentPipeline:
    """段识别并发与重排。

    段从 VAD 到达 → 入队 → 并发 worker 识别（上限 N）→ 结果按 seq 写入 reorder buffer
    → 主循环（drain 线程）按 next_expected_seq 顺序取出 append 到输入框。
    """

    def __init__(self, ctx: PluginContext, cfg: dict, on_insert, on_notify, on_state_change):
        self.ctx = ctx
        self.cfg = cfg
        self.on_insert = on_insert
        self.on_notify = on_notify
        self.on_state_change = on_state_change

        self._lock = threading.Lock()
        self._pending: dict[int, bytes] = {}
        self._inflight: set[int] = set()
        self._results: dict[int, dict] = {}
        self._next_seq = 0
        self._closed = False
        self._cancelled = False
        self._cv = threading.Condition(self._lock)
        self._max_concurrency = max(1, int(cfg.get("cloud_concurrency") or 3))

        self._drain_thread = threading.Thread(target=self._drain_loop, daemon=True, name="voice-drain")
        self._drain_thread.start()

    def submit(self, seq: int, wav: bytes):
        with self._cv:
            if self._cancelled or self._closed:
                return
            self._pending[seq] = wav
            self._cv.notify_all()
            self._pump_locked()

    def close(self):
        """关闭提交入口；等待已提交段识别完毕后自然终止"""
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def cancel(self):
        """立即丢弃所有未完成识别"""
        with self._cv:
            self._cancelled = True
            self._pending.clear()
            self._results.clear()
            self._cv.notify_all()

    def is_done(self) -> bool:
        with self._lock:
            return (
                self._closed
                and not self._pending
                and not self._inflight
                and not self._results
            )

    def _pump_locked(self):
        while (
            not self._cancelled
            and len(self._inflight) < self._max_concurrency
            and self._pending
        ):
            seq = min(self._pending.keys())
            wav = self._pending.pop(seq)
            self._inflight.add(seq)
            threading.Thread(
                target=self._recognize_one,
                args=(seq, wav),
                daemon=True,
                name=f"voice-asr-{seq}",
            ).start()

    def _recognize_one(self, seq: int, wav: bytes):
        try:
            result = transcribe(wav, self.cfg)
        except Exception as e:
            result = {"text": "", "engine": "error", "error": f"{type(e).__name__}: {e}"}
        with self._cv:
            self._inflight.discard(seq)
            if not self._cancelled:
                self._results[seq] = result
            self._cv.notify_all()
            self._pump_locked()

    def _drain_loop(self):
        while True:
            with self._cv:
                while (
                    not self._cancelled
                    and self._next_seq not in self._results
                    and not (self._closed and not self._inflight and not self._pending)
                ):
                    self._cv.wait(timeout=0.5)
                if self._cancelled:
                    return
                if self._closed and not self._inflight and not self._pending and self._next_seq not in self._results:
                    break
                result = self._results.pop(self._next_seq, None)
                if result is None:
                    continue
                seq = self._next_seq
                self._next_seq += 1
            self._emit(seq, result)
        self.on_state_change("drained")

    def _emit(self, seq: int, result: dict):
        text = str(result.get("text") or "").strip()
        if text:
            ok = self.on_insert(text + " ")
            if not ok:
                self.on_notify(f"[voice] 段{seq} 输入框不可用，文本已丢弃")
            if result.get("engine") == "local" and self.cfg.get("fallback_notify"):
                ce = result.get("cloud_error") or "云端失败"
                self.on_notify(f"[voice] 段{seq} 云端不可用（{ce}），已使用本地识别")
        else:
            err = result.get("error") or ""
            if self.cfg.get("insert_fail_marker"):
                self.on_insert("[识别失败] ")
            self.on_notify(f"[voice] 段{seq} 识别失败：{err}")


class VoiceController:
    def __init__(self, ctx: PluginContext):
        self.ctx = ctx
        self.log = ctx.log
        self.data_dir = Path(ctx.storage_dir())
        self.global_dir = Path(ctx.storage_dir("global"))
        self._lock = threading.RLock()
        self.state = "idle"  # idle / listening / draining
        self._session_start = 0.0
        self._recorder: StreamingVADRecorder = None
        self._pipeline: SegmentPipeline = None
        self._total_segments = 0

    def _cfg(self) -> dict:
        s = self.ctx.settings
        return {
            "api_key": str(s.get("deepseek_api_key") or "").strip(),
            "base_url": str(s.get("deepseek_base_url") or "https://api.deepseek.com/v1").strip(),
            "cloud_timeout_sec": float(s.get("cloud_timeout_sec") or 8),
            "local_enabled": bool(s.get("local_enabled", True)),
            "local_model_dir": self.global_dir / "models" / str(s.get("local_model") or "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"),
            "fallback_notify": bool(s.get("fallback_notify", True)),
            "cloud_concurrency": int(s.get("cloud_concurrency") or 3),
            "insert_fail_marker": bool(s.get("insert_fail_marker", False)),
        }

    def _recorder_cfg(self) -> dict:
        s = self.ctx.settings
        return {
            "sample_rate": int(s.get("sample_rate") or 16000),
            "energy_threshold": float(s.get("vad_energy_threshold") or 0.02),
            "silence_ms": int(s.get("vad_silence_ms") or 600),
            "max_segment_sec": int(s.get("vad_max_segment_sec") or 30),
        }

    def status_text(self) -> str:
        with self._lock:
            if self.state == "listening":
                sec = max(0, int(time.monotonic() - self._session_start))
                return f"● 语音监听 {sec // 60:02d}:{sec % 60:02d} · 已切 {self._total_segments} 段"
            if self.state == "draining":
                return "… 等待识别完成"
            return ""

    def toggle(self) -> str:
        with self._lock:
            if self.state == "idle":
                return self._start_session()
            if self.state == "listening":
                return self._stop_session()
            if self.state == "draining":
                return "识别收尾中，/say cancel 立即放弃"
            return f"未知状态：{self.state}"

    def cancel(self) -> str:
        with self._lock:
            if self.state == "idle":
                return "当前空闲"
            if self._recorder is not None:
                try:
                    self._recorder.stop()
                except Exception:
                    pass
                self._recorder = None
            if self._pipeline is not None:
                self._pipeline.cancel()
                self._pipeline = None
            self.state = "idle"
            self._total_segments = 0
            return "已取消"

    def download_model_cmd(self) -> str:
        model_name = str(self.ctx.get_setting("local_model") or
                         "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17")
        model_dir = self.global_dir / "models" / model_name
        if is_model_ready(model_dir):
            return f"模型已就绪：{model_dir}"
        def work():
            def progress(msg):
                try:
                    self.ctx.notify(f"[voice·下载] {msg}")
                except Exception:
                    pass
            ok, msg = download_model(model_name, model_dir, progress_cb=progress)
            try:
                tag = "✓" if ok else "✗"
                self.ctx.notify(f"[voice·下载] {tag} {msg}")
            except Exception:
                pass
        self.ctx.spawn_worker(work, name="voice-model-download")
        return f"开始后台下载模型 {model_name}（约 230MB，进度见会话通知）"

    # ---------------- 会话控制 ----------------
    def _start_session(self) -> str:
        rc = self._recorder_cfg()
        rec = StreamingVADRecorder(**rc)
        cfg = self._cfg()

        def on_insert(text):
            return self.ctx.insert_to_input(text)

        def on_notify(msg):
            try:
                self.ctx.notify(msg)
            except Exception:
                pass

        def on_state_change(evt):
            if evt == "drained":
                with self._lock:
                    if self._pipeline is pipeline and self.state == "draining":
                        self.state = "idle"
                        self._total_segments = 0
                        try:
                            self.ctx.notify("[voice] 所有段识别完成，会话结束")
                        except Exception:
                            pass

        pipeline = SegmentPipeline(
            self.ctx, cfg,
            on_insert=on_insert,
            on_notify=on_notify,
            on_state_change=on_state_change,
        )

        def on_segment(seq, wav):
            # 录音器串行回调；不获取控制器锁，避免与 stop 互等。
            self._total_segments = seq + 1
            pipeline.submit(seq, wav)

        self._total_segments = 0
        rec.on_segment = on_segment
        ok, err = rec.start()
        if not ok:
            pipeline.cancel()
            return f"✗ 录音启动失败：{err}"
        self._recorder = rec
        self._pipeline = pipeline
        self.state = "listening"
        self._session_start = time.monotonic()
        return "● 语音监听开始（再按 Ctrl+R 结束会话）"

    def _stop_session(self) -> str:
        rec = self._recorder
        if rec is None:
            self.state = "idle"
            return "录音器未初始化"
        final_wav = rec.stop()
        self._recorder = None
        if final_wav and self._pipeline is not None:
            seq_final = self._total_segments
            self._total_segments += 1
            self._pipeline.submit(seq_final, final_wav)
        if self._pipeline is not None:
            self._pipeline.close()
        self.state = "draining"
        return "… 等待识别完成"


_controller: VoiceController = None


def setup(ctx: PluginContext):
    global _controller
    ctl = VoiceController(ctx)
    _controller = ctl

    def cmd_say(c, args: str) -> str:
        parts = (args or "").strip().split()
        sub = parts[0].lower() if parts else ""
        if not sub:
            return ctl.toggle()
        if sub in ("help", "?", "-h"):
            return _HELP
        if sub == "status":
            s = ctl.status_text()
            return s if s else "○ 空闲"
        if sub == "cancel":
            return ctl.cancel()
        if sub == "download":
            return ctl.download_model_cmd()
        return f"未知子命令：{sub}\n{_HELP}"

    ctx.register_command(
        "say",
        hint="伪流式语音输入：Ctrl+R 启停会话，识别文本实时插入输入框",
        usage="/say [status|download|cancel|help]",
        aliases=["s"],
        handler=cmd_say,
    )

    def on_hotkey(payload: dict):
        if not isinstance(payload, dict):
            return None
        hotkey_cfg = str(ctx.get_setting("hotkey") or "ctrl+r").strip().lower()
        if not hotkey_cfg:
            return None
        if str(payload.get("key") or "").lower() != hotkey_cfg:
            return None

        def run():
            msg = ctl.toggle()
            if msg:
                ctx.notify(f"[voice] {msg}")
        threading.Thread(target=run, daemon=True, name="voice-input-hotkey").start()
        return True

    ctx.register_hook(UI_HOTKEY, on_hotkey, name="voice-hotkey")

    def bottom_rows(payload):
        text = ctl.status_text()
        if not text:
            return None
        return f"  {text}"

    ctx.register_ui_bottom(bottom_rows)

    ctx.log.info("voice-input 就绪")


def teardown():
    global _controller
    if _controller is not None:
        try:
            _controller.cancel()
        except Exception:
            pass
        _controller = None
