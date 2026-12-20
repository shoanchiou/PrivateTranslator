# -*- coding: utf-8 -*-
"""Silero VAD ONNX state machine and thread-safe bounded segment queue."""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np
import onnxruntime as ort

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
FRAME_MS = 32  # 512 / 16000 * 1000


@dataclass(slots=True)
class AudioSegment:
    pcm_16k: np.ndarray
    start_ms: int
    end_ms: int
    last_speech_wall_ts: float = 0.0
    vad_emit_wall_ts: float = 0.0
    forced_split: bool = False


class SileroVAD:
    """Streaming Silero VAD (ONNX CPU) supporting primary (x,h,c) plus v4/v5 signatures."""

    def __init__(
        self,
        model_path: str,
        threshold: float = 0.30,
        min_silence_ms: int = 500,
        pre_pad_ms: int = 300,
        post_pad_ms: int = 200,
        min_speech_ms: int = 160,
        max_segment_ms: int = 8000,
        end_threshold: float | None = None,
        soft_split_ms: int = 0,
    ) -> None:
        self.model_path = model_path
        self.threshold = float(threshold)
        self.end_threshold = float(end_threshold) if end_threshold is not None else self.threshold
        self.soft_split_ms = int(soft_split_ms)
        self.min_silence_ms = int(min_silence_ms)
        self.pre_pad_ms = int(pre_pad_ms)
        self.post_pad_ms = int(post_pad_ms)
        self.min_speech_ms = int(min_speech_ms)
        self.max_segment_ms = int(max_segment_ms)

        self._min_silence_frames = max(1, (self.min_silence_ms + FRAME_MS - 1) // FRAME_MS)
        self._pre_pad_frames = max(0, (self.pre_pad_ms + FRAME_MS - 1) // FRAME_MS)
        self._post_pad_frames = max(0, (self.post_pad_ms + FRAME_MS - 1) // FRAME_MS)
        self._min_speech_frames = max(1, (self.min_speech_ms + FRAME_MS - 1) // FRAME_MS)
        self._soft_split_frames = (
            (self.soft_split_ms + FRAME_MS - 1) // FRAME_MS if self.soft_split_ms > 0 else 0
        )
        self._max_segment_frames = max(
            self._min_speech_frames + 1,
            (self.max_segment_ms + FRAME_MS - 1) // FRAME_MS,
        )

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self._session = ort.InferenceSession(
            model_path,
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )

        input_names = [inp.name for inp in self._session.get_inputs()]
        if {"x", "h", "c"}.issubset(input_names):
            self._variant = "xhc"
        elif {"input", "state", "sr"}.issubset(input_names):
            self._variant = "v5"
        elif {"input", "sr", "h", "c"}.issubset(input_names):
            self._variant = "v4"
        else:
            raise ValueError(f"Unsupported Silero VAD ONNX input signature: {input_names}")

        self._sr_arr = np.array(SAMPLE_RATE, dtype=np.int64)
        self._h = np.zeros((2, 1, 64), dtype=np.float32)
        self._c = np.zeros((2, 1, 64), dtype=np.float32)
        self._state = np.zeros((2, 1, 128), dtype=np.float32)

        self._pre_pad: deque[np.ndarray] = deque(maxlen=self._pre_pad_frames)
        self._in_speech = False
        self._speech_frames: list[np.ndarray] = []
        self._speech_start_ms = 0
        self._active_speech_frames = 0
        self._trailing_silence_frames = 0
        self._last_ts_ms = 0
        self._last_speech_wall_ts = 0.0
        self._continued_after_max = False

    @property
    def variant(self) -> str:
        return self._variant

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset(self) -> None:
        self._h.fill(0.0)
        self._c.fill(0.0)
        self._state.fill(0.0)
        self._pre_pad.clear()
        self._in_speech = False
        self._speech_frames.clear()
        self._speech_start_ms = 0
        self._active_speech_frames = 0
        self._trailing_silence_frames = 0
        self._last_ts_ms = 0
        self._last_speech_wall_ts = 0.0
        self._continued_after_max = False

    def _infer_prob(self, frame: np.ndarray) -> float:
        x = frame.reshape(1, FRAME_SAMPLES).astype(np.float32, copy=False)
        if self._variant == "xhc":
            prob, new_h, new_c = self._session.run(
                None,
                {"x": x, "h": self._h, "c": self._c},
            )
            self._h = new_h
            self._c = new_c
            return float(prob[0, 0])
        if self._variant == "v5":
            out, new_state = self._session.run(
                None,
                {"input": x, "state": self._state, "sr": self._sr_arr},
            )
            self._state = new_state
            return float(out[0, 0])
        out, new_h, new_c = self._session.run(
            None,
            {"input": x, "sr": self._sr_arr, "h": self._h, "c": self._c},
        )
        self._h = new_h
        self._c = new_c
        return float(out[0, 0])

    def _build_segment(
        self,
        trim_trailing: int,
        end_ts_ms: int,
        force_split: bool = False,
    ) -> AudioSegment | None:
        frames = self._speech_frames
        active_count = self._active_speech_frames
        was_continued = self._continued_after_max
        last_speech_wall = self._last_speech_wall_ts
        self._speech_frames = []
        self._in_speech = False
        self._active_speech_frames = 0
        self._trailing_silence_frames = 0
        self._last_speech_wall_ts = 0.0
        self._continued_after_max = force_split

        # Keep trimmed trailing silence frames as pre-pad for immediate next utterance.
        if trim_trailing > 0 and self._pre_pad_frames > 0 and frames:
            kept_silence = frames[-trim_trailing:] if trim_trailing <= len(frames) else frames
            for sf in kept_silence[-self._pre_pad_frames :]:
                self._pre_pad.append(sf)

        min_required = 1 if was_continued else self._min_speech_frames
        if not frames or active_count < min_required:
            return None

        if trim_trailing > 0:
            if trim_trailing >= len(frames):
                return None
            frames = frames[:-trim_trailing]
            end_ts_ms = max(self._speech_start_ms, end_ts_ms - trim_trailing * FRAME_MS)

        if not frames:
            return None

        pcm = np.ascontiguousarray(np.concatenate(frames), dtype=np.float32)
        return AudioSegment(
            pcm_16k=pcm,
            start_ms=self._speech_start_ms,
            end_ms=end_ts_ms,
            last_speech_wall_ts=last_speech_wall,
            vad_emit_wall_ts=time.perf_counter(),
            forced_split=force_split,
        )

    def process_frame(
        self,
        frame_512: np.ndarray,
        timestamp_ms: int,
        wall_ts: float | None = None,
    ) -> AudioSegment | None:
        """Feed one 512-sample float32 frame @ 16 kHz. Returns an AudioSegment when complete."""
        frame = np.asarray(frame_512, dtype=np.float32).reshape(-1)
        if frame.size != FRAME_SAMPLES:
            raise ValueError(f"Expected {FRAME_SAMPLES} samples, got {frame.size}")

        now_wall = wall_ts if wall_ts is not None else time.perf_counter()
        frame_copy = frame.copy()
        end_ts_ms = timestamp_ms + FRAME_MS
        self._last_ts_ms = end_ts_ms

        prob = self._infer_prob(frame_copy)

        if not self._in_speech:
            if prob >= self.threshold:
                self._in_speech = True
                pre = list(self._pre_pad)
                self._pre_pad.clear()
                self._speech_start_ms = max(0, timestamp_ms - len(pre) * FRAME_MS)
                self._speech_frames = pre
                self._speech_frames.append(frame_copy)
                self._active_speech_frames = 1
                self._trailing_silence_frames = 0
                self._last_speech_wall_ts = now_wall
            else:
                self._pre_pad.append(frame_copy)
            return None

        # Currently inside a speech segment: hysteresis keeps soft tails intact.
        is_speech = prob >= self.end_threshold
        self._speech_frames.append(frame_copy)
        if is_speech:
            self._active_speech_frames += 1
            self._trailing_silence_frames = 0
            self._last_speech_wall_ts = now_wall
        else:
            self._trailing_silence_frames += 1

        if self._trailing_silence_frames >= self._min_silence_frames:
            trim = max(0, self._trailing_silence_frames - self._post_pad_frames)
            return self._build_segment(trim_trailing=trim, end_ts_ms=end_ts_ms)

        if (
            self._soft_split_frames > 0
            and len(self._speech_frames) >= self._soft_split_frames
            and self._trailing_silence_frames >= 3
        ):
            trim = max(0, self._trailing_silence_frames - self._post_pad_frames)
            return self._build_segment(trim_trailing=trim, end_ts_ms=end_ts_ms, force_split=False)

        if len(self._speech_frames) >= self._max_segment_frames:
            return self._build_segment(trim_trailing=0, end_ts_ms=end_ts_ms, force_split=True)

        return None

    def flush(self) -> AudioSegment | None:
        """Emit any pending segment longer than min_speech_ms (used at EOF or stop)."""
        if not self._in_speech or not self._speech_frames:
            return None
        trim = max(0, self._trailing_silence_frames - self._post_pad_frames)
        return self._build_segment(trim_trailing=trim, end_ts_ms=self._last_ts_ms)


class BoundedSegmentQueue:
    """Thread-safe bounded queue that drops the oldest unprocessed live segment on overflow."""

    def __init__(self, maxsize: int = 6) -> None:
        self.maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()
        self._queue: deque[AudioSegment] = deque()
        self.dropped_segments = 0
        self.backlog_warning = False

    def put_drop_oldest(self, segment: AudioSegment) -> bool:
        dropped = False
        with self._lock:
            if len(self._queue) >= self.maxsize:
                self._queue.popleft()
                self.dropped_segments += 1
                self.backlog_warning = True
                dropped = True
            self._queue.append(segment)
        return dropped

    def get_nowait(self) -> AudioSegment | None:
        with self._lock:
            if not self._queue:
                return None
            seg = self._queue.popleft()
            if len(self._queue) <= 1:
                self.backlog_warning = False
            return seg

    def size(self) -> int:
        with self._lock:
            return len(self._queue)

    def clear(self, reset_dropped: bool = False) -> None:
        with self._lock:
            self._queue.clear()
            self.backlog_warning = False
            if reset_dropped:
                self.dropped_segments = 0

    def stats(self) -> dict:
        with self._lock:
            return {
                "queue_size": len(self._queue),
                "queue_maxsize": self.maxsize,
                "dropped_segments": self.dropped_segments,
                "backlog_warning": self.backlog_warning,
            }
