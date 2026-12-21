"""Compatibility imports for application settings and glossary helpers."""
from .config import (
    CONFIG_PATH,
    GLOSSARY_PATH,
    PROJECT_ROOT,
    load_config,
    load_glossary,
    save_config,
    save_glossary,
    update_config,
)
from .defaults import DEFAULT_CONFIG, DEFAULT_PROFILES, make_default_config
