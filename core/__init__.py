# -*- coding: utf-8 -*-
"""PrivateTranslator core package with shared config and glossary helpers."""
from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
GLOSSARY_PATH = PROJECT_ROOT / "glossary.json"
_CONFIG_LOCK = threading.RLock()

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
        "ollama_base_url": "http://127.0.0.1:11434",
        "live_model": "sakura-1.5b:latest",
        "quality_model": "hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S",
        "live_num_ctx": 2048,
        "live_history_turns": 2,
        "live_timeout_sec": 2.5,
        "quality_num_ctx": 4096,
        "quality_history_turns": 6,
        "quality_timeout_sec": 45.0,
        "timeout_sec": 15.0,
        "opencc_config": "s2twp",
        "keep_alive": "10m",
        "allow_insecure_local_remote": False,
        "live_profile": "local_sakura",
        "quality_profile": "local_galtransl",
        "profiles": [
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
        ],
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


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    if not cfg_path.is_file():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(DEFAULT_CONFIG, raw)
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg: dict[str, Any], path: str | os.PathLike[str] | None = None) -> None:
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    with _CONFIG_LOCK:
        tmp_path = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_text(
                json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, cfg_path)
        except BaseException:
            try:
                if tmp_path.is_file():
                    tmp_path.unlink()
            except OSError:
                pass
            raise


def update_config(
    mutator: Callable[[dict[str, Any]], None],
    path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Read-modify-write config.json atomically under a single process-wide lock."""
    with _CONFIG_LOCK:
        cfg = load_config(path)
        mutator(cfg)
        save_config(cfg, path)
        return cfg


def load_glossary(path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    g_path = Path(path) if path is not None else GLOSSARY_PATH
    if not g_path.is_file():
        return {}
    try:
        raw = json.loads(g_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str):
            ks = k.strip()
            vs = v.strip()
            if ks and vs:
                result[ks] = vs
    return result


def save_glossary(glossary: dict[str, str], path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    g_path = Path(path) if path is not None else GLOSSARY_PATH
    cleaned: dict[str, str] = {}
    for k, v in glossary.items():
        if isinstance(k, str) and isinstance(v, str):
            ks = k.strip()
            vs = v.strip()
            if ks and vs:
                cleaned[ks] = vs
    tmp_path = g_path.with_suffix(g_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, g_path)
    return cleaned
