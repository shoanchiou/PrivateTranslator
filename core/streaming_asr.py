# -*- coding: utf-8 -*-
"""Unified streaming ASR interface: Nemotron 3.5 Streaming 0.6B INT8 (CPU) + SenseVoice fallback."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from core.asr import ASREngine, SAMPLE_RATE, clean_cjk_spaces, should_suppress_hallucination

logger = logging.getLogger(__name__)

# i9-12900H has 6 P-cores; >6 threads spills onto E-cores and degrades ONNX INT8 RTF sharply (1.75 -> 0.77).
DEFAULT_NEMOTRON_THREADS = 6
TAIL_SILENCE_SAMPLES = int(SAMPLE_RATE * 0.32)


@dataclass(slots=True)
class ASRResult:
    text: str
    engine: str
    elapsed_ms: float
    is_final: bool = True


class StreamingASR(Protocol):
    engine_name: str

    def warmup(self) -> None: ...
    def reset(self, language: str = "ja") -> None: ...
    def accept_pcm(self, pcm_16k: np.ndarray) -> str: ...
    def finalize(self, rms: float | None = None) -> ASRResult: ...
    def transcribe_segment(self, pcm_16k: np.ndarray, language: str = "ja") -> ASRResult: ...


def _find_model_file(model_dir: Path, prefix: str) -> Path:
    int8_matches = sorted(model_dir.glob(f"{prefix}*.int8.onnx"))
    if int8_matches:
        return int8_matches[0]
    matches = sorted(model_dir.glob(f"{prefix}*.onnx"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"找不到 Nemotron 模型檔 ({prefix}*.onnx)：{model_dir}")


class NemotronStreamingASR:
    """True cache-aware streaming ASR using sherpa-onnx OnlineRecognizer.from_transducer (160ms INT8)."""

    engine_name = "nemotron"

    def __init__(
        self,
        model_dir: str | Path,
        language: str = "ja",
        num_threads: int = DEFAULT_NEMOTRON_THREADS,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.default_language = (language or "ja").strip().lower()
        # Cap at 6 threads by default to avoid hybrid-core E-core barrier stalls.
        self.num_threads = max(1, min(int(num_threads), 6))

        self._lock = threading.Lock()
        self._recognizer = None
        self._stream = None
        self._stream_language: str | None = None
        self._rms_sq_sum = 0.0
        self._rms_samples = 0
        self._warmed_up = False

    def _ensure_recognizer(self):
        if self._recognizer is not None:
            return self._recognizer
        import sherpa_onnx

        encoder = _find_model_file(self.model_dir, "encoder")
        decoder = _find_model_file(self.model_dir, "decoder")
        joiner = _find_model_file(self.model_dir, "joiner")
        tokens = self.model_dir / "tokens.txt"
        if not tokens.is_file():
            raise FileNotFoundError(f"找不到 Nemotron tokens.txt：{tokens}")

        t0 = time.perf_counter()
        logger.info(
            "Loading Nemotron 3.5 Streaming ONNX: %s (lang=%s, threads=%d)",
            self.model_dir,
            self.default_language,
            self.num_threads,
        )
        self._recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
            encoder=str(encoder),
            decoder=str(decoder),
            joiner=str(joiner),
            tokens=str(tokens),
            provider="cpu",
            num_threads=self.num_threads,
            sample_rate=SAMPLE_RATE,
            feature_dim=80,
        )
        logger.info("Nemotron loaded in %.1f ms", (time.perf_counter() - t0) * 1000.0)
        return self._recognizer

    def _new_stream(self, language: str):
        rec = self._ensure_recognizer()
        lang = (language or self.default_language or "ja").strip().lower()
        stream = rec.create_stream()
        stream.set_option("language", lang)
        self._stream = stream
        self._stream_language = lang
        self._rms_sq_sum = 0.0
        self._rms_samples = 0
        return stream

    def warmup(self) -> None:
        with self._lock:
            if self._warmed_up and self._recognizer is not None:
                return
            rec = self._ensure_recognizer()
            stream = rec.create_stream()
            stream.set_option("language", self.default_language)
            stream.accept_waveform(SAMPLE_RATE, np.zeros(int(SAMPLE_RATE * 0.5), dtype=np.float32))
            stream.input_finished()
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            self._warmed_up = True

    def reset(self, language: str = "ja") -> None:
        with self._lock:
            self._new_stream(language)

    def accept_pcm(self, pcm_16k: np.ndarray, language: str | None = None) -> str:
        """Incrementally encode a chunk of 16 kHz float32 audio and return current partial text."""
        audio = np.asarray(pcm_16k, dtype=np.float32).reshape(-1)
        if audio.size == 0:
            return ""
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        with self._lock:
            rec = self._ensure_recognizer()
            if self._stream is None or (language and language.strip().lower() != self._stream_language):
                self._new_stream(language or self.default_language)
            assert self._stream is not None
            self._rms_sq_sum += float(np.dot(audio, audio))
            self._rms_samples += int(audio.size)
            self._stream.accept_waveform(SAMPLE_RATE, audio)
            while rec.is_ready(self._stream):
                rec.decode_stream(self._stream)
            raw_text = str(rec.get_result(self._stream) or "")
        return clean_cjk_spaces(raw_text)

    def finalize(self, rms: float | None = None) -> ASRResult:
        """Flush tail silence, finalize active stream, apply hallucination guard, and reset."""
        t0 = time.perf_counter()
        with self._lock:
            if self._stream is None or self._recognizer is None:
                return ASRResult(text="", engine=self.engine_name, elapsed_ms=0.0, is_final=True)
            rec = self._recognizer
            stream = self._stream
            lang = self._stream_language or self.default_language
            computed_rms = (
                float(rms)
                if rms is not None
                else (float(np.sqrt(self._rms_sq_sum / self._rms_samples)) if self._rms_samples > 0 else 0.0)
            )
            stream.accept_waveform(SAMPLE_RATE, np.zeros(TAIL_SILENCE_SAMPLES, dtype=np.float32))
            stream.input_finished()
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            raw_text = str(rec.get_result(stream) or "")
            self._new_stream(lang)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        text = clean_cjk_spaces(raw_text)
        if text and should_suppress_hallucination(text=text, rms=computed_rms):
            logger.debug("Suppressed Nemotron hallucination/repeat %r (rms=%.5f)", text, computed_rms)
            text = ""
        return ASRResult(text=text, engine=self.engine_name, elapsed_ms=elapsed_ms, is_final=True)

    def transcribe_segment(self, pcm_16k: np.ndarray, language: str = "ja") -> ASRResult:
        """Decode a complete 16 kHz mono float32 segment cleanly."""
        audio = np.asarray(pcm_16k, dtype=np.float32).reshape(-1)
        if audio.size < int(SAMPLE_RATE * 0.1):
            return ASRResult(text="", engine=self.engine_name, elapsed_ms=0.0, is_final=True)
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        rms = float(np.sqrt(np.mean(audio * audio)))
        t0 = time.perf_counter()
        with self._lock:
            rec = self._ensure_recognizer()
            stream = rec.create_stream()
            stream.set_option("language", (language or self.default_language or "ja").strip().lower())
            stream.accept_waveform(SAMPLE_RATE, audio)
            stream.accept_waveform(SAMPLE_RATE, np.zeros(TAIL_SILENCE_SAMPLES, dtype=np.float32))
            stream.input_finished()
            while rec.is_ready(stream):
                rec.decode_stream(stream)
            raw_text = str(rec.get_result(stream) or "")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        text = clean_cjk_spaces(raw_text)
        if text and should_suppress_hallucination(text=text, rms=rms):
            text = ""
        return ASRResult(text=text, engine=self.engine_name, elapsed_ms=elapsed_ms, is_final=True)


class SenseVoiceFallbackASR:
    """Adapter wrapping ASREngine (SenseVoice ONNX ITN=True) under the StreamingASR contract."""

    engine_name = "sensevoice"

    def __init__(self, asr: ASREngine, language: str = "ja", use_itn: bool = True) -> None:
        self._asr = asr
        self._language = language
        self._use_itn = bool(use_itn)
        self._buf: list[np.ndarray] = []

    def warmup(self) -> None:
        self._asr._ensure_sensevoice(self._language, use_itn=self._use_itn)
        self._asr.warmup()

    def reset(self, language: str = "ja") -> None:
        self._language = language
        self._buf.clear()

    def accept_pcm(self, pcm_16k: np.ndarray) -> str:
        arr = np.asarray(pcm_16k, dtype=np.float32).reshape(-1)
        if arr.size > 0:
            self._buf.append(arr.copy())
        return ""

    def finalize(self, rms: float | None = None) -> ASRResult:
        _ = rms
        if not self._buf:
            return ASRResult(text="", engine=self.engine_name, elapsed_ms=0.0, is_final=True)
        pcm = np.concatenate(self._buf) if len(self._buf) > 1 else self._buf[0]
        self._buf.clear()
        return self.transcribe_segment(pcm, language=self._language)

    def transcribe_segment(self, pcm_16k: np.ndarray, language: str = "ja") -> ASRResult:
        t0 = time.perf_counter()
        text = self._asr.transcribe_pcm(
            pcm_16k,
            language=language or self._language,
            beam_size=1,
            use_itn=self._use_itn,
        )
        return ASRResult(
            text=text,
            engine=self.engine_name,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            is_final=True,
        )
