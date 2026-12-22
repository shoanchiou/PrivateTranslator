"""Built-in settings shared by the configuration loader and providers."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent

INDEX_PROFILE_ID = "local_index_translate"
STREAMREVISE_PROFILE_ID = "local_streamrevise"
MULTILINGUAL_LOCAL_PROFILES = [
    {
        "id": profile_id,
        "name": name,
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": model,
        "prompt_style": style,
        "timeout_sec": 30.0,
        "live_timeout_sec": 8.0,
        "num_ctx": 2048,
        "fallback_to_local": False,
        "builtin": True,
    }
    for profile_id, name, model, style in (
        (INDEX_PROFILE_ID, "Index-Translate-2B", "privatetranslator/index-translate-2b:q4_k_m", "index_translate"),
        (STREAMREVISE_PROFILE_ID, "Hy-MT3 StreamRevise", "privatetranslator/hy-mt3-streamrevise:q4_k_m", "streamrevise"),
    )
]

DEFAULT_PROFILES: list[dict[str, Any]] = [
    {
        "id": "local_sakura",
        "name": "Sakura-1.5B",
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "sakura-1.5b:latest",
        "prompt_style": "sakura",
        "timeout_sec": 15.0,
        "live_timeout_sec": 2.5,
        "num_ctx": 2048,
        "fallback_to_local": False,
        "builtin": True,
    },
    {
        "id": "local_galtransl",
        "name": "GalTransl-v4-4B",
        "kind": "ollama",
        "base_url": "http://127.0.0.1:11434",
        "model": "hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S",
        "prompt_style": "galtransl",
        "timeout_sec": 45.0,
        "live_timeout_sec": 15.0,
        "num_ctx": 4096,
        "fallback_to_local": False,
        "builtin": True,
    },
    *MULTILINGUAL_LOCAL_PROFILES,
    {
        "id": "modal_remote",
        "name": "Sakura-14B",
        "kind": "openai_compat",
        "base_url": "",
        "model": "sakura-14b",
        "prompt_style": "sakura",
        "timeout_sec": 90.0,
        "live_timeout_sec": 6.0,
        "num_ctx": 4096,
        "fallback_to_local": True,
        "builtin": True,
    },
    {
        "id": "custom_remote",
        "name": "自訂遠端模型",
        "kind": "openai_compat",
        "base_url": "",
        "model": "sakura-14b",
        "prompt_style": "general",
        "timeout_sec": 60.0,
        "live_timeout_sec": 5.0,
        "num_ctx": 4096,
        "fallback_to_local": True,
        "builtin": True,
    },
]

_LIVE = next(p for p in DEFAULT_PROFILES if p["id"] == "local_sakura")
_QUALITY = next(p for p in DEFAULT_PROFILES if p["id"] == "local_galtransl")

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {
        "host": "127.0.0.1",
        "port": 18765,
    },
    "asr": {
        "model_path": str(PROJECT_ROOT / "models" / "whisper" / "kotoba"),
        "sensevoice_model_path": str(PROJECT_ROOT / "models" / "sensevoice" / "model.int8.onnx"),
        "sensevoice_tokens_path": str(PROJECT_ROOT / "models" / "sensevoice" / "tokens.txt"),
        "sensevoice_use_itn": True,
        "live_asr_engine": "sensevoice",
        "nemotron_model_dir": str(PROJECT_ROOT / "models" / "nemotron-3.5-160ms-int8"),
        "language": "ja",
        "device": "cpu",
        "compute_type": "int8",
        "cpu_threads": 8,
        "beam_size_live": 1,
        "beam_size_quality": 5,
    },
    "vad_live": {
        "model_path": str(PROJECT_ROOT / "models" / "silero_vad.onnx"),
        "threshold": 0.30,
        "end_threshold": 0.20,
        "min_silence_ms": 350,
        "soft_split_ms": 6000,
        "pre_pad_ms": 224,
        "post_pad_ms": 160,
        "min_speech_ms": 160,
        "max_segment_ms": 8000,
        "queue_maxsize": 6,
    },
    "vad": {
        "model_path": str(PROJECT_ROOT / "models" / "silero_vad.onnx"),
        "threshold": 0.30,
        "min_silence_ms": 500,
        "pre_pad_ms": 300,
        "post_pad_ms": 200,
        "min_speech_ms": 160,
        "max_segment_ms": 8000,
        "queue_maxsize": 6,
    },
    "translator": {
        "ollama_base_url": _LIVE["base_url"],
        "live_model": _LIVE["model"],
        "quality_model": _QUALITY["model"],
        "live_num_ctx": _LIVE["num_ctx"],
        "live_history_turns": 2,
        "live_timeout_sec": _LIVE["live_timeout_sec"],
        "quality_num_ctx": _QUALITY["num_ctx"],
        "quality_history_turns": 6,
        "quality_timeout_sec": _QUALITY["timeout_sec"],
        "timeout_sec": _LIVE["timeout_sec"],
        "opencc_config": "s2twp",
        "keep_alive": "10m",
        "allow_insecure_local_remote": False,
        "live_profile": _LIVE["id"],
        "quality_profile": _QUALITY["id"],
        "profiles": copy.deepcopy(DEFAULT_PROFILES),
    },
    "overlay": {
        "font_size": 24,
        "opacity": 0.86,
        "show_original": True,
        "original_first": True,
        "style": "card",
        "max_lines": 8,
        "font_family": "Microsoft JhengHei UI",
        "theme": "yellow_white",
        "auto_hide_toolbar": True,
        "pinned_toolbar": False,
        "width": 920,
        "height": 220,
        "x": None,
        "y": None,
    },
}


def make_default_config() -> dict[str, Any]:
    """Return an independent configuration, including all nested profiles."""
    return copy.deepcopy(DEFAULT_CONFIG)
