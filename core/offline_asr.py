"""CPU recognizers used by new file jobs, loaded one at a time."""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np

from core.asr import ASREngine, clean_cjk_spaces, should_suppress_hallucination
from core.defaults import PROJECT_ROOT
from core.languages import (
    FILE_SPEECH_LANGUAGES,
    SENSEVOICE_LANGUAGES,
    detect_text_language,
    language_name,
)
from core.vad import SAMPLE_RATE

_PACKAGES = {
    "qwen3_asr": (
        "sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx",
         "tokenizer/vocab.json", "tokenizer/merges.txt", "tokenizer/tokenizer_config.json"),
    ),
    "parakeet_ja": (
        "sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8",
        ("model.int8.onnx", "tokens.txt"),
    ),
    "firered_asr2": (
        "sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26",
        ("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"),
    ),
}
ASR_NAMES = {
    "qwen3_asr": "Qwen3-ASR",
    "parakeet_ja": "Parakeet 日語",
    "firered_asr2": "FireRedASR2",
    "sensevoice": "SenseVoice",
    "kotoba": "Kotoba",
}
_QWEN_PREFIX = re.compile(r"^(?:language [A-Za-z ]{1,32}<asr_text>|<asr_text>|<\|[a-z]{2,3}\|>)")


class OfflineFileASR:
    def __init__(self, legacy_asr: ASREngine, model_root: str | Path | None = None):
        self.legacy = legacy_asr
        self.root = Path(model_root) if model_root else PROJECT_ROOT / "models" / "asr"
        self._engine = ""
        self._recognizer = None

    def _installed(self, engine: str) -> bool:
        name, paths = _PACKAGES[engine]
        directory = self.root / name
        try:
            return all((directory / path).is_file() and (directory / path).stat().st_size > 0 for path in paths)
        except OSError:
            return False

    def select(self, language: str, mode: str) -> str:
        """Choose one compatible engine for the whole file."""
        status = self.legacy.get_status()
        sensevoice = status["sensevoice_ready"] and (language == "auto" or language in SENSEVOICE_LANGUAGES)
        if mode == "fast" and sensevoice:
            return "sensevoice"
        preferred = {"ja": "parakeet_ja", "zh": "firered_asr2", "yue": "firered_asr2"}.get(language)
        if preferred and self._installed(preferred):
            return preferred
        if (language == "auto" or language in FILE_SPEECH_LANGUAGES) and self._installed("qwen3_asr"):
            return "qwen3_asr"
        if sensevoice:
            return "sensevoice"
        if language == "ja" and status["whisper_ready"] and self.legacy.device == "cpu":
            return "kotoba"
        raise ValueError(f"找不到可辨識{language_name(language, locale='zh')}的本機影音模型")

    def detect_language(self, pcm_16k: np.ndarray) -> str:
        """Use a short first transcript as evidence where the runtime omits audio language."""
        first = pcm_16k[:8 * SAMPLE_RATE]
        engine = self.select("auto", "quality")
        text = self.transcribe_pcm(first, engine=engine, language="auto")
        code = detect_text_language(text)
        return code if code in FILE_SPEECH_LANGUAGES else "auto"

    @staticmethod
    def validate_selection(language: str, engine: str) -> None:
        supported = {
            "qwen3_asr": (*FILE_SPEECH_LANGUAGES, "auto"),
            "parakeet_ja": ("ja",),
            "firered_asr2": ("zh", "yue"),
            "sensevoice": (*SENSEVOICE_LANGUAGES, "auto"),
            "kotoba": ("ja",),
        }
        if language not in supported.get(engine, ()):
            raise ValueError("保存的影音辨識引擎與來源語言不相容")

    def _load(self, engine: str):
        if self._engine == engine and self._recognizer is not None:
            return self._recognizer
        if not self._installed(engine):
            raise FileNotFoundError(f"找不到完整的 {ASR_NAMES[engine]} 模型檔案")
        from sherpa_onnx import OfflineRecognizer

        self._recognizer = None
        self._engine = ""
        directory = self.root / _PACKAGES[engine][0]
        opts = {"num_threads": max(1, min(self.legacy.cpu_threads, 8)), "provider": "cpu"}
        if engine == "qwen3_asr":
            recognizer = OfflineRecognizer.from_qwen3_asr(
                conv_frontend=str(directory / "conv_frontend.onnx"),
                encoder=str(directory / "encoder.int8.onnx"),
                decoder=str(directory / "decoder.int8.onnx"),
                tokenizer=str(directory / "tokenizer"),
                **opts,
            )
        elif engine == "parakeet_ja":
            recognizer = OfflineRecognizer.from_nemo_ctc(
                model=str(directory / "model.int8.onnx"), tokens=str(directory / "tokens.txt"), **opts,
            )
        else:
            recognizer = OfflineRecognizer.from_fire_red_asr(
                encoder=str(directory / "encoder.int8.onnx"),
                decoder=str(directory / "decoder.int8.onnx"),
                tokens=str(directory / "tokens.txt"),
                **opts,
            )
        self._engine = engine
        self._recognizer = recognizer
        return recognizer

    def transcribe_pcm(self, pcm_16k: np.ndarray, *, engine: str, language: str) -> str:
        if engine in ("sensevoice", "kotoba"):
            self._engine = ""
            self._recognizer = None
            return self.legacy.transcribe_pcm(pcm_16k, language=language, beam_size=1 if engine == "sensevoice" else 5)
        if engine not in _PACKAGES:
            raise ValueError(f"不支援的影音辨識引擎：{engine}")
        audio = np.ascontiguousarray(pcm_16k, dtype=np.float32).reshape(-1)
        if not audio.size:
            return ""
        decoder = self._load(engine)
        stream = decoder.create_stream()
        if engine == "qwen3_asr" and language in FILE_SPEECH_LANGUAGES:
            stream.set_option("language", language_name(language))
        stream.accept_waveform(SAMPLE_RATE, audio)
        decoder.decode_stream(stream)
        raw_text = str(stream.result.text or "").strip()
        if engine == "qwen3_asr":
            raw_text = _QWEN_PREFIX.sub("", raw_text)
        text = clean_cjk_spaces(raw_text)
        rms = float(np.sqrt(np.mean(audio * audio)))
        return "" if should_suppress_hallucination(text, rms) else text
