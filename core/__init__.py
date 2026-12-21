"""Compatibility imports for application settings and glossary helpers."""
from .config import (
    CONFIG_PATH,
    GLOSSARY_PATH,
    PROJECT_ROOT,
    ensure_local_files,
    load_config,
    load_glossary,
    migrate_config,
    resolve_model_path,
    save_config,
    save_glossary,
    update_config,
)
from .defaults import DEFAULT_CONFIG, DEFAULT_PROFILES, make_default_config
