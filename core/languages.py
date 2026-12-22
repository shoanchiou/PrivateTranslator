"""Language codes and on-device detection shared by text, file, and live translation."""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

DEFAULT_TARGET_LANG = "zh-TW"

_NAMES = {
    "zh-TW": ("繁體中文（台灣）", "Traditional Chinese (Taiwan)"),
    "zh": ("中文", "Chinese"),
    "en": ("英語", "English"),
    "ja": ("日語", "Japanese"),
    "ko": ("韓語", "Korean"),
    "yue": ("粵語", "Cantonese"),
    "es": ("西班牙語", "Spanish"),
    "fr": ("法語", "French"),
    "de": ("德語", "German"),
    "pt": ("葡萄牙語", "Portuguese"),
    "it": ("義大利語", "Italian"),
    "ru": ("俄語", "Russian"),
    "vi": ("越南語", "Vietnamese"),
    "th": ("泰語", "Thai"),
    "id": ("印尼語", "Indonesian"),
    "ms": ("馬來語", "Malay"),
    "fil": ("菲律賓語", "Filipino"),
    "ar": ("阿拉伯語", "Arabic"),
    "hi": ("印地語", "Hindi"),
    "tr": ("土耳其語", "Turkish"),
    "nl": ("荷蘭語", "Dutch"),
    "sv": ("瑞典語", "Swedish"),
    "da": ("丹麥語", "Danish"),
    "fi": ("芬蘭語", "Finnish"),
    "pl": ("波蘭語", "Polish"),
    "cs": ("捷克語", "Czech"),
    "fa": ("波斯語", "Persian"),
    "el": ("希臘語", "Greek"),
    "hu": ("匈牙利語", "Hungarian"),
    "mk": ("馬其頓語", "Macedonian"),
    "ro": ("羅馬尼亞語", "Romanian"),
    "uk": ("烏克蘭語", "Ukrainian"),
    "nb": ("挪威語（書面語）", "Norwegian Bokmål"),
    "bg": ("保加利亞語", "Bulgarian"),
    "hr": ("克羅埃西亞語", "Croatian"),
}
FILE_SPEECH_LANGUAGES = (
    "zh", "en", "ja", "ko", "yue", "es", "fr", "de", "pt", "it", "ru", "vi",
    "th", "id", "ms", "fil", "ar", "hi", "tr", "nl", "sv", "da", "fi", "pl",
    "cs", "fa", "el", "hu", "mk", "ro",
)
SENSEVOICE_LANGUAGES = ("zh", "en", "ja", "ko", "yue")
NEMOTRON_LANGUAGES = (
    "zh", "en", "ja", "ko", "es", "fr", "de", "pt", "it", "ru", "vi", "ar", "hi",
    "tr", "nl", "sv", "da", "fi", "pl", "cs", "uk", "nb", "bg", "hr",
)

_CODE = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*")
_ALIASES = {"jp": "ja", "tl": "fil", "cmn": "zh", "no": "nb"}
_TRADITIONAL = {"zh-tw", "zh-hant", "zh-hant-tw", "zh-hk", "zh-hant-hk"}
_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa]")
_HANGUL = re.compile(r"[\uac00-\ud7a3]")


def _normalize(value: str | None, default: str, *, source: bool) -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError("語言代碼必須是字串")
    code = value.strip().lower().replace("_", "-")
    if source and code == "auto":
        return code
    if not _CODE.fullmatch(code):
        raise ValueError("不支援的語言代碼")
    if not source and code in _TRADITIONAL:
        return DEFAULT_TARGET_LANG
    base = code.split("-", 1)[0]
    base = _ALIASES.get(base, base)
    if base not in _NAMES:
        raise ValueError(f"不支援的語言代碼：{code}")
    return base


def normalize_source_language(value: str | None, *, default: str = "auto") -> str:
    return _normalize(value, default, source=True)


def normalize_target_language(value: str | None) -> str:
    return _normalize(value, DEFAULT_TARGET_LANG, source=False)


def language_name(code: str, *, locale: str = "en") -> str:
    if code == "auto":
        return "自動偵測" if locale == "zh" else "Auto"
    names = _NAMES.get(code)
    return names[0 if locale == "zh" else 1] if names else code


def language_options() -> dict:
    return {
        "choices": [{"code": code, "label": names[0]} for code, names in _NAMES.items()],
        "media": FILE_SPEECH_LANGUAGES,
        "live": {"sensevoice": SENSEVOICE_LANGUAGES, "nemotron": NEMOTRON_LANGUAGES},
    }


@lru_cache(maxsize=1)
def _detector():
    from py3langid.langid import MODEL_FILE, LanguageIdentifier

    return LanguageIdentifier.from_pickled_model(MODEL_FILE, norm_probs=True)


def detect_text_language(text: str) -> str:
    """Estimate the language of a bounded sample and leave uncertain input on auto."""
    sample = unicodedata.normalize("NFKC", text[:4096]).strip()
    if sum(char.isalpha() for char in sample) < 8:
        if len(_KANA.findall(sample)) >= 2 and not _HANGUL.search(sample):
            return "ja"
        if len(_HANGUL.findall(sample)) >= 2 and not _KANA.search(sample):
            return "ko"
        return "auto"
    code, confidence = _detector().classify(sample)
    code = _ALIASES.get(code, code)
    return code if confidence >= 0.8 and code in _NAMES else "auto"
