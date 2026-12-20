# -*- coding: utf-8 -*-
"""Live subtitle pipeline coordinator: WASAPI -> VAD -> ASR stage -> bounded translate queue -> GPU Translator -> WS broadcast."""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from core import save_config
from core.asr import ASREngine
from core.audio import LoopbackCapture
from core.translator import Translator, TranslatorBusyError
from core.vad import AudioSegment, BoundedSegmentQueue, SileroVAD

logger = logging.getLogger(__name__)

VALID_LIVE_ASR_ENGINES = frozenset({"sensevoice", "nemotron"})


def _pct(values: deque[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 1)


def _nemotron_files_present(model_dir: str | Path | None) -> bool:
    if not model_dir:
        return False
    p = Path(model_dir)
    if not p.is_dir():
        return False
    has_tokens = (p / "tokens.txt").is_file()
    has_enc = any(p.glob("encoder*.onnx"))
    has_dec = any(p.glob("decoder*.onnx"))
    has_join = any(p.glob("joiner*.onnx"))
    return has_tokens and has_enc and has_dec and has_join


class _SubscriberQueue:
    """Bounded async broadcast queue that coalesces draft/streaming updates and protects final captions."""

    def __init__(self, maxsize: int = 32) -> None:
        self._maxsize = max(4, int(maxsize))
        self._items: deque[dict] = deque()
        self._event = asyncio.Event()

    def put_nowait(self, message: dict) -> None:
        state = message.get("state")
        sess = message.get("session_id")
        cid = message.get("id")

        if state in ("draft", "streaming"):
            for idx in range(len(self._items) - 1, -1, -1):
                existing = self._items[idx]
                if (
                    existing.get("state") in ("draft", "streaming")
                    and existing.get("session_id") == sess
                    and existing.get("id") == cid
                ):
                    self._items[idx] = message
                    self._event.set()
                    return

        if len(self._items) >= self._maxsize:
            dropped = False
            for idx, existing in enumerate(self._items):
                if existing.get("state") != "final":
                    del self._items[idx]
                    dropped = True
                    break
            if not dropped and self._items:
                self._items.popleft()

        self._items.append(message)
        self._event.set()

    async def get(self) -> dict:
        while not self._items:
            self._event.clear()
            if self._items:
                break
            await self._event.wait()
        return self._items.popleft()


@dataclass(slots=True)
class _PendingTranslation:
    caption_id: int
    session_id: int
    start_ms: int
    end_ms: int
    ja: str
    last_speech_wall_ts: float
    revision: int = 1


class LivePipeline:
    """Single global live capture & 3-state subtitle broadcast session."""

    def __init__(self, cfg: dict, asr: ASREngine, translator: Translator) -> None:
        self.cfg = cfg
        self.asr = asr
        self.translator = translator

        vad_cfg = cfg.get("vad_live") or cfg["vad"]
        self._vad = SileroVAD(
            model_path=vad_cfg["model_path"],
            threshold=float(vad_cfg.get("threshold", 0.30)),
            end_threshold=float(vad_cfg.get("end_threshold", vad_cfg.get("threshold", 0.30))),
            min_silence_ms=int(vad_cfg.get("min_silence_ms", 350)),
            soft_split_ms=int(vad_cfg.get("soft_split_ms", 6000)),
            pre_pad_ms=int(vad_cfg.get("pre_pad_ms", 224)),
            post_pad_ms=int(vad_cfg.get("post_pad_ms", 160)),
            min_speech_ms=int(vad_cfg.get("min_speech_ms", 160)),
            max_segment_ms=int(vad_cfg.get("max_segment_ms", 8000)),
        )
        self._queue = BoundedSegmentQueue(maxsize=int(vad_cfg.get("queue_maxsize", 6)))

        asr_cfg = cfg["asr"]
        self._language = str(asr_cfg.get("language", "ja"))
        self._beam_size_live = int(asr_cfg.get("beam_size_live", 1))
        self._sensevoice_use_itn = bool(asr_cfg.get("sensevoice_use_itn", True))
        self._nemotron_model_dir = str(asr_cfg.get("nemotron_model_dir") or "")
        configured_engine = str(asr_cfg.get("live_asr_engine", "sensevoice")).strip().lower()
        if configured_engine == "nemotron" and not _nemotron_files_present(self._nemotron_model_dir):
            configured_engine = "sensevoice"
        if configured_engine not in VALID_LIVE_ASR_ENGINES:
            configured_engine = "sensevoice"
        self._live_asr_engine = configured_engine
        self._streaming_asr = None

        # Incremental Nemotron streaming state (160ms = 5 frames of 512 samples)
        self._stream_ops_lock = threading.Lock()
        self._stream_ops: deque[tuple[str, object]] = deque()
        self._stream_ops_max = 48
        self._nem_pre_roll: deque[np.ndarray] = deque(maxlen=max(1, int(vad_cfg.get("pre_pad_ms", 224)) // 32))
        self._nem_chunk_buf: list[np.ndarray] = []
        self._nem_has_streamed = False
        self._nem_dirty = False

        tr_cfg = cfg["translator"]
        self._history: deque[tuple[str, str]] = deque(
            maxlen=max(0, int(tr_cfg.get("live_history_turns", 2)))
        )

        self._control_lock = asyncio.Lock()
        self._asr_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self._audio_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wasapi-ctl")

        self._loop: asyncio.AbstractEventLoop | None = None
        self._seg_event: asyncio.Event | None = None
        self._translate_event: asyncio.Event | None = None
        self._translate_queue: deque[_PendingTranslation] = deque()
        self._translate_queue_maxsize = 4

        self._capture: LoopbackCapture | None = None
        self._stale_capture: LoopbackCapture | None = None
        self._asr_task: asyncio.Task | None = None
        self._translate_task: asyncio.Task | None = None
        self._subscribers: set[_SubscriberQueue] = set()

        self._run_id = 0
        self._stop_gen = 0
        self._session_token: str | None = None
        self._running = False
        self._starting = False
        self._device_name = ""
        self._caption_id = 0
        self._last_asr_ms = 0.0
        self._last_translate_ms = 0.0
        self._last_translate_fallback = False
        self._error: str | None = None

        # 7-point rolling telemetry
        self._vad_wait_samples: deque[float] = deque(maxlen=60)
        self._asr_samples: deque[float] = deque(maxlen=60)
        self._ttft_samples: deque[float] = deque(maxlen=60)
        self._total_samples: deque[float] = deque(maxlen=60)
        self._forced_split_count = 0
        self._translate_dropped = 0

    def _reset_telemetry(self) -> None:
        self._vad_wait_samples.clear()
        self._asr_samples.clear()
        self._ttft_samples.clear()
        self._total_samples.clear()
        self._forced_split_count = 0
        self._translate_dropped = 0

    def nemotron_available(self) -> bool:
        return _nemotron_files_present(self._nemotron_model_dir)

    async def set_asr_engine(self, engine: str) -> dict:
        target = (engine or "").strip().lower()
        if target not in VALID_LIVE_ASR_ENGINES:
            raise ValueError(f"不支援的即時辨識引擎：{engine}（僅支援 sensevoice 或 nemotron）")
        if target == "nemotron" and not self.nemotron_available():
            raise ValueError("尚未安裝 Nemotron 3.5 串流模型檔案")
        async with self._control_lock:
            if self._running or self._starting or self.translator.busy_mode is not None:
                raise TranslatorBusyError("請先停止即時字幕與其他翻譯任務後再切換辨識引擎")
            self._live_asr_engine = target
            self.cfg.setdefault("asr", {})["live_asr_engine"] = target
            self._streaming_asr = None
            try:
                save_config(self.cfg)
            except Exception as exc:
                logger.warning("Failed to persist live_asr_engine: %r", exc)
            return self.get_status()

    def _ensure_streaming_asr(self):
        if self._live_asr_engine != "nemotron":
            return None
        if self._streaming_asr is not None:
            return self._streaming_asr
        from core.streaming_asr import DEFAULT_NEMOTRON_THREADS, NemotronStreamingASR

        cpu_threads = min(DEFAULT_NEMOTRON_THREADS, int(self.cfg.get("asr", {}).get("cpu_threads", DEFAULT_NEMOTRON_THREADS)))
        self._streaming_asr = NemotronStreamingASR(
            model_dir=self._nemotron_model_dir,
            language=self._language,
            num_threads=cpu_threads,
        )
        return self._streaming_asr

    def _reset_nemotron_stream_state(self) -> None:
        with self._stream_ops_lock:
            self._stream_ops.clear()
        self._nem_pre_roll.clear()
        self._nem_chunk_buf.clear()
        self._nem_has_streamed = False
        self._nem_dirty = False

    def _push_nemotron_chunk(self, chunk: np.ndarray) -> None:
        with self._stream_ops_lock:
            if len(self._stream_ops) >= self._stream_ops_max:
                self._nem_dirty = True
                return
            self._stream_ops.append(("chunk", chunk))
        self._wake_asr_worker()

    def _flush_nemotron_chunk_buf(self) -> None:
        if not self._nem_chunk_buf:
            return
        if self._nem_dirty:
            self._nem_chunk_buf.clear()
            return
        pcm = np.concatenate(self._nem_chunk_buf) if len(self._nem_chunk_buf) > 1 else self._nem_chunk_buf[0]
        self._nem_chunk_buf.clear()
        self._nem_has_streamed = True
        self._push_nemotron_chunk(np.ascontiguousarray(pcm, dtype=np.float32))

    def _pop_stream_op(self) -> tuple[str, object] | None:
        with self._stream_ops_lock:
            if not self._stream_ops:
                return None
            return self._stream_ops.popleft()

    def _warmup_live_asr(self) -> None:
        if self._live_asr_engine == "nemotron":
            engine = self._ensure_streaming_asr()
            assert engine is not None
            engine.warmup()
            engine.reset(self._language)
        else:
            self.asr._ensure_sensevoice(self._language, use_itn=self._sensevoice_use_itn)
            self.asr.warmup()

    def _transcribe_live_segment(self, seg: AudioSegment, use_streaming_finalize: bool = False) -> str:
        if self._live_asr_engine == "nemotron":
            engine = self._ensure_streaming_asr()
            if engine is not None:
                if use_streaming_finalize:
                    rms = float(np.sqrt(np.mean(seg.pcm_16k * seg.pcm_16k))) if seg.pcm_16k.size > 0 else 0.0
                    res = engine.finalize(rms=rms)
                    return res.text
                res = engine.transcribe_segment(seg.pcm_16k, language=self._language)
                engine.reset(self._language)
                return res.text
        return self.asr.transcribe_pcm(
            seg.pcm_16k,
            language=self._language,
            beam_size=self._beam_size_live,
            use_itn=self._sensevoice_use_itn,
        )

    def subscribe(self) -> _SubscriberQueue:
        q = _SubscriberQueue(maxsize=32)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: _SubscriberQueue) -> None:
        self._subscribers.discard(q)

    def _broadcast(self, message: dict) -> None:
        for q in list(self._subscribers):
            q.put_nowait(message)

    def _wake_asr_worker(self) -> None:
        loop = self._loop
        evt = self._seg_event
        if loop is not None and evt is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass

    def _enqueue_translation(self, item: _PendingTranslation) -> None:
        if len(self._translate_queue) >= self._translate_queue_maxsize:
            self._translate_queue.popleft()
            self._translate_dropped += 1
            logger.warning("Translate queue full; dropped oldest pending draft")
        self._translate_queue.append(item)
        if self._translate_event is not None:
            self._translate_event.set()

    def _make_frame_handler(self, run_id: int):
        def _on_audio_frame(frame_512: np.ndarray, timestamp_ms: int, wall_ts: float) -> None:
            if run_id != self._run_id or not self._running:
                return
            was_in_speech = self._vad.in_speech
            seg = self._vad.process_frame(frame_512, timestamp_ms, wall_ts=wall_ts)

            if self._live_asr_engine == "nemotron":
                frame_copy = frame_512.copy()
                if not was_in_speech and not self._vad.in_speech and seg is None:
                    self._nem_pre_roll.append(frame_copy)
                    return
                if was_in_speech and not self._vad.in_speech and seg is None:
                    # VAD discarded a short (< min_speech_ms) noise burst; reset streaming encoder state cleanly.
                    self._nem_chunk_buf.clear()
                    self._nem_has_streamed = False
                    self._nem_dirty = False
                    with self._stream_ops_lock:
                        if len(self._stream_ops) < self._stream_ops_max + 8:
                            self._stream_ops.append(("reset", None))
                    self._wake_asr_worker()
                    return
                if not was_in_speech and (self._vad.in_speech or seg is not None):
                    self._nem_chunk_buf.clear()
                    self._nem_has_streamed = False
                    self._nem_dirty = False
                    for pre in self._nem_pre_roll:
                        self._nem_chunk_buf.append(pre)
                    self._nem_pre_roll.clear()
                self._nem_chunk_buf.append(frame_copy)
                if seg is None:
                    if len(self._nem_chunk_buf) >= 5:
                        self._flush_nemotron_chunk_buf()
                    return
                # Segment ended: flush remaining tail frames then queue finalize/fallback.
                use_finalize = not self._nem_dirty
                if use_finalize:
                    self._flush_nemotron_chunk_buf()
                    use_finalize = self._nem_has_streamed and not self._nem_dirty
                else:
                    self._nem_chunk_buf.clear()
                self._nem_has_streamed = False
                self._nem_dirty = False
                if seg.forced_split:
                    self._forced_split_count += 1
                with self._stream_ops_lock:
                    if len(self._stream_ops) >= self._stream_ops_max + 8:
                        self._stream_ops.clear()
                        use_finalize = False
                    self._stream_ops.append(("seg", (seg, use_finalize)))
                self._wake_asr_worker()
                return

            if seg is not None:
                if seg.forced_split:
                    self._forced_split_count += 1
                dropped = self._queue.put_drop_oldest(seg)
                if dropped:
                    logger.warning("Live segment queue full; dropped oldest unprocessed segment")
                self._wake_asr_worker()

        return _on_audio_frame

    def _make_error_handler(self, run_id: int):
        def _on_audio_error(msg: str) -> None:
            if run_id == self._run_id:
                self._error = msg

        return _on_audio_error

    async def start(self) -> dict:
        # Capture generation BEFORE waiting on _control_lock so an earlier/concurrent stop cancels cleanly.
        req_gen = self._stop_gen
        async with self._control_lock:
            if self._stop_gen != req_gen:
                return {**self.get_status(), "cancelled": True}
            if self._running:
                return self.get_status()

            if self._stale_capture is not None:
                if self._stale_capture.pump_alive:
                    raise RuntimeError("Previous audio pump thread has not exited yet; please retry stop")
                self._stale_capture = None

            token = self.translator.acquire_session("live")
            self._session_token = token

            loop = asyncio.get_running_loop()
            start_gen = self._stop_gen
            self._starting = True
            self._error = None
            self._last_asr_ms = 0.0
            self._last_translate_ms = 0.0
            self._last_translate_fallback = False
            self._reset_telemetry()
            self._loop = loop
            self._seg_event = asyncio.Event()
            self._translate_event = asyncio.Event()
            self._translate_queue.clear()
            self._run_id += 1
            run_id = self._run_id

            self._vad.reset()
            self._queue.clear(reset_dropped=True)
            self._reset_nemotron_stream_state()
            self._history.clear()

            capture: LoopbackCapture | None = None
            try:
                await loop.run_in_executor(self._asr_executor, self._warmup_live_asr)
                if self._stop_gen != start_gen or run_id != self._run_id:
                    await self.translator.release_live_session(token)
                    self._session_token = None
                    self._starting = False
                    logger.info("Live start canceled cleanly during ASR warmup")
                    return {**self.get_status(), "cancelled": True}

                await self.translator.warmup_live()
                if self._stop_gen != start_gen or run_id != self._run_id:
                    await self.translator.release_live_session(token)
                    self._session_token = None
                    self._starting = False
                    logger.info("Live start canceled cleanly during translator warmup")
                    return {**self.get_status(), "cancelled": True}

                capture = LoopbackCapture(
                    on_frame=self._make_frame_handler(run_id),
                    on_error=self._make_error_handler(run_id),
                )
                dev_info = await loop.run_in_executor(self._audio_executor, capture.start)
                if self._stop_gen != start_gen or run_id != self._run_id:
                    pump_exited = await loop.run_in_executor(self._audio_executor, capture.stop)
                    if not pump_exited:
                        self._stale_capture = capture
                        self._error = "Audio pump thread did not stop cleanly"
                    capture = None
                    await self.translator.release_live_session(token)
                    self._session_token = None
                    self._starting = False
                    logger.info("Live start canceled cleanly after capture open (pump_exited=%s)", pump_exited)
                    return {**self.get_status(), "cancelled": True}

                self._capture = capture
                self._device_name = dev_info.get("name", "")
                self._running = True
                self._asr_task = asyncio.create_task(self._asr_worker(run_id))
                self._translate_task = asyncio.create_task(self._translate_worker(run_id))
                logger.info(
                    "Live pipeline started (run_id=%d, engine=%s, device=%s)",
                    run_id,
                    self._live_asr_engine,
                    self._device_name,
                )
            except BaseException as exc:
                self._running = False
                self._capture = None
                if capture is not None:
                    try:
                        pump_exited = await loop.run_in_executor(self._audio_executor, capture.stop)
                        if not pump_exited:
                            self._stale_capture = capture
                            self._error = "Audio pump thread did not stop cleanly"
                    except Exception as stop_exc:
                        logger.warning("Cleanup after failed start warning: %r", stop_exc)
                await self.translator.release_live_session(token)
                if self._session_token == token:
                    self._session_token = None
                if not isinstance(exc, (asyncio.CancelledError, TranslatorBusyError)):
                    self._error = str(exc)
                    logger.exception("Failed to start live pipeline: %r", exc)
                raise
            finally:
                self._starting = False

            return self.get_status()

    async def stop(self) -> dict:
        self._stop_gen += 1
        async with self._control_lock:
            token = self._session_token
            if (
                not self._running
                and self._capture is None
                and self._asr_task is None
                and self._translate_task is None
            ):
                if token is not None:
                    await self.translator.release_live_session(token)
                    self._session_token = None
                return self.get_status()

            loop = asyncio.get_running_loop()
            self._run_id += 1
            self._running = False

            capture = self._capture
            self._capture = None
            pump_exited = True
            if capture is not None:
                pump_exited = await loop.run_in_executor(self._audio_executor, capture.stop)
                if not pump_exited:
                    self._stale_capture = capture
                    self._error = "Audio pump thread did not stop cleanly"
                elif self._stale_capture is capture:
                    self._stale_capture = None

            tasks = [t for t in (self._asr_task, self._translate_task) if t is not None]
            self._asr_task = None
            self._translate_task = None
            if self._seg_event is not None:
                self._seg_event.set()
            if self._translate_event is not None:
                self._translate_event.set()
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await asyncio.wait_for(task, timeout=5.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
                except Exception as exc:
                    logger.warning("Worker stop warning: %r", exc)

            self._queue.clear()
            self._reset_nemotron_stream_state()
            self._translate_queue.clear()
            if pump_exited:
                self._vad.reset()
            if token is not None:
                await self.translator.release_live_session(token)
                self._session_token = None
            logger.info("Live pipeline stopped (pump_exited=%s)", pump_exited)
            return self.get_status()

    async def shutdown(self) -> None:
        await self.stop()
        self._asr_executor.shutdown(wait=False, cancel_futures=True)
        self._audio_executor.shutdown(wait=False, cancel_futures=True)

    async def _asr_worker(self, run_id: int) -> None:
        loop = asyncio.get_running_loop()
        evt = self._seg_event
        assert evt is not None

        while run_id == self._run_id and self._running:
            seg: AudioSegment | None = None
            use_streaming_finalize = False

            if self._live_asr_engine == "nemotron":
                op = self._pop_stream_op()
                if op is None:
                    evt.clear()
                    op = self._pop_stream_op()
                    if op is None:
                        await evt.wait()
                        continue
                kind, payload = op
                if kind == "reset":
                    try:
                        engine = self._ensure_streaming_asr()
                        if engine is not None:
                            await loop.run_in_executor(self._asr_executor, engine.reset, self._language)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("Nemotron reset error: %r", exc)
                    continue
                if kind == "chunk":
                    chunk_pcm = payload
                    try:
                        engine = self._ensure_streaming_asr()
                        if engine is not None:
                            await loop.run_in_executor(
                                self._asr_executor,
                                engine.accept_pcm,
                                chunk_pcm,
                                self._language,
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._nem_dirty = True
                        logger.warning("Nemotron streaming chunk error: %r", exc)
                    continue
                seg, use_streaming_finalize = payload  # type: ignore[misc]
            else:
                seg = self._queue.get_nowait()
                if seg is None:
                    evt.clear()
                    seg = self._queue.get_nowait()
                    if seg is None:
                        await evt.wait()
                        continue

            assert seg is not None
            if seg.last_speech_wall_ts > 0.0 and seg.vad_emit_wall_ts >= seg.last_speech_wall_ts:
                self._vad_wait_samples.append((seg.vad_emit_wall_ts - seg.last_speech_wall_ts) * 1000.0)

            try:
                t_asr = time.perf_counter()
                ja = await loop.run_in_executor(
                    self._asr_executor,
                    self._transcribe_live_segment,
                    seg,
                    use_streaming_finalize,
                )
                asr_ms = (time.perf_counter() - t_asr) * 1000.0
                self._last_asr_ms = round(asr_ms, 1)
                self._asr_samples.append(asr_ms)
                if self._error and self._error.startswith("ASR error:"):
                    self._error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._error = f"ASR error: {exc}"
                logger.exception("ASR failed on live segment: %r", exc)
                continue

            if run_id != self._run_id or not self._running:
                break

            ja = (ja or "").strip()
            if not ja:
                continue

            self._caption_id += 1
            cid = self._caption_id
            draft_msg = {
                "id": cid,
                "session_id": run_id,
                "revision": 1,
                "state": "draft",
                "start_ms": seg.start_ms,
                "end_ms": seg.end_ms,
                "ja": ja,
                "zh_tw": "",
            }
            self._broadcast(draft_msg)
            self._enqueue_translation(
                _PendingTranslation(
                    caption_id=cid,
                    session_id=run_id,
                    start_ms=seg.start_ms,
                    end_ms=seg.end_ms,
                    ja=ja,
                    last_speech_wall_ts=seg.last_speech_wall_ts,
                    revision=1,
                )
            )

    async def _translate_worker(self, run_id: int) -> None:
        evt = self._translate_event
        assert evt is not None

        while run_id == self._run_id and self._running:
            if not self._translate_queue:
                evt.clear()
                if not self._translate_queue:
                    await evt.wait()
                    continue
            item = self._translate_queue.popleft()
            if run_id != self._run_id or not self._running:
                break

            rev = item.revision
            first_emit_wall: float | None = None

            def _on_partial(partial_zh: str) -> None:
                nonlocal rev, first_emit_wall
                if run_id != self._run_id or not self._running:
                    return
                if not partial_zh:
                    return
                if first_emit_wall is None:
                    first_emit_wall = time.perf_counter()
                rev += 1
                self._broadcast(
                    {
                        "id": item.caption_id,
                        "session_id": item.session_id,
                        "revision": rev,
                        "state": "streaming",
                        "start_ms": item.start_ms,
                        "end_ms": item.end_ms,
                        "ja": item.ja,
                        "zh_tw": partial_zh,
                    }
                )

            res = await self.translator.translate_live(
                item.ja,
                history=list(self._history),
                on_partial=_on_partial,
            )
            final_wall = time.perf_counter()
            self._last_translate_ms = round(res.elapsed_ms, 1)
            self._last_translate_fallback = bool(res.fallback_to_source)

            if run_id != self._run_id or not self._running:
                break

            if item.last_speech_wall_ts > 0.0:
                ttft_anchor = first_emit_wall if first_emit_wall is not None else final_wall
                self._ttft_samples.append(max(0.0, (ttft_anchor - item.last_speech_wall_ts) * 1000.0))
                self._total_samples.append(max(0.0, (final_wall - item.last_speech_wall_ts) * 1000.0))

            if res.ok and res.zh_raw and not res.truncated:
                self._history.append((item.ja, res.zh_raw))
                if self._error and self._error.startswith("翻譯失敗:"):
                    self._error = None
            elif res.fallback_to_source and res.error:
                self._error = f"翻譯失敗: {res.error[:120]}"

            rev += 1
            self._broadcast(
                {
                    "id": item.caption_id,
                    "session_id": item.session_id,
                    "revision": rev,
                    "state": "final",
                    "start_ms": item.start_ms,
                    "end_ms": item.end_ms,
                    "ja": item.ja,
                    "zh_tw": res.zh_tw,
                    "ok": bool(res.ok),
                    "truncated": bool(res.truncated),
                    "error": res.error,
                }
            )

    def get_status(self) -> dict:
        qstats = self._queue.stats()
        level = float(self._capture.level) if self._capture is not None else 0.0
        overflow = int(self._capture.overflow_count) if self._capture is not None else 0
        high_water = qstats["queue_size"] >= max(2, qstats["queue_maxsize"] - 2)
        return {
            "running": self._running,
            "starting": self._starting,
            "asr_engine": self._live_asr_engine,
            "nemotron_available": self.nemotron_available(),
            "device_name": self._device_name,
            "level": round(level, 4),
            "queue_size": qstats["queue_size"],
            "queue_maxsize": qstats["queue_maxsize"],
            "dropped_segments": qstats["dropped_segments"],
            "translate_queue_size": len(self._translate_queue),
            "raw_overflow_count": overflow,
            "backlog_warning": bool(qstats["backlog_warning"] or high_water),
            "degraded_cpu": self.translator.degraded_cpu,
            "degraded_reason": self.translator.degraded_reason,
            "last_asr_ms": self._last_asr_ms,
            "last_translate_ms": self._last_translate_ms,
            "last_translate_fallback": self._last_translate_fallback,
            "captions_count": self._caption_id,
            "error": self._error,
            "telemetry": {
                "vad_wait_ms": {
                    "p50": _pct(self._vad_wait_samples, 50),
                    "p95": _pct(self._vad_wait_samples, 95),
                    "n": len(self._vad_wait_samples),
                },
                "asr_ms": {
                    "p50": _pct(self._asr_samples, 50),
                    "p95": _pct(self._asr_samples, 95),
                    "n": len(self._asr_samples),
                },
                "ttft_ms": {
                    "p50": _pct(self._ttft_samples, 50),
                    "p95": _pct(self._ttft_samples, 95),
                    "n": len(self._ttft_samples),
                },
                "total_ms": {
                    "p50": _pct(self._total_samples, 50),
                    "p95": _pct(self._total_samples, 95),
                    "n": len(self._total_samples),
                },
                "forced_split_count": self._forced_split_count,
                "dropped_segments": qstats["dropped_segments"],
                "translate_dropped": self._translate_dropped,
            },
        }
