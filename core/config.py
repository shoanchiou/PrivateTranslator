"""Load and persist application settings and glossary entries."""
from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .defaults import DEFAULT_CONFIG, DEFAULT_PROFILES, PROJECT_ROOT, make_default_config

logger = logging.getLogger(__name__)
CONFIG_PATH = PROJECT_ROOT / "config.json"
GLOSSARY_PATH = PROJECT_ROOT / "glossary.json"
_CONFIG_LOCK = threading.RLock()

_MODEL_PATHS = {
    "asr": ("model_path", "fallback_model_path", "sensevoice_model_path",
            "sensevoice_tokens_path", "nemotron_model_dir"),
    "vad": ("model_path",),
    "vad_live": ("model_path",),
}


def _parse_object(content: bytes) -> dict[str, Any]:
    data = json.loads(content.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _create_from_example(path: Path) -> None:
    if path.exists():
        return
    content = path.with_suffix(".example.json").read_bytes()
    data = _parse_object(content)
    if path == CONFIG_PATH:
        migrate_config(data, strict=True)
    elif not all(isinstance(v, str) for v in data.values()):
        raise ValueError("Glossary entries must be strings")

    # Publish a fully written file, never replacing a concurrent creator's file.
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(content)
        if os.name == "nt":
            os.rename(tmp.name, path)  # Windows rename fails if the target exists.
        else:
            os.link(tmp.name, path)
    except FileExistsError:
        pass
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def ensure_local_files() -> None:
    """Seed missing files on startup only. Read-only installs can still use defaults."""
    with _CONFIG_LOCK:
        for path in (CONFIG_PATH, GLOSSARY_PATH):
            try:
                _create_from_example(path)
            except (OSError, ValueError) as exc:
                logger.warning("Cannot initialize %s: %s", path.name, exc)


def resolve_model_path(value: str) -> str:
    """Resolve portable model paths relative to the project, regardless of cwd."""
    if not value or Path(value).is_absolute():
        return value
    return str((PROJECT_ROOT / value).resolve())


def _resolve_paths(cfg: dict[str, Any]) -> dict[str, Any]:
    for section, keys in _MODEL_PATHS.items():
        for key in keys:
            value = cfg[section].get(key)
            if isinstance(value, str):
                cfg[section][key] = resolve_model_path(value)
    return cfg


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _legacy_profiles(tr: dict[str, Any]) -> list[dict[str, Any]]:
    profiles = copy.deepcopy(DEFAULT_PROFILES)
    for profile in profiles:
        if profile["id"] not in ("local_sakura", "local_galtransl"):
            continue
        mode = "live" if profile["id"] == "local_sakura" else "quality"
        profile["base_url"] = tr.get("ollama_base_url") or profile["base_url"]
        profile["model"] = tr.get(f"{mode}_model") or profile["model"]
        profile["num_ctx"] = tr.get(f"{mode}_num_ctx", profile["num_ctx"])
        if mode == "live":
            profile["live_timeout_sec"] = tr.get("live_timeout_sec", profile["live_timeout_sec"])
            profile["timeout_sec"] = tr.get("timeout_sec", profile["timeout_sec"])
        else:
            profile["timeout_sec"] = tr.get("quality_timeout_sec", profile["timeout_sec"])
    return profiles


def migrate_config(raw: dict[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Upgrade user values before filling defaults. Keep portable paths for saving."""
    data = copy.deepcopy(raw)

    def invalid(key: str) -> None:
        if strict:
            raise ValueError(f"Cannot update malformed configuration: {key}")
        logger.warning("Invalid configuration for %s, using defaults", key)

    for section in DEFAULT_CONFIG:
        if section in data and not isinstance(data[section], dict):
            invalid(section)
            del data[section]
    tr = data.setdefault("translator", {})
    if "profiles" not in tr:
        tr["profiles"] = _legacy_profiles(tr)
    elif not isinstance(tr["profiles"], list) or any(not isinstance(p, dict) for p in tr["profiles"]):
        invalid("translator.profiles")
        del tr["profiles"]
    data.get("overlay", {}).pop("click_through", None)
    return _deep_merge(DEFAULT_CONFIG, data)


def _read_config(path: Path, *, strict: bool) -> dict[str, Any]:
    try:
        return migrate_config(_parse_object(path.read_bytes()), strict=strict)
    except FileNotFoundError:
        return make_default_config()
    except (OSError, ValueError) as exc:
        if strict:
            raise
        logger.warning("Cannot read %s, using defaults: %s", path.name, exc)
        return make_default_config()


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    return _resolve_paths(_read_config(cfg_path, strict=False))


def save_config(cfg: dict[str, Any], path: str | os.PathLike[str] | None = None) -> None:
    cfg_path = Path(path) if path is not None else CONFIG_PATH
    with _CONFIG_LOCK:
        if isinstance(cfg.get("overlay"), dict) and "click_through" in cfg["overlay"]:
            cfg = copy.deepcopy(cfg)
            del cfg["overlay"]["click_through"]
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
        cfg_path = Path(path) if path is not None else CONFIG_PATH
        cfg = _read_config(cfg_path, strict=True)
        mutator(cfg)
        cfg["overlay"].pop("click_through", None)
        save_config(cfg, cfg_path)
        return _resolve_paths(cfg)


def load_glossary(path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    g_path = Path(path) if path is not None else GLOSSARY_PATH
    if not g_path.is_file():
        return {}
    try:
        raw = _parse_object(g_path.read_bytes())
    except (OSError, ValueError):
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
