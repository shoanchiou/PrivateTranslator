# -*- coding: utf-8 -*-
"""WASAPI Loopback audio capture, soxr 16 kHz mono resampling, and silence pump."""
from __future__ import annotations

import inspect
import logging
import threading
import time
from collections import deque
from typing import Callable

import numpy as np
import pyaudiowpatch as pyaudio
import soxr

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
FRAME_SAMPLES = 512  # 32 ms @ 16 kHz
FRAME_DURATION_SEC = FRAME_SAMPLES / TARGET_SAMPLE_RATE


def probe_default_loopback() -> dict:
    """Inspect the current Windows default WASAPI loopback output device."""
    p = None
    try:
        p = pyaudio.PyAudio()
        dev = p.get_default_wasapi_loopback()
        return {
            "available": True,
            "name": str(dev.get("name", "Unknown")),
            "sample_rate": int(dev.get("defaultSampleRate", 48000)),
            "channels": int(dev.get("maxInputChannels", 2)),
            "index": int(dev.get("index", -1)),
            "error": None,
        }
    except Exception as exc:
        return {
            "available": False,
            "name": "",
            "sample_rate": 0,
            "channels": 0,
            "index": -1,
            "error": repr(exc),
        }
    finally:
        if p is not None:
            try:
                p.terminate()
            except Exception:
                pass


class LoopbackCapture:
    """Captures default Windows WASAPI loopback audio and emits 512-sample 16 kHz mono frames."""

    def __init__(
        self,
        on_frame: Callable[..., None],
        on_error: Callable[[str], None] | None = None,
        on_fatal_error: Callable[[str], None] | None = None,
    ) -> None:
        self._on_frame = on_frame
        self._on_error = on_error
        self._on_fatal_error = on_fatal_error
        try:
            params = inspect.signature(on_frame).parameters.values()
            self._on_frame_takes_wall = (
                any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
                or len([p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]) >= 3
            )
        except (ValueError, TypeError):
            self._on_frame_takes_wall = False

        self._pa: pyaudio.PyAudio | None = None
        self._stream = None
        self._resampler: soxr.ResampleStream | None = None

        self._buf_lock = threading.Lock()
        self._raw_chunks: deque[bytes] = deque()
        self._raw_chunks_max = 64
        self._raw_overflow_count = 0
        self._last_cb_time = 0.0
        self._sample_format = pyaudio.paFloat32
        self._channels = 2
        self._sample_rate = 48000
        self._device_name = ""

        self._stop_evt = threading.Event()
        self._pump_thread: threading.Thread | None = None
        self._started = False

        self.level: float = 0.0
        self._samples_emitted = 0

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def overflow_count(self) -> int:
        return self._raw_overflow_count

    @property
    def running(self) -> bool:
        return self._started and not self._stop_evt.is_set()

    @property
    def pump_alive(self) -> bool:
        thread = self._pump_thread
        return thread is not None and thread.is_alive()

    def start(self) -> dict:
        if self._started:
            return {
                "name": self._device_name,
                "sample_rate": self._sample_rate,
                "channels": self._channels,
            }

        self._stop_evt.clear()
        with self._buf_lock:
            self._raw_chunks.clear()
        self._raw_overflow_count = 0
        self._samples_emitted = 0
        self.level = 0.0

        p = pyaudio.PyAudio()
        stream = None
        try:
            dev = p.get_default_wasapi_loopback()
            dev_index = int(dev["index"])
            self._device_name = str(dev.get("name", "Default Loopback"))
            self._sample_rate = int(dev.get("defaultSampleRate", 48000))
            self._channels = max(1, int(dev.get("maxInputChannels", 2)))
            frames_per_buffer = max(256, int(self._sample_rate * 0.02))

            self._resampler = soxr.ResampleStream(
                self._sample_rate,
                TARGET_SAMPLE_RATE,
                num_channels=1,
                dtype="float32",
                quality="HQ",
            )

            def _callback(in_data, frame_count, time_info, status_flags):
                if not self._stop_evt.is_set() and in_data:
                    if status_flags:
                        self._raw_overflow_count += 1
                    with self._buf_lock:
                        if len(self._raw_chunks) >= self._raw_chunks_max:
                            self._raw_chunks.popleft()
                            self._raw_overflow_count += 1
                        self._raw_chunks.append(in_data)
                        self._last_cb_time = time.monotonic()
                return (None, pyaudio.paContinue)

            # Prefer float32; fallback to int16 if driver rejects float32.
            try:
                self._sample_format = pyaudio.paFloat32
                stream = p.open(
                    format=self._sample_format,
                    channels=self._channels,
                    rate=self._sample_rate,
                    input=True,
                    input_device_index=dev_index,
                    frames_per_buffer=frames_per_buffer,
                    stream_callback=_callback,
                )
            except Exception as first_exc:
                logger.warning("WASAPI float32 open failed (%r), retrying paInt16", first_exc)
                self._sample_format = pyaudio.paInt16
                stream = p.open(
                    format=self._sample_format,
                    channels=self._channels,
                    rate=self._sample_rate,
                    input=True,
                    input_device_index=dev_index,
                    frames_per_buffer=frames_per_buffer,
                    stream_callback=_callback,
                )

            self._pa = p
            self._stream = stream
            self._last_cb_time = time.monotonic()
            self._started = True

            self._pump_thread = threading.Thread(
                target=self._pump_loop,
                name="wasapi-pump",
                daemon=True,
            )
            self._pump_thread.start()
            stream.start_stream()

            logger.info(
                "Loopback started: %s (%d Hz, %d ch, fmt=%s)",
                self._device_name,
                self._sample_rate,
                self._channels,
                "float32" if self._sample_format == pyaudio.paFloat32 else "int16",
            )
            return {
                "name": self._device_name,
                "sample_rate": self._sample_rate,
                "channels": self._channels,
            }
        except Exception:
            self._stop_evt.set()
            self._started = False
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            try:
                p.terminate()
            except Exception:
                pass
            self._stream = None
            self._pa = None
            self._resampler = None
            raise

    def stop(self) -> bool:
        """Stop capture stream and pump thread. Returns True only if pump exited cleanly."""
        self._stop_evt.set()
        self._started = False

        thread = self._pump_thread
        pump_exited = True
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
            if thread.is_alive():
                pump_exited = False
                logger.error("WASAPI pump thread did not exit within timeout")
        if pump_exited:
            self._pump_thread = None

        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                if stream.is_active():
                    stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

        pa = self._pa
        self._pa = None
        if pa is not None:
            try:
                pa.terminate()
            except Exception:
                pass

        with self._buf_lock:
            self._raw_chunks.clear()
        if pump_exited:
            self._resampler = None
        self.level = 0.0
        return pump_exited

    def _decode_chunk_mono(self, raw: bytes) -> np.ndarray:
        if self._sample_format == pyaudio.paFloat32:
            arr = np.frombuffer(raw, dtype=np.float32)
        else:
            arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        usable = (arr.size // self._channels) * self._channels
        if usable == 0:
            return np.empty(0, dtype=np.float32)
        arr = arr[:usable].reshape(-1, self._channels)
        mono = arr.mean(axis=1, dtype=np.float32)
        return np.ascontiguousarray(mono, dtype=np.float32)

    def _update_level(self, frame: np.ndarray) -> None:
        rms = float(np.sqrt(np.mean(frame * frame)))
        scaled = min(1.0, rms * 6.0)
        # Fast attack, smooth decay so soft whispers stay visible.
        if scaled > self.level:
            self.level = self.level * 0.35 + scaled * 0.65
        else:
            self.level = self.level * 0.78 + scaled * 0.22
        if self.level < 0.002:
            self.level = 0.0

    def _report_error(self, msg: str) -> None:
        if self._on_error is not None:
            try:
                self._on_error(msg)
            except Exception:
                pass

    def _emit_frame(self, frame: np.ndarray) -> None:
        ts_ms = int(self._samples_emitted * 1000 / TARGET_SAMPLE_RATE)
        wall_ts = time.perf_counter()
        self._samples_emitted += FRAME_SAMPLES
        self._update_level(frame)
        try:
            if self._on_frame_takes_wall:
                self._on_frame(frame, ts_ms, wall_ts)
            else:
                self._on_frame(frame, ts_ms)
        except Exception as exc:
            logger.exception("on_frame handler failed: %r", exc)
            self._report_error(f"Audio frame error: {exc}")

    def _feed_resampler(self, mono: np.ndarray, pending: np.ndarray) -> np.ndarray:
        resampler = self._resampler
        if resampler is None or mono.size == 0:
            return pending
        resampled = resampler.resample_chunk(mono, last=False)
        if resampled.size == 0:
            return pending
        resampled = np.asarray(resampled, dtype=np.float32).reshape(-1)
        pending = np.concatenate([pending, resampled]) if pending.size > 0 else resampled
        while pending.size >= FRAME_SAMPLES and not self._stop_evt.is_set():
            frame = np.ascontiguousarray(pending[:FRAME_SAMPLES], dtype=np.float32)
            pending = pending[FRAME_SAMPLES:]
            self._emit_frame(frame)
        return pending

    def _pump_loop(self) -> None:
        pending = np.empty(0, dtype=np.float32)
        in_silence_samples = max(1, int(round(self._sample_rate * FRAME_DURATION_SEC)))
        in_zero_chunk = np.zeros(in_silence_samples, dtype=np.float32)
        next_silence_at = time.monotonic() + FRAME_DURATION_SEC

        try:
            while not self._stop_evt.is_set():
                chunks: list[bytes] = []
                with self._buf_lock:
                    while self._raw_chunks:
                        chunks.append(self._raw_chunks.popleft())
                    last_cb = self._last_cb_time

                if chunks:
                    mono_parts = [self._decode_chunk_mono(c) for c in chunks]
                    mono_parts = [m for m in mono_parts if m.size > 0]
                    if mono_parts:
                        mono = np.concatenate(mono_parts) if len(mono_parts) > 1 else mono_parts[0]
                        pending = self._feed_resampler(mono, pending)
                    next_silence_at = time.monotonic() + FRAME_DURATION_SEC
                else:
                    # Windows WASAPI loopback pauses callbacks during digital silence.
                    # Feed native-rate zeros through the SAME soxr resampler so internal filter
                    # delay flushes cleanly into trailing speech instead of leaking on resume.
                    now = time.monotonic()
                    if now - last_cb >= 0.064 and now >= next_silence_at:
                        pending = self._feed_resampler(in_zero_chunk, pending)
                        next_silence_at += FRAME_DURATION_SEC
                        if now - next_silence_at > FRAME_DURATION_SEC * 3:
                            next_silence_at = now + FRAME_DURATION_SEC

                self._stop_evt.wait(0.016)
        except Exception as exc:
            logger.exception("WASAPI pump loop crashed: %r", exc)
            self._started = False
            self._stop_evt.set()
            msg = f"Audio pump error: {exc}"
            self._report_error(msg)
            if self._on_fatal_error is not None:
                try:
                    self._on_fatal_error(msg)
                except Exception:
                    pass
