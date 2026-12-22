# -*- coding: utf-8 -*-
"""Streaming PyAV audio decoder + job-local Silero VAD + bounded lookahead merge + streaming ASR."""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

import av
import numpy as np

from core.asr import ASREngine
from core.offline_asr import OfflineFileASR
from core.subtitles import Cue
from core.vad import AudioSegment, FRAME_MS, FRAME_SAMPLES, SAMPLE_RATE, SileroVAD

logger = logging.getLogger(__name__)

ALLOWED_DEMUXER_TOKENS = frozenset({"mp3", "wav", "mov", "mp4", "m4a", "matroska", "webm", "ogg", "flac"})
MAX_MEDIA_DURATION_SEC = 6 * 3600
DISCONTINUITY_MS = 250.0
MERGE_SHORT_MS = 500
MERGE_GAP_MS = 300
MERGE_MAX_MS = 8000


class MediaCancelledError(RuntimeError):
    """Raised when a streaming media job is canceled by the user or shutdown."""


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise MediaCancelledError("檔案辨識已取消")


def _extract_duration_ms(container, audio_stream) -> int | None:
    if container.duration is not None and container.duration > 0:
        return int(round(container.duration / av.time_base * 1000.0))
    if audio_stream.duration is not None and audio_stream.time_base is not None and audio_stream.duration > 0:
        return int(round(float(audio_stream.duration * audio_stream.time_base) * 1000.0))
    return None


def _merge_segments(prev_seg: AudioSegment, next_seg: AudioSegment) -> AudioSegment | None:
    prev_dur = prev_seg.end_ms - prev_seg.start_ms
    gap_ms = next_seg.start_ms - prev_seg.end_ms
    merged_dur = next_seg.end_ms - prev_seg.start_ms
    if prev_dur >= MERGE_SHORT_MS or gap_ms < 0 or gap_ms >= MERGE_GAP_MS or merged_dur > MERGE_MAX_MS:
        return None
    gap_samples = int(round(gap_ms * SAMPLE_RATE / 1000.0))
    if gap_samples > 0:
        silence = np.zeros(gap_samples, dtype=np.float32)
        pcm = np.concatenate((prev_seg.pcm_16k, silence, next_seg.pcm_16k))
    else:
        pcm = np.concatenate((prev_seg.pcm_16k, next_seg.pcm_16k))
    return AudioSegment(
        pcm_16k=np.ascontiguousarray(pcm, dtype=np.float32),
        start_ms=prev_seg.start_ms,
        end_ms=next_seg.end_ms,
    )


def _clamp_segment(seg: AudioSegment, max_end_ms: int) -> AudioSegment:
    end_ms = min(seg.end_ms, max_end_ms)
    start_ms = min(seg.start_ms, end_ms)
    return AudioSegment(pcm_16k=seg.pcm_16k, start_ms=max(0, start_ms), end_ms=max(0, end_ms))


def extract_and_transcribe_media(
    path: str | Path,
    cfg: dict,
    asr: ASREngine,
    asr_mode: str = "quality",
    language: str = "ja",
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[int, int | None, int], None] | None = None,
    segment_handler: Callable[[AudioSegment, Callable[[], str]], str] | None = None,
    *,
    multilingual: bool = False,
    on_asr_selection: Callable[[str, str], None] | None = None,
    asr_selection: tuple[str, str] | None = None,
) -> tuple[list[Cue], int | None]:
    """Decode local media streamingly into 16 kHz mono PCM, segment via isolated SileroVAD, and transcribe immediately."""
    media_path = Path(path)
    if asr_mode not in ("quality", "fast"):
        raise ValueError(f"不支援的辨識模式：{asr_mode}")

    vad_cfg = cfg["vad"]
    vad = SileroVAD(
        model_path=vad_cfg["model_path"],
        threshold=float(vad_cfg.get("threshold", 0.30)),
        min_silence_ms=int(vad_cfg.get("min_silence_ms", 500)),
        pre_pad_ms=int(vad_cfg.get("pre_pad_ms", 300)),
        post_pad_ms=int(vad_cfg.get("post_pad_ms", 200)),
        min_speech_ms=int(vad_cfg.get("min_speech_ms", 160)),
        max_segment_ms=int(vad_cfg.get("max_segment_ms", 8000)),
    )
    beam_size = int(cfg["asr"].get("beam_size_quality", 5)) if asr_mode == "quality" else 1
    max_duration_ms = MAX_MEDIA_DURATION_SEC * 1000

    cues: list[Cue] = []
    pending_seg: AudioSegment | None = None
    processed_ms = 0
    total_duration_ms: int | None = None
    router = OfflineFileASR(asr) if multilingual else None
    selection = asr_selection
    if router is not None and selection is not None:
        router.validate_selection(*selection)
    probes: list[AudioSegment] = []

    def _recognize_segment(seg: AudioSegment) -> None:
        nonlocal processed_ms
        _check_cancel(cancel_event)

        def recognize():
            if router is not None and selection is not None:
                selected_lang, engine = selection
                return router.transcribe_pcm(seg.pcm_16k, engine=engine, language=selected_lang).strip()
            return asr.transcribe_pcm(seg.pcm_16k, language=language, beam_size=beam_size).strip()

        text = segment_handler(seg, recognize) if segment_handler else recognize()
        if text:
            cues.append(
                Cue(
                    id=len(cues) + 1,
                    start_ms=seg.start_ms,
                    end_ms=seg.end_ms,
                    text=text,
                )
            )
        processed_ms = max(processed_ms, seg.end_ms)
        if on_progress is not None:
            on_progress(processed_ms, total_duration_ms, len(cues))

    def _choose_recognizer(source: str) -> None:
        nonlocal selection
        assert router is not None
        _check_cancel(cancel_event)
        selection = (source, router.select(source, asr_mode))
        if on_asr_selection is not None:
            on_asr_selection(*selection)

    def _finish_probe() -> None:
        assert router is not None
        _check_cancel(cancel_event)
        sample = np.concatenate([seg.pcm_16k[:8 * SAMPLE_RATE] for seg in probes])[:8 * SAMPLE_RATE]
        _choose_recognizer(router.detect_language(sample))
        for item in probes:
            _recognize_segment(item)
        probes.clear()

    def _emit_segment(seg: AudioSegment) -> None:
        if router is not None and selection is None:
            if language == "auto":
                probes.append(seg)
                if len(probes) >= 3 or sum(item.pcm_16k.size for item in probes) >= 3 * SAMPLE_RATE:
                    _finish_probe()
                return
            _choose_recognizer(language)
        _recognize_segment(seg)

    def _push_segment(seg: AudioSegment) -> None:
        nonlocal pending_seg
        if pending_seg is None:
            pending_seg = seg
            return
        merged = _merge_segments(pending_seg, seg)
        if merged is not None:
            pending_seg = merged
            return
        _emit_segment(pending_seg)
        pending_seg = seg

    def _feed_vad_buffer(
        sample_buf: np.ndarray,
        expected_ms: float,
        flush_tail: bool = False,
        actual_end_ms: int | None = None,
    ) -> tuple[np.ndarray, float]:
        nonlocal processed_ms
        offset = 0
        total = sample_buf.size
        while total - offset >= FRAME_SAMPLES:
            frame = sample_buf[offset : offset + FRAME_SAMPLES]
            offset += FRAME_SAMPLES
            seg = vad.process_frame(frame, int(round(expected_ms)))
            expected_ms += FRAME_MS
            if expected_ms > max_duration_ms:
                raise ValueError(f"影音時長超過上限（{MAX_MEDIA_DURATION_SEC // 3600} 小時）")
            if seg is not None:
                _push_segment(seg)
            elif on_progress is not None and int(expected_ms) - processed_ms >= 500:
                processed_ms = int(expected_ms)
                on_progress(processed_ms, total_duration_ms, len(cues))

        rem = sample_buf[offset:]
        if flush_tail and rem.size > 0:
            padded = np.zeros(FRAME_SAMPLES, dtype=np.float32)
            padded[: rem.size] = rem
            seg = vad.process_frame(padded, int(round(expected_ms)))
            tail_end_ms = actual_end_ms if actual_end_ms is not None else int(round(expected_ms + rem.size * 1000.0 / SAMPLE_RATE))
            expected_ms = float(tail_end_ms)
            if seg is not None:
                _push_segment(_clamp_segment(seg, tail_end_ms))
            rem = np.empty(0, dtype=np.float32)
        return rem, expected_ms

    # Restrict PyAV strictly to local file protocol to prevent external resource fetches.
    container = av.open(str(media_path), options={"protocol_whitelist": "file"})
    try:
        fmt_name = (container.format.name or "").lower()
        fmt_tokens = {tok.strip() for tok in fmt_name.split(",") if tok.strip()}
        if not (fmt_tokens & ALLOWED_DEMUXER_TOKENS):
            raise ValueError(f"不支援的影音容器格式：{fmt_name or 'unknown'}")

        if not container.streams.audio:
            raise ValueError("影音檔案不包含音軌")

        audio_stream = container.streams.audio[0]
        total_duration_ms = _extract_duration_ms(container, audio_stream)
        if total_duration_ms is not None and total_duration_ms > max_duration_ms:
            raise ValueError(f"影音時長超過上限（{MAX_MEDIA_DURATION_SEC // 3600} 小時）")

        container_start_ms = (
            float(container.start_time) / float(av.time_base) * 1000.0
            if container.start_time is not None
            else 0.0
        )

        resampler = av.audio.resampler.AudioResampler(format="fltp", layout="mono", rate=SAMPLE_RATE)
        sample_buf = np.empty(0, dtype=np.float32)
        clock_initialized = False
        expected_ms = 0.0
        last_valid_end_ms = 0

        for packet in container.demux(audio_stream):
            _check_cancel(cancel_event)
            for frame in packet.decode():
                _check_cancel(cancel_event)

                frame_pts_ms: float | None = None
                if frame.pts is not None and frame.time_base is not None:
                    frame_pts_ms = max(0.0, float(frame.pts * frame.time_base) * 1000.0 - container_start_ms)

                if not clock_initialized:
                    expected_ms = frame_pts_ms if frame_pts_ms is not None else 0.0
                    clock_initialized = True
                elif frame_pts_ms is not None:
                    buffered_ms = sample_buf.size * 1000.0 / SAMPLE_RATE
                    if abs(frame_pts_ms - (expected_ms + buffered_ms)) > DISCONTINUITY_MS:
                        logger.debug(
                            "Audio PTS discontinuity: expected %.1f ms, got %.1f ms; flushing VAD",
                            expected_ms + buffered_ms,
                            frame_pts_ms,
                        )
                        discont_end_ms = int(round(expected_ms + buffered_ms))
                        sample_buf, expected_ms = _feed_vad_buffer(
                            sample_buf, expected_ms, flush_tail=True, actual_end_ms=discont_end_ms
                        )
                        tail_seg = vad.flush()
                        if tail_seg is not None:
                            _push_segment(_clamp_segment(tail_seg, discont_end_ms))
                        vad.reset()
                        expected_ms = frame_pts_ms

                resampled_frames = resampler.resample(frame)
                for rf in resampled_frames:
                    arr = np.asarray(rf.to_ndarray(), dtype=np.float32)
                    mono = arr[0] if arr.ndim == 2 else arr.reshape(-1)
                    if mono.size == 0:
                        continue
                    sample_buf = mono if sample_buf.size == 0 else np.concatenate((sample_buf, mono))
                    last_valid_end_ms = max(
                        last_valid_end_ms,
                        int(round(expected_ms + sample_buf.size * 1000.0 / SAMPLE_RATE)),
                    )
                    sample_buf, expected_ms = _feed_vad_buffer(sample_buf, expected_ms)

        # 3-step EOF收尾: (1) flush resampler, (2) zero-pad tail clamped to actual end, (3) flush VAD.
        _check_cancel(cancel_event)
        for rf in resampler.resample(None):
            arr = np.asarray(rf.to_ndarray(), dtype=np.float32)
            mono = arr[0] if arr.ndim == 2 else arr.reshape(-1)
            if mono.size > 0:
                sample_buf = mono if sample_buf.size == 0 else np.concatenate((sample_buf, mono))
                last_valid_end_ms = max(
                    last_valid_end_ms,
                    int(round(expected_ms + sample_buf.size * 1000.0 / SAMPLE_RATE)),
                )

        if sample_buf.size > 0:
            actual_end_ms = max(
                last_valid_end_ms,
                int(round(expected_ms + sample_buf.size * 1000.0 / SAMPLE_RATE)),
            )
            sample_buf, expected_ms = _feed_vad_buffer(
                sample_buf, expected_ms, flush_tail=True, actual_end_ms=actual_end_ms
            )
        else:
            actual_end_ms = max(last_valid_end_ms, int(round(expected_ms)))

        final_vad_seg = vad.flush()
        if final_vad_seg is not None:
            _push_segment(_clamp_segment(final_vad_seg, actual_end_ms))

        if pending_seg is not None:
            _emit_segment(pending_seg)
            pending_seg = None
        if probes:
            _finish_probe()

        if on_progress is not None:
            on_progress(actual_end_ms, total_duration_ms, len(cues))

        return cues, total_duration_ms
    finally:
        container.close()
