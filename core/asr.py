# -*- coding: utf-8 -*-
"""Single-contract ASR wrapper: SenseVoice ONNX (live beam_size=1) + lazy faster-whisper Kotoba (quality)."""
from __future__ import annotations

import logging
import os
import re
import threading

import numpy as np

from core import DEFAULT_CONFIG

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
MIN_AUDIO_SAMPLES = int(SAMPLE_RATE * 0.1)

_HALLUCINATION_PHRASES = frozenset(
    {
        "ご視聴ありがとうございました",
        "視聴ありがとうございました",
        "ご視聴ありがとうございます",
        "チャンネル登録よろしくお願いします",
        "チャンネル登録お願いします",
        "高評価よろしくお願いします",
        "高評価お願いします",
        "最後までご視聴ありがとうございました",
        "字幕作成",
        "字幕",
        "お疲れ様でした",
        "ありがとうございました",
        "おやすみなさい",
    }
)

_STRIP_PUNCT_RE = re.compile(r"[\s。、．，！？!?.,:;：；「」『』（）()【】\[\]…・ー―\-—~〜]+")
_WHOLE_REPEAT_RE = re.compile(r"^(.{1,32}?)\1+$")
_CJK_SPACE_RE = re.compile(
    r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])\s+(?=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])"
)
_CJK_PUNCT_SPACE_RE = re.compile(
    r"(?<=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])\s+(?=[。、．，！？「」『』（）…・])"
    r"|(?<=[。、．，！？「」『』（）…・])\s+(?=[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff])"
)


def clean_cjk_spaces(text: str) -> str:
    """Remove spurious spaces between Japanese/CJK characters while keeping English word spaces."""
    out = _CJK_SPACE_RE.sub("", text)
    out = _CJK_PUNCT_SPACE_RE.sub("", out)
    return out.strip()


def _normalize_for_match(text: str) -> str:
    return _STRIP_PUNCT_RE.sub("", text).strip()


def should_suppress_hallucination(
    text: str,
    rms: float,
    avg_no_speech_prob: float | None = None,
    avg_logprob: float | None = None,
    max_compression_ratio: float | None = None,
) -> bool:
    """Apply precision hallucination & runaway-repeat filtering without fabricating model metrics."""
    cleaned = text.strip()
    if not cleaned:
        return True

    norm = _normalize_for_match(cleaned)
    if not norm:
        return True

    # Identify exact whole-sentence repetition (single char or multi-char phrase).
    m = _WHOLE_REPEAT_RE.match(norm)
    base_phrase = m.group(1) if m else norm
    repeat_count = (len(norm) // len(base_phrase)) if (m and base_phrase) else 1

    # 1. Runaway single-character loop (e.g. "あ"*8+) — independent of Whisper metrics.
    # Preserves natural interjections like "あああ" or "ううん".
    if len(base_phrase) == 1 and repeat_count >= 8:
        return True

    # 2. Runaway multi-character phrase loop: preserve genuine emotional/song repeats
    # (e.g. "待って待って待って待って" at normal volume & confidence).
    if len(base_phrase) >= 2:
        if repeat_count >= 6:
            return True
        if repeat_count >= 4:
            weak_confidence = (
                rms < 0.008
                or (avg_no_speech_prob is not None and avg_no_speech_prob > 0.50)
                or (max_compression_ratio is not None and max_compression_ratio > 2.4)
            )
            if weak_confidence:
                return True

    is_hallu_phrase = base_phrase in _HALLUCINATION_PHRASES
    if is_hallu_phrase:
        if avg_no_speech_prob is None:
            # SenseVoice path (no Whisper probability outputs): rely on acoustic level or repetition.
            if rms < 0.0025 or repeat_count >= 2:
                return True
        else:
            weak_acoustic = (
                rms < 0.0025
                or avg_no_speech_prob > 0.60
                or (avg_logprob is not None and avg_logprob < -1.0)
            )
            extreme_repeat = repeat_count >= 2 and (
                max_compression_ratio is not None and max_compression_ratio > 2.4
            )
            if weak_acoustic or extreme_repeat:
                return True

    return False


class ASREngine:
    """Unified ASR adapter exposing transcribe_pcm(pcm_16k, language, beam_size).

    - beam_size <= 1 (live): local SenseVoice ONNX via sherpa-onnx (CPU INT8).
    - beam_size > 1 (quality / M3 offline): lazy-loaded faster-whisper Kotoba model.
    """

    def __init__(
        self,
        model_path: str,
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int = 8,
        default_language: str = "ja",
        sensevoice_model_path: str | None = None,
        sensevoice_tokens_path: str | None = None,
        sensevoice_use_itn: bool = True,
    ) -> None:
        asr_defaults = DEFAULT_CONFIG["asr"]
        self.model_path = model_path
        self.device = device
        self.compute_type = compute_type
        self.cpu_threads = int(cpu_threads)
        self.default_language = default_language
        self.sensevoice_model_path = (
            sensevoice_model_path
            if sensevoice_model_path is not None
            else str(asr_defaults["sensevoice_model_path"])
        )
        self.sensevoice_tokens_path = (
            sensevoice_tokens_path
            if sensevoice_tokens_path is not None
            else str(asr_defaults["sensevoice_tokens_path"])
        )
        self.sensevoice_use_itn = bool(sensevoice_use_itn)

        self._lock = threading.Lock()
        self._sv_recognizers: dict[tuple[str, bool], object] = {}
        self._sv_recognizer = None
        self._sv_language: str | None = None
        self._whisper_model = None
        self._warmed_up = False
        self._last_backend: str = "sensevoice"
        self._last_error: str | None = None
        self.last_detected_language: str | None = None

    @property
    def loaded(self) -> bool:
        return self._sv_recognizer is not None or self._whisper_model is not None

    def _ensure_sensevoice(self, language: str, use_itn: bool | None = None):
        lang = (language or self.default_language or "ja").strip().lower()
        if lang not in ("ja", "zh", "en", "yue", "ko", "auto"):
            lang = "auto"
        effective_itn = self.sensevoice_use_itn if use_itn is None else bool(use_itn)
        cache_key = (lang, effective_itn)
        with self._lock:
            cached = self._sv_recognizers.get(cache_key)
            if cached is not None:
                self._sv_recognizer = cached
                self._sv_language = lang
                return cached
            import sherpa_onnx

            logger.info(
                "Loading SenseVoice ONNX: %s (lang=%s, itn=%s, threads=%d)",
                self.sensevoice_model_path,
                lang,
                effective_itn,
                self.cpu_threads,
            )
            try:
                rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                    model=self.sensevoice_model_path,
                    tokens=self.sensevoice_tokens_path,
                    language=lang,
                    use_itn=effective_itn,
                    num_threads=self.cpu_threads,
                    provider="cpu",
                )
                self._sv_recognizers[cache_key] = rec
                self._sv_recognizer = rec
                self._sv_language = lang
                self._last_error = None
                return rec
            except Exception as exc:
                self._last_error = repr(exc)
                raise

    def _ensure_whisper(self):
        with self._lock:
            if self._whisper_model is not None:
                return self._whisper_model
            from faster_whisper import WhisperModel

            if not os.path.isdir(self.model_path):
                err = FileNotFoundError(f"找不到本機 Whisper 模型目錄：{self.model_path}")
                self._last_error = repr(err)
                raise err
            logger.info(
                "Lazy-loading faster-whisper model: %s (device=%s, compute_type=%s, threads=%d, local_only=True)",
                self.model_path,
                self.device,
                self.compute_type,
                self.cpu_threads,
            )
            try:
                self._whisper_model = WhisperModel(
                    self.model_path,
                    device=self.device,
                    compute_type=self.compute_type,
                    cpu_threads=self.cpu_threads,
                    local_files_only=True,
                )
                self._last_error = None
                return self._whisper_model
            except Exception as exc:
                self._last_error = repr(exc)
                raise

    def load(self) -> None:
        self._ensure_sensevoice(self.default_language)

    def warmup(self, language: str | None = None) -> None:
        """Load live SenseVoice recognizer once and run a short silent pass."""
        lang = language or self.default_language
        self._ensure_sensevoice(lang)
        if self._warmed_up and self._sv_recognizer is not None:
            return
        dummy = np.zeros(SAMPLE_RATE, dtype=np.float32)
        try:
            self.transcribe_pcm(dummy, language=lang, beam_size=1)
            self._warmed_up = True
        except Exception as exc:
            logger.warning("ASR warmup pass warning: %r", exc)

    def transcribe_pcm(
        self,
        pcm_16k: np.ndarray,
        language: str = "ja",
        beam_size: int = 1,
        use_itn: bool | None = None,
    ) -> str:
        """Transcribe a 16 kHz mono float32 segment into cleaned source text."""
        self.last_detected_language = None
        audio = np.asarray(pcm_16k, dtype=np.float32).reshape(-1)
        if audio.size < MIN_AUDIO_SAMPLES:
            return ""
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        rms = float(np.sqrt(np.mean(audio * audio)))

        if int(beam_size) <= 1:
            return self._transcribe_sensevoice(audio, rms, language, use_itn=use_itn)
        return self._transcribe_whisper(audio, rms, language, int(beam_size))

    def _transcribe_sensevoice(
        self,
        audio: np.ndarray,
        rms: float,
        language: str,
        use_itn: bool | None = None,
    ) -> str:
        self._last_backend = "sensevoice"
        recognizer = self._ensure_sensevoice(language, use_itn=use_itn)
        with self._lock:
            try:
                stream = recognizer.create_stream()
                stream.accept_waveform(SAMPLE_RATE, audio)
                recognizer.decode_stream(stream)
                result = stream.result
                raw_text = str(result.text or "")
                self.last_detected_language = str(getattr(result, "lang", "") or "").strip("<|> ").lower() or None
                self._last_error = None
            except Exception as exc:
                self._last_error = repr(exc)
                raise

        text = clean_cjk_spaces(raw_text)
        if not text:
            return ""
        if should_suppress_hallucination(text=text, rms=rms):
            logger.debug("Suppressed SenseVoice hallucination/repeat %r (rms=%.5f)", text, rms)
            return ""
        return text

    def _transcribe_whisper(self, audio: np.ndarray, rms: float, language: str, beam_size: int) -> str:
        self._last_backend = "faster-whisper"
        model = self._ensure_whisper()
        with self._lock:
            try:
                segments_iter, _info = model.transcribe(
                    audio,
                    language=language or self.default_language,
                    beam_size=max(1, beam_size),
                    condition_on_previous_text=False,
                    vad_filter=False,
                    without_timestamps=True,
                    temperature=0.0,
                )
                segments = list(segments_iter)
                self._last_error = None
            except Exception as exc:
                self._last_error = repr(exc)
                raise

        if not segments:
            return ""

        text = "".join(seg.text for seg in segments).strip()
        if not text:
            return ""

        avg_no_speech = sum(float(getattr(s, "no_speech_prob", 0.0)) for s in segments) / len(segments)
        avg_logprob = sum(float(getattr(s, "avg_logprob", 0.0)) for s in segments) / len(segments)
        max_comp = max(float(getattr(s, "compression_ratio", 1.0)) for s in segments)

        if should_suppress_hallucination(
            text=text,
            rms=rms,
            avg_no_speech_prob=avg_no_speech,
            avg_logprob=avg_logprob,
            max_compression_ratio=max_comp,
        ):
            logger.debug(
                "Suppressed Whisper hallucination %r (rms=%.5f, no_speech=%.2f, logprob=%.2f, comp=%.2f)",
                text,
                rms,
                avg_no_speech,
                avg_logprob,
                max_comp,
            )
            return ""
        return text

    def get_status(self) -> dict:
        sensevoice_ready = bool(
            self.sensevoice_model_path
            and os.path.isfile(self.sensevoice_model_path)
            and self.sensevoice_tokens_path
            and os.path.isfile(self.sensevoice_tokens_path)
        )
        whisper_ready = bool(self.model_path and os.path.isdir(self.model_path))
        return {
            "loaded": self.loaded,
            "backend": self._last_backend,
            "sensevoice_model_path": self.sensevoice_model_path,
            "sensevoice_loaded": self._sv_recognizer is not None,
            "sensevoice_ready": sensevoice_ready,
            "sensevoice_use_itn": self.sensevoice_use_itn,
            "whisper_model_path": self.model_path,
            "whisper_loaded": self._whisper_model is not None,
            "whisper_ready": whisper_ready,
            "device": self.device,
            "compute_type": self.compute_type,
            "cpu_threads": self.cpu_threads,
            "last_error": self._last_error,
        }
