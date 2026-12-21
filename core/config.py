"""Load and persist application settings and glossary entries."""
from __future__ import annotations

import copy
import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .defaults import DEFAULT_CONFIG, PROJECT_ROOT, make_default_config

CONFIG_PATH = PROJECT_ROOT / "config.json"
GLOSSARY_PATH = PROJECT_ROOT / "glossary.json"
_CONFIG_LOCK = threading.RLock()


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
        return make_default_config()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(DEFAULT_CONFIG, raw)
    except Exception:
        pass
    return make_default_config()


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
