"""Immutable translation inputs for persisted jobs. No API keys or provider payloads."""
from __future__ import annotations

import json
import re

from core import config
from core.job_files import atomic_write, canonical, digest
from core.job_models import JobError
from core.languages import DEFAULT_TARGET_LANG, normalize_source_language, normalize_target_language
from core.prompts import (
    GALTRANSL_SYS, GENERAL_SYS, INDEX_INSTRUCTION, SAKURA_SYS, STREAMREVISE_INSTRUCTION, generation_options,
)


def glossary(enabled):
    if not enabled:
        return {}
    try:
        raw = json.loads(config.GLOSSARY_PATH.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict) or not all(isinstance(v, str) for v in raw.values()):
            raise ValueError
        return {k.strip(): v.strip() for k, v in raw.items() if k.strip() and v.strip()}
    except (ValueError, OSError) as exc:
        raise JobError("INVALID_GLOSSARY", "術語表遺失或內容損毀") from exc


def profile_key(profile, mode):
    if not profile.base_url:
        raise JobError("ENDPOINT_MISMATCH")
    style = profile.prompt_style
    return {
        "id": profile.id, "kind": profile.kind, "endpoint": profile.endpoint_signature(),
        "model": profile.model, "style": style, "num_ctx": profile.num_ctx,
        "system": digest({
            "sakura": SAKURA_SYS, "general": GENERAL_SYS, "galtransl": GALTRANSL_SYS,
            "index_translate": INDEX_INSTRUCTION, "streamrevise": STREAMREVISE_INSTRUCTION,
        }[style].encode()),
        "options": [generation_options(style, mode == "live", retry) for retry in (False, True)],
    }


def new_policy_version(profile, language, target_lang):
    if language is not None or target_lang is not None or profile.prompt_style in ("index_translate", "streamrevise"):
        return 2
    return 1


def make_policy(cfg, translator, job, language=None, target_lang=None, *, version=None):
    if version is None:
        version = new_policy_version(translator.get_profile_for_mode(job.mode), language, target_lang)
    if version == 1:
        profile = translator.get_profile_for_mode(job.mode)
        default_lang = "auto" if profile.prompt_style == "general" else "ja"
        if job.kind == "media":
            default_lang = str(cfg.get("asr", {}).get("language", "ja")).lower()
            if language and language != default_lang:
                raise JobError("CONFIG_MISMATCH")
        lang = language or default_lang
        target_lang = DEFAULT_TARGET_LANG
        if not re.fullmatch(r"[a-z]{2,8}(?:-[a-z0-9]{2,8})?", lang) or not profile.supports_language(lang):
            raise JobError("INVALID_ARGUMENT", "來源語言與引擎不相容", 400)
    elif version == 2:
        lang = normalize_source_language(language)
        target_lang = normalize_target_language(target_lang)
        profile = translator.resolve_profile(job.mode, lang, target_lang, for_file=True)
    else:
        raise JobError("CHECKPOINT_INVALID")
    tr_cfg = cfg.get("translator", {})
    fallback = None
    if profile.kind == "openai_compat" and profile.fallback_to_local:
        local = translator.registry.get_local_fallback_profile(
            job.mode, lang, target_lang, for_file=version == 2, legacy=version == 1,
        )
        if local:
            fallback = profile_key(local, job.mode)
    return {
        "version": version, "source_lang": lang, "target_lang": target_lang,
        "mode": job.mode, "asr_mode": job.asr_mode, "encoding": job.encoding,
        "profile": profile_key(profile, job.mode), "fallback": fallback,
        "history_turns": int(tr_cfg.get(job.mode + "_history_turns", 6 if job.mode == "quality" else 2)),
        "opencc": tr_cfg.get("opencc_config", "s2twp"),
        "asr": digest(canonical([cfg.get("asr"), cfg.get("vad")])) if job.kind == "media" else None,
    }


def check_policy(cfg, translator, job):
    if digest(canonical(job.policy)) != job.contract_sha256:
        raise JobError("CHECKPOINT_INVALID")
    if translator.get_profile_for_mode(job.mode).endpoint_signature() != job.expected_endpoint_sig:
        raise JobError("ENDPOINT_MISMATCH", "原任務的模型端點已變更")
    try:
        current = make_policy(
            cfg, translator, job, job.policy["source_lang"], job.policy["target_lang"], version=job.policy["version"],
        )
    except ValueError as exc:
        raise JobError("CONFIG_MISMATCH", str(exc)) from exc
    if job.document_sha256:
        current["asr"] = job.policy["asr"]
    current["glossary"] = job.policy["glossary"]
    if current != job.policy:
        raise JobError("CONFIG_MISMATCH", "原任務模型或翻譯設定已變更")


def snapshot(store, job):
    data = canonical(glossary(job.use_glossary))
    atomic_write(store.job_path(job.id, "glossary.json"), data)
    return digest(data)


def read_snapshot(store, job):
    data = store.job_path(job.id, "glossary.json").read_bytes()
    if digest(data) != job.policy["glossary"]:
        raise JobError("CHECKPOINT_INVALID")
    return json.loads(data)
