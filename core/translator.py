# -*- coding: utf-8 -*-
"""Unified translation service backed by ProfileRegistry, PromptBuilder, OllamaProvider, and OpenAICompatibleProvider."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from opencc import OpenCC

from core import GLOSSARY_PATH, load_glossary
from core.defaults import INDEX_PROFILE_ID
from core.languages import DEFAULT_TARGET_LANG, detect_text_language, normalize_source_language, normalize_target_language
from core.prompts import (
    _GALTRANSL_DEFAULT_OPTS,
    _GALTRANSL_LOOP_RETRY_OPTS,
    _GENERAL_DEFAULT_OPTS,
    _GENERAL_LOOP_RETRY_OPTS,
    _SAKURA_DEFAULT_OPTS,
    _SAKURA_LOOP_RETRY_OPTS,
    generation_options as _opts_for_style,
    ollama_prompt,
)
from core.job_policy import profile_key
from core.providers import (
    DEFAULT_PROFILES,
    GALTRANSL_SYS,
    GENERAL_SYS,
    ModelSwitchError,
    OllamaProvider,
    OpenAICompatibleProvider,
    ProfileRegistry,
    PromptBuilder,
    ProviderAuthError,
    ProviderClientError,
    ProviderError,
    ProviderProfile,
    ProviderStreamError,
    ProviderTransientError,
    RunawayLoopError,
    SAKURA_SYS,
    SECRETS_PATH,
    normalize_base_url,
    redact_secrets,
)
from core.translation_rules import (
    clean_output as _clean_output,
    convert_to_tw_with_glossary,
    echoes_history as _echoes_history,
    has_runaway_loop as _has_runaway_loop,
    matched_glossary,
    split_long_line as _split_long_line,
)

logger = logging.getLogger(__name__)

# Re-export symbols consumed by callers and tests
__all__ = [
    "SAKURA_SYS",
    "GALTRANSL_SYS",
    "GENERAL_SYS",
    "TranslationResult",
    "LineTranslation",
    "TranslatorBusyError",
    "EndpointMismatchError",
    "ModelSwitchError",
    "TranslatorFatalError",
    "Translator",
    "convert_to_tw_with_glossary",
    "_is_gpu_oom_error",
    "_has_runaway_loop",
    "_clean_output",
    "_echoes_history",
    "_split_long_line",
]

# Strictly GPU VRAM/load failures — never match generic host-memory or CUDA execution bugs.
_GPU_OOM_SPECIFIC_KEYWORDS = (
    "cuda out of memory",
    "cublas_status_alloc_failed",
    "cudamalloc",
    "not enough gpu memory",
    "failed to load model onto gpu",
    "unable to allocate cuda",
    "vram",
)

MAX_TEXT_CHARS = 12000
MAX_TEXT_LINES = 120
MAX_CONTEXT_ITEMS = 24
MAX_CONTEXT_FIELD_CHARS = 2000
FILE_VRAM_LIMIT = 3_000_000_000
DEGRADE_COOLDOWN_SEC = 300.0
VALID_SESSION_MODES = frozenset({"live", "translate", "job"})


def _is_gpu_oom_error(message: str) -> bool:
    low = message.casefold()
    if "host memory" in low or "system memory" in low:
        return False
    if any(k in low for k in _GPU_OOM_SPECIFIC_KEYWORDS):
        return True
    if ("out of memory" in low or "failed to allocate" in low) and ("cuda" in low or "gpu" in low):
        return True
    return False


@dataclass(slots=True)
class TranslationResult:
    zh_tw: str
    zh_raw: str
    ok: bool
    fallback_to_source: bool
    elapsed_ms: float
    error: str | None = None
    truncated: bool = False
    ttft_ms: float | None = None
    provider_id: str | None = None
    used_fallback_provider: bool = False


@dataclass(slots=True)
class LineTranslation:
    ja: str
    zh_tw: str
    zh_raw: str
    ok: bool
    truncated: bool
    error: str | None = None
    provider_id: str | None = None
    used_fallback_provider: bool = False


class TranslatorBusyError(RuntimeError):
    """Raised when another active session occupies the translator (HTTP 409)."""


class EndpointMismatchError(RuntimeError):
    """Raised when client's expected_endpoint_sig disagrees with active profile (HTTP 409)."""


class TranslatorFatalError(RuntimeError):
    """Raised when provider is unreachable, auth fails, model is missing, or VRAM switch fails."""


class FileModelBudgetError(ModelSwitchError):
    """A file job requires a local model that fits in the configured GPU budget."""


def _busy_message(mode: str | None) -> str:
    if mode == "live":
        return "即時字幕進行中，請停止收音後再試"
    if mode == "translate":
        return "文字翻譯進行中，請稍候再試"
    if mode == "job":
        return "檔案翻譯任務進行中，請等待完成或取消後再試"
    return "翻譯引擎忙碌中，請稍候再試"


def _is_fatal_ollama_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.ConnectError, ModelSwitchError, TranslatorFatalError, ProviderAuthError, ProviderClientError)):
        return True
    msg = str(exc).casefold()
    if "ollama http 404" in msg or ("not found" in msg and "model" in msg):
        return True
    return False


class _QualityOutputError(RuntimeError):
    """Internal signal for non-transport output validation errors (empty/multiline/loop)."""

    def __init__(self, message: str, truncated: bool = False) -> None:
        super().__init__(message)
        self.truncated = truncated


class Translator:
    """Single unified TranslationService using ProfileRegistry as the sole source of truth."""

    def __init__(
        self,
        ollama_base_url: str = "http://127.0.0.1:11434",
        live_model: str = "sakura-1.5b:latest",
        quality_model: str = "hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S",
        live_num_ctx: int = 2048,
        live_history_turns: int = 2,
        live_timeout_sec: float = 2.5,
        quality_num_ctx: int = 4096,
        quality_history_turns: int = 6,
        quality_timeout_sec: float = 45.0,
        timeout_sec: float = 15.0,
        opencc_config: str = "s2twp",
        keep_alive: str = "10m",
        glossary_path: str | os.PathLike[str] | None = None,
        profiles: list[dict[str, Any]] | None = None,
        live_profile: str = "local_sakura",
        quality_profile: str = "local_galtransl",
        secrets_path: str | os.PathLike[str] | None = None,
        allow_insecure_local_remote: bool = False,
    ) -> None:
        self.live_history_turns = max(0, int(live_history_turns))
        self.quality_history_turns = max(0, int(quality_history_turns))
        self.timeout_sec = float(timeout_sec)
        self.keep_alive = keep_alive
        self.glossary_path = Path(glossary_path) if glossary_path is not None else GLOSSARY_PATH

        self.registry = ProfileRegistry(
            profiles=profiles,
            live_profile=live_profile,
            quality_profile=quality_profile,
            secrets_path=secrets_path if secrets_path is not None else SECRETS_PATH,
            allow_insecure_local_remote=allow_insecure_local_remote,
            fallback_ollama_base_url=ollama_base_url,
            fallback_live_model=live_model,
            fallback_quality_model=quality_model,
            fallback_live_num_ctx=live_num_ctx,
            fallback_live_timeout_sec=live_timeout_sec,
            fallback_quality_num_ctx=quality_num_ctx,
            fallback_quality_timeout_sec=quality_timeout_sec,
            fallback_timeout_sec=timeout_sec,
        )
        self.secrets_path = self.registry.secrets_path
        self._ollama = OllamaProvider(base_url=self.ollama_base_url, timeout_sec=self.timeout_sec)
        self._remote = OpenAICompatibleProvider(allow_insecure_local_remote=allow_insecure_local_remote)

        self._cc = OpenCC(opencc_config)
        self._cc_t2s = OpenCC("t2s")
        self._infer_lock = asyncio.Lock()

        self._active_model: str | None = None
        self._active_base_url: str | None = None
        self._active_mode: str | None = None
        self._active_provider_id: str | None = None
        self._session_mode: str | None = None
        self._session_token: str | None = None
        self._degraded_models: dict[tuple[str, str], tuple[str, float]] = {}
        self._vram_status: list[dict[str, Any]] = []
        self._vram_updated_at: float = 0.0
        self._last_speed: dict[str, Any] | None = None

        # Local live circuit breaker
        self._cb_open_until: float = 0.0
        self._cb_base_cooldown: float = 30.0
        self._cb_cooldown: float = self._cb_base_cooldown
        self._cb_max_cooldown: float = 120.0
        self._cb_reason: str | None = None
        self._cb_probe_task: asyncio.Task | None = None

        # Remote transient-failure cooldown map
        self._remote_cb: dict[str, tuple[float, str]] = {}
        self._remote_cb_cooldown = 20.0
        self._remote_fallback_active = False

        self._glossary: dict[str, str] = {}
        self._glossary_mtime: float = -1.0
        self._reload_glossary_if_needed()

    # --- Single Source of Truth Read-Only Properties (derived from ProfileRegistry) ---

    @property
    def live_profile_id(self) -> str:
        return self.registry.live_profile_id

    @property
    def quality_profile_id(self) -> str:
        return self.registry.quality_profile_id

    @property
    def ollama_base_url(self) -> str:
        local = self.registry.get_local_fallback_profile("live")
        return (local.base_url if local and local.base_url else "http://127.0.0.1:11434").rstrip("/")

    @property
    def live_model(self) -> str:
        return self.registry.get_profile_for_mode("live").model

    @property
    def quality_model(self) -> str:
        return self.registry.get_profile_for_mode("quality").model

    @property
    def live_num_ctx(self) -> int:
        return self.registry.get_profile_for_mode("live").num_ctx

    @property
    def quality_num_ctx(self) -> int:
        return self.registry.get_profile_for_mode("quality").num_ctx

    @property
    def live_timeout_sec(self) -> float:
        return self.registry.get_profile_for_mode("live").live_timeout_sec

    @property
    def quality_timeout_sec(self) -> float:
        return self.registry.get_profile_for_mode("quality").timeout_sec

    @property
    def _ollama_reachable(self) -> bool | None:
        return self._ollama.reachable

    @_ollama_reachable.setter
    def _ollama_reachable(self, value: bool | None) -> None:
        self._ollama.reachable = value

    # --- CPU Degradation & State Properties ---

    def _degrade_key(self, model: str, base_url: str | None = None) -> tuple[str, str]:
        return (normalize_base_url(base_url or self.ollama_base_url), model)

    def _is_model_degraded(self, model: str, base_url: str | None = None) -> bool:
        key = self._degrade_key(model, base_url)
        entry = self._degraded_models.get(key)
        if entry is None:
            return False
        _reason, ts = entry
        if time.monotonic() - ts >= DEGRADE_COOLDOWN_SEC:
            self._degraded_models.pop(key, None)
            return False
        return True

    def _get_degraded_reason(self, model: str, base_url: str | None = None) -> str | None:
        if not self._is_model_degraded(model, base_url):
            return None
        entry = self._degraded_models.get(self._degrade_key(model, base_url))
        return entry[0] if entry is not None else None

    def _current_tracked_model(self) -> str:
        return self._active_model or self.live_model

    @property
    def degraded_cpu(self) -> bool:
        return self._is_model_degraded(self._current_tracked_model(), self._active_base_url or self.ollama_base_url)

    @property
    def degraded_reason(self) -> str | None:
        return self._get_degraded_reason(self._current_tracked_model(), self._active_base_url or self.ollama_base_url)

    @property
    def live_active(self) -> bool:
        return self._session_mode == "live"

    @property
    def busy_mode(self) -> str | None:
        return self._session_mode

    @property
    def circuit_open(self) -> bool:
        return self._cb_open_until > 0.0

    # --- Owner-token session manager (zero await between check and set) ---

    def acquire_session(self, mode: str) -> str:
        if mode not in VALID_SESSION_MODES:
            raise ValueError(f"不支援的會話模式：{mode}")
        if self._session_mode is not None:
            raise TranslatorBusyError(_busy_message(self._session_mode))
        token = f"{mode}-{uuid.uuid4().hex[:12]}"
        self._session_mode = mode
        self._session_token = token
        return token

    def release_session(self, token: str | None) -> bool:
        if token is not None and token == self._session_token:
            self._session_mode = None
            self._session_token = None
            return True
        return False

    @asynccontextmanager
    async def session(self, mode: str):
        token = self.acquire_session(mode)
        try:
            yield token
        finally:
            self.release_session(token)

    def acquire_live_session(self) -> str:
        return self.acquire_session("live")

    async def release_live_session(self, token: str | None = None) -> None:
        if token is not None and token != self._session_token:
            return
        if token is None and self._session_mode != "live":
            return
        task = self._cb_probe_task
        self._cb_probe_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if token is not None:
            self.release_session(token)
        elif self._session_mode == "live":
            self._session_mode = None
            self._session_token = None

    # --- Circuit Breaker ---

    def _reset_circuit_breaker(self) -> None:
        self._cb_open_until = 0.0
        self._cb_cooldown = self._cb_base_cooldown
        self._cb_reason = None

    def _trip_circuit_breaker(self, reason: str) -> None:
        self._cb_reason = self._redact(reason)[:160]
        self._cb_open_until = time.monotonic() + self._cb_cooldown
        logger.warning("Translator circuit breaker OPEN for %.0fs: %s", self._cb_cooldown, self._cb_reason)

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self.registry.all_known_secrets())

    def _maybe_start_recovery_probe(self) -> None:
        if self._cb_probe_task is not None and not self._cb_probe_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._cb_probe_task = loop.create_task(self._probe_recovery())

    async def _probe_recovery(self) -> None:
        probes = ("こんにちは。", "ありがとう。")
        local_prof = self.registry.get_profile(self._active_provider_id) if self._active_provider_id else None
        if local_prof is None or local_prof.kind != "ollama":
            local_prof = self.registry.get_local_fallback_profile("live")
        if local_prof is None:
            return
        try:
            async with asyncio.timeout(max(6.0, local_prof.live_timeout_sec * 2.5)):
                async with self._infer_lock:
                    await self._ensure_profile_model(local_prof)
                    model_opts: dict[str, Any] = {
                        "num_ctx": local_prof.num_ctx,
                        **_opts_for_style(local_prof.prompt_style, is_live=True, loop_retry=False),
                        "num_predict": 64,
                    }
                    if self._is_model_degraded(local_prof.model, local_prof.base_url):
                        model_opts["num_gpu"] = 0
                    for ja in probes:
                        messages, _ = PromptBuilder.build_messages(
                            local_prof.prompt_style, ja, [], [], 0, 800
                        )
                        raw, _done = await self._ollama.post_chat(
                            {
                                "model": local_prof.model,
                                **ollama_prompt(local_prof.prompt_style, messages),
                                "stream": False,
                                "keep_alive": self.keep_alive,
                                "options": model_opts,
                            },
                            timeout=self.timeout_sec,
                            base_url=local_prof.base_url,
                        )
                        if not raw.strip():
                            raise RuntimeError("Empty probe response")
            self._reset_circuit_breaker()
            await self.refresh_ps()
            logger.info("Translator circuit breaker CLOSED after 2 consecutive recovery probes")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._cb_cooldown = min(self._cb_max_cooldown, self._cb_cooldown * 1.5)
            self._cb_open_until = time.monotonic() + self._cb_cooldown
            self._cb_reason = self._redact(str(exc))[:160]
            logger.warning(
                "Translator recovery probe failed; extending cooldown to %.0fs: %s",
                self._cb_cooldown,
                self._cb_reason,
            )

    # --- Glossary ---

    def _reload_glossary_if_needed(self) -> dict[str, str]:
        try:
            mtime = self.glossary_path.stat().st_mtime if self.glossary_path.is_file() else -1.0
        except OSError:
            mtime = -1.0
        if mtime != self._glossary_mtime:
            self._glossary = load_glossary(self.glossary_path)
            self._glossary_mtime = mtime
        return self._glossary

    @staticmethod
    def _matched_glossary(ja_text: str, glossary: dict[str, str]) -> list[tuple[str, str]]:
        return matched_glossary(ja_text, glossary)

    # --- Ollama VRAM & Transport Delegation (kept patchable for existing tests) ---

    async def refresh_ps_fresh(self, base_url: str | None = None) -> list[dict[str, Any]]:
        models = await self._ollama.refresh_ps_fresh(base_url=base_url)
        self._vram_status = models
        self._vram_updated_at = time.monotonic()
        return models

    async def refresh_ps(self, base_url: str | None = None) -> list[dict[str, Any]]:
        try:
            return await (self.refresh_ps_fresh(base_url=base_url) if base_url else self.refresh_ps_fresh())
        except Exception as exc:
            self._ollama.reachable = False
            logger.debug("Ollama /api/ps check failed: %r", exc)
            return self._vram_status

    async def refresh_ps_if_stale(self, max_age_sec: float = 10.0) -> list[dict[str, Any]]:
        if self._vram_updated_at > 0.0 and (time.monotonic() - self._vram_updated_at) < max_age_sec:
            return self._vram_status
        return await self.refresh_ps()

    async def unload_model(self, model_name: str, base_url: str | None = None) -> bool:
        return await self._ollama.unload_model(model_name, base_url=base_url)

    @staticmethod
    def _model_matches(loaded_name: str | None, target_model: str) -> bool:
        if not loaded_name:
            return False
        ln = loaded_name.casefold()
        tm = target_model.casefold()
        return ln == tm or (":" not in tm and ln == tm + ":latest")

    def _is_managed_model(self, name: str | None, base_url: str | None = None) -> bool:
        return self.registry.is_managed_ollama_model(
            name,
            self._model_matches,
            base_url=base_url or self.ollama_base_url,
        )

    async def _unload_and_confirm(self, model_name: str, timeout: float = 5.0, base_url: str | None = None) -> bool:
        ok = await (self.unload_model(model_name, base_url=base_url) if base_url else self.unload_model(model_name))
        if not ok:
            return False
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            try:
                ps = await (self.refresh_ps_fresh(base_url=base_url) if base_url else self.refresh_ps_fresh())
            except Exception as exc:
                self._ollama.reachable = False
                logger.warning("Failed to confirm unload of %s: %r", model_name, exc)
                return False
            still_loaded = any(m.get("name") and self._model_matches(m["name"], model_name) for m in ps)
            if not still_loaded:
                return True
        return False

    async def _ensure_profile_model(self, prof: ProviderProfile, timeout: float = 5.0) -> dict | None:
        if prof.base_url and prof.base_url.rstrip("/") != self.ollama_base_url:
            return await self._ensure_model(prof.model, timeout=timeout, base_url=prof.base_url)
        return await self._ensure_model(prof.model, timeout=timeout)

    async def _ensure_model(self, target_model: str, timeout: float = 5.0, base_url: str | None = None) -> dict | None:
        try:
            ps = await (self.refresh_ps_fresh(base_url=base_url) if base_url else self.refresh_ps_fresh())
        except Exception as exc:
            self._ollama.reachable = False
            raise ModelSwitchError(f"無法連線 Ollama 確認顯存狀態：{exc}") from exc

        others = [m["name"] for m in ps if m.get("name") and not self._model_matches(m["name"], target_model)]
        other_unmanaged = [name for name in others if not self._is_managed_model(name, base_url=base_url)]
        if other_unmanaged:
            raise ModelSwitchError(
                f"偵測到其他程式的模型正在佔用顯存（{', '.join(other_unmanaged)}），請先釋放後再試"
            )
        for name in others:
            confirmed = await self._unload_and_confirm(name, timeout=timeout, base_url=base_url)
            if not confirmed:
                raise ModelSwitchError(f"舊模型卸載失敗或未在 {timeout:.0f}s 內釋放顯存：{name}")
        return next((m for m in ps if self._model_matches(m.get("name"), target_model)), None)

    async def _stream_chat(
        self,
        payload: dict[str, Any],
        timeout: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        active_gloss: dict[str, str] | None = None,
        source_text: str = "",
        base_url: str | None = None,
        target_lang: str = DEFAULT_TARGET_LANG,
    ) -> tuple[str, str | None, float | None]:
        gloss = active_gloss or {}

        def _transform(buf: str) -> str:
            cleaned_partial, _ = _clean_output(buf, source_text)
            if not cleaned_partial:
                return ""
            return self._render_target(cleaned_partial, target_lang, gloss)

        return await self._ollama.stream_chat(
            payload=payload,
            timeout=timeout,
            base_url=base_url,
            on_partial=on_partial,
            check_loop=(lambda buf: _has_runaway_loop(buf, source_text)) if source_text else None,
            transform_partial=_transform,
            loop_error_factory=RunawayLoopError,
        )

    async def _chat_with_oom_guard(
        self,
        model: str,
        messages: list[dict[str, str]],
        num_ctx: int,
        options_extra: dict[str, Any] | None = None,
        timeout: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        active_gloss: dict[str, str] | None = None,
        source_text: str = "",
        base_url: str | None = None,
        prompt_style: str = "sakura",
        target_lang: str = DEFAULT_TARGET_LANG,
    ) -> tuple[str, str | None, float | None]:
        options: dict[str, Any] = {"num_ctx": num_ctx, **_SAKURA_DEFAULT_OPTS}
        if options_extra:
            options.update(options_extra)
        norm_url = normalize_base_url(base_url or self.ollama_base_url)
        non_default_url = base_url if (base_url and norm_url != self.ollama_base_url) else None
        degraded = self._is_model_degraded(model, base_url=norm_url)
        if degraded:
            options["num_gpu"] = 0

        payload = {
            "model": model,
            **ollama_prompt(prompt_style, messages),
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": options,
        }

        stream_kwargs: dict[str, Any] = {"target_lang": target_lang}
        unload_kwargs: dict[str, Any] = {}
        if non_default_url is not None:
            stream_kwargs["base_url"] = non_default_url
            unload_kwargs["base_url"] = non_default_url

        try:
            raw, done_reason, ttft_ms = await self._stream_chat(
                payload,
                timeout=timeout,
                on_partial=on_partial,
                active_gloss=active_gloss,
                source_text=source_text,
                **stream_kwargs,
            )
            self._ollama.reachable = True
            return raw, done_reason, ttft_ms
        except RunawayLoopError:
            raise
        except Exception as first_exc:
            err_msg = str(first_exc)
            if isinstance(first_exc, httpx.ConnectError):
                self._ollama.reachable = False
            if degraded or not _is_gpu_oom_error(err_msg):
                raise

            logger.warning("GPU OOM error on %s (%s); unloading and retrying once on GPU", model, err_msg)
            unloaded_first = await self._unload_and_confirm(model, timeout=5.0, **unload_kwargs)
            if not unloaded_first:
                raise ModelSwitchError(f"GPU OOM 後首次卸載未確認：{model}") from first_exc
            try:
                raw, done_reason, ttft_ms = await self._stream_chat(
                    payload,
                    timeout=timeout,
                    on_partial=on_partial,
                    active_gloss=active_gloss,
                    source_text=source_text,
                    **stream_kwargs,
                )
                self._ollama.reachable = True
                return raw, done_reason, ttft_ms
            except RunawayLoopError:
                raise
            except Exception as second_exc:
                second_msg = str(second_exc)
                if not _is_gpu_oom_error(second_msg):
                    raise
                logger.error("GPU retry failed on %s (%s); attempting CPU fallback", model, second_msg)
                unloaded = await self._unload_and_confirm(model, timeout=5.0, **unload_kwargs)
                if not unloaded:
                    raise ModelSwitchError(f"GPU OOM 後無法確認卸載模型：{model}") from second_exc
                cpu_payload = {**payload, "options": {**options, "num_gpu": 0}}
                raw, done_reason, ttft_ms = await self._stream_chat(
                    cpu_payload,
                    timeout=timeout,
                    on_partial=on_partial,
                    active_gloss=active_gloss,
                    source_text=source_text,
                    **stream_kwargs,
                )
                if raw.strip():
                    self._degraded_models[self._degrade_key(model, norm_url)] = (
                        f"GPU OOM error: {second_msg[:180]}",
                        time.monotonic(),
                    )
                self._ollama.reachable = True
                return raw, done_reason, ttft_ms

    # --- Provider Management API ---

    def get_profile(self, profile_id: str) -> ProviderProfile | None:
        return self.registry.get_profile(profile_id)

    def get_profile_for_mode(self, mode: str) -> ProviderProfile:
        return self.registry.get_profile_for_mode(mode)

    def resolve_profile(
        self, mode: str, source_lang: str, target_lang: str = DEFAULT_TARGET_LANG, *, for_file: bool = False,
    ) -> ProviderProfile:
        source_lang = normalize_source_language(source_lang)
        target_lang = normalize_target_language(target_lang)
        profile = self.get_profile_for_mode(mode)
        compatible = profile.supports_language(source_lang, target_lang)
        if profile.kind == "openai_compat":
            if compatible:
                return profile
            raise ValueError(f"「{profile.name}」不支援此語言組合，請選擇相容的翻譯模型")
        if compatible and not (for_file and (
            profile.id == "local_galtransl" or profile.prompt_style == "streamrevise"
        )):
            return profile
        local = self.registry.get_profile(INDEX_PROFILE_ID)
        if local is not None and local.kind == "ollama" and local.supports_language(source_lang, target_lang):
            return local
        raise ValueError("此語言組合需要本機 Index-Translate 或相容的翻譯模型")

    def _render_target(self, text: str, target_lang: str, glossary: dict[str, str]) -> str:
        if target_lang == DEFAULT_TARGET_LANG:
            return convert_to_tw_with_glossary(text, glossary, self._cc, self._cc_t2s)
        return text

    def get_providers_public(self) -> dict[str, Any]:
        return self.registry.get_public_view()

    def update_providers(
        self,
        live_profile: str | None = None,
        quality_profile: str | None = None,
        profiles: list[dict[str, Any]] | None = None,
        api_keys: dict[str, str] | None = None,
        clear_api_keys: list[str] | None = None,
        persist_cfg: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if self._session_mode is not None:
            raise TranslatorBusyError("請先停止即時字幕與其他翻譯任務後再修改引擎設定")

        pub = self.registry.update(
            live_profile=live_profile,
            quality_profile=quality_profile,
            profiles=profiles,
            api_keys=api_keys,
            clear_api_keys=clear_api_keys,
            persist_config=(persist_cfg is not None),
            config_target=persist_cfg,
        )
        self._remote_cb.clear()
        self._remote_fallback_active = False
        self._ollama.set_default_base_url(self.ollama_base_url)
        return pub

    async def test_provider(
        self,
        profile_raw: dict[str, Any] | str,
        key_mode: str = "stored",
        override_api_key: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(profile_raw, str):
            prof = self.registry.get_profile(profile_raw.strip())
            if prof is None:
                return {"ok": False, "latency_ms": 0.0, "ttft_ms": None, "sample_output": "", "error": f"找不到引擎：{profile_raw}"}
        else:
            try:
                prof = ProviderProfile.from_dict(
                    profile_raw,
                    allow_empty_url=True,
                    allow_insecure_local_remote=self.registry.allow_insecure_local_remote,
                )
            except Exception as exc:
                return {"ok": False, "latency_ms": 0.0, "ttft_ms": None, "sample_output": "", "error": str(exc)}

        sample_src = "こんにちは。"
        t0 = time.perf_counter()
        try:
            msgs, _ = PromptBuilder.build_messages(prof.prompt_style, sample_src, [], [], 0, 800)
            if prof.kind == "openai_compat":
                if not prof.base_url:
                    return {"ok": False, "latency_ms": 0.0, "ttft_ms": None, "sample_output": "", "error": "尚未填入遠端端點網址"}
                key = self.registry.resolve_test_api_key(prof, key_mode=key_mode, override_api_key=override_api_key)
                raw, done_reason, ttft_ms = await self._remote.stream_chat(
                    base_url=prof.base_url,
                    api_key=key,
                    model=prof.model,
                    messages=msgs,
                    options={"temperature": 0.1, "top_p": 0.6, "num_predict": 64},
                    timeout=min(30.0, prof.timeout_sec),
                    known_secrets=self.registry.all_known_secrets(),
                )
            else:
                if self._session_mode is not None:
                    return {
                        "ok": False,
                        "latency_ms": 0.0,
                        "ttft_ms": None,
                        "sample_output": "",
                        "error": _busy_message(self._session_mode),
                    }
                async with self._infer_lock:
                    if self._session_mode is not None:
                        return {
                            "ok": False,
                            "latency_ms": 0.0,
                            "ttft_ms": None,
                            "sample_output": "",
                            "error": _busy_message(self._session_mode),
                        }
                    await self._ensure_profile_model(prof, timeout=5.0)
                    raw, done_reason, ttft_ms = await self._ollama.stream_chat(
                        payload={
                            "model": prof.model,
                            **ollama_prompt(prof.prompt_style, msgs),
                            "stream": True,
                            "keep_alive": self.keep_alive,
                            "options": {"num_ctx": prof.num_ctx, "temperature": 0.1, "num_predict": 64},
                        },
                        timeout=min(30.0, prof.timeout_sec),
                        base_url=prof.base_url or self.ollama_base_url,
                    )
            cleaned, _ = _clean_output(raw, sample_src)
            if not cleaned:
                raise RuntimeError("模型回傳空字串")
            if done_reason == "length":
                raise RuntimeError("試譯輸出遭截斷")
            zh_tw = convert_to_tw_with_glossary(cleaned, {}, self._cc, self._cc_t2s)
            return {
                "ok": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                "sample_output": zh_tw,
                "error": None,
            }
        except Exception as exc:
            return {
                "ok": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "ttft_ms": None,
                "sample_output": "",
                "error": self._redact(str(exc) or repr(exc)),
            }

    # --- Mode Preparation & Warmup ---

    async def prepare_mode(self, mode: str, *, profile: ProviderProfile | None = None, for_file: bool = False) -> None:
        if mode not in ("quality", "live"):
            raise ValueError(f"不支援的翻譯模式：{mode}（僅支援 quality 或 live）")
        prof = profile or self.get_profile_for_mode(mode)
        if prof.kind == "openai_compat":
            if not prof.base_url:
                raise ValueError(f"引擎「{prof.name}」尚未設定遠端網址，請先在「雲端／模型」填入端點 URL")
            return
        async with self._infer_lock:
            loaded = await self._ensure_profile_model(prof, timeout=5.0)
            if for_file or self._session_mode == "job":
                limit_message = f"「{prof.name}」超過本機顯存上限 3 GB，請選擇雲端模型處理檔案"
                # Disk size and total resident size both include weights that can stay on CPU.
                if (loaded and loaded.get("context_length") == prof.num_ctx
                        and (loaded.get("size_vram") or 0) > FILE_VRAM_LIMIT):
                    await self._unload_and_confirm(prof.model, base_url=prof.base_url)
                    raise FileModelBudgetError(limit_message)
                try:
                    await self._ollama.preload(prof, self.keep_alive)
                except ProviderError as exc:
                    if _is_gpu_oom_error(str(exc)):
                        raise FileModelBudgetError(limit_message) from exc
                    raise
                try:
                    models = await self.refresh_ps_fresh(base_url=prof.base_url)
                except Exception as exc:
                    await self._unload_and_confirm(prof.model, base_url=prof.base_url)
                    raise ModelSwitchError(f"無法確認「{prof.name}」載入後的顯存用量") from exc
                model = next((m for m in models if self._model_matches(m.get("name"), prof.model)), None)
                used = model.get("size_vram") if model else None
                if used is None or used > FILE_VRAM_LIMIT:
                    await self._unload_and_confirm(prof.model, base_url=prof.base_url)
                    if used is None:
                        raise ModelSwitchError(f"無法確認「{prof.name}」載入後的顯存用量")
                    raise FileModelBudgetError(limit_message)

    async def warmup_live(
        self, *, profile: ProviderProfile | None = None, source_lang: str = "ja", target_lang: str = DEFAULT_TARGET_LANG,
    ) -> None:
        target_lang = normalize_target_language(target_lang)
        prof = profile or self.get_profile_for_mode("live")
        if prof.kind == "openai_compat":
            if not prof.base_url:
                raise ValueError(f"引擎「{prof.name}」尚未設定遠端網址，請先在「雲端／模型」填入端點 URL")
            self._remote_cb.pop(prof.id, None)
            self._remote_fallback_active = False
            self._active_model = prof.model
            self._active_provider_id = prof.id
            self._active_mode = "live"
            logger.info("Live translator configured for remote profile: %s (%s)", prof.id, prof.model)
            return

        async with self._infer_lock:
            self._reset_circuit_breaker()
            await self._ensure_profile_model(prof, timeout=5.0)
            sample = "こんにちは。" if source_lang == "ja" else "The meeting starts at eight."
            messages, _ = PromptBuilder.build_messages(
                prof.prompt_style, sample, [], [], 0, 800,
                source_lang="ja" if source_lang == "ja" else "en", target_lang=target_lang,
            )
            self._active_provider_id = prof.id
            try:
                raw, _done, _ttft = await self._chat_with_oom_guard(
                    model=prof.model,
                    messages=messages,
                    num_ctx=prof.num_ctx,
                    options_extra=_opts_for_style(prof.prompt_style, is_live=True, loop_retry=False),
                    timeout=self.timeout_sec,
                    source_text=sample,
                    base_url=prof.base_url,
                    prompt_style=prof.prompt_style,
                    target_lang=target_lang,
                )
                if not raw.strip():
                    raise RuntimeError("預熱回傳空結果")
                self._active_model = prof.model
                self._active_base_url = normalize_base_url(prof.base_url)
                self._active_provider_id = prof.id
                self._active_mode = "live"
            except ModelSwitchError:
                raise
            except Exception as exc:
                logger.warning("Live translator warmup failed: %r", exc)
                self._trip_circuit_breaker(f"即時翻譯預熱失敗: {exc}")
            ps = await self.refresh_ps(base_url=prof.base_url if normalize_base_url(prof.base_url) != self.ollama_base_url else None)
            logger.info("Ollama VRAM status after warmup: %s", ps)

    # --- SINGLE UNIFIED TRANSLATION EXECUTION CORE (zero local/remote duplication) ---

    async def _invoke_provider(
        self,
        prof: ProviderProfile,
        messages: list[dict[str, str]],
        options: dict[str, Any],
        timeout: float,
        source: str,
        active_gloss: dict[str, str],
        on_partial: Callable[[str], None] | None,
        target_lang: str,
    ) -> tuple[str, str | None, float | None]:
        if prof.kind == "openai_compat":
            if not prof.base_url:
                raise ProviderClientError(f"引擎「{prof.name}」尚未設定遠端網址")
            api_key = self.registry.get_bound_api_key(prof)

            def _transform(buf: str) -> str:
                cleaned_p, _ = _clean_output(buf, source)
                return self._render_target(cleaned_p, target_lang, active_gloss) if cleaned_p else ""

            return await self._remote.stream_chat(
                base_url=prof.base_url,
                api_key=api_key,
                model=prof.model,
                messages=messages,
                options=options,
                timeout=timeout,
                on_partial=on_partial,
                check_loop=lambda buf: _has_runaway_loop(buf, source),
                transform_partial=_transform,
                loop_error_factory=RunawayLoopError,
                known_secrets=self.registry.all_known_secrets(),
            )

        # Local Ollama path (single-GPU mutual exclusion via _infer_lock)
        prof_url = normalize_base_url(prof.base_url or self.ollama_base_url)
        async with self._infer_lock:
            if self._active_model and (
                self._active_model != prof.model
                or (self._active_base_url and self._active_base_url != prof_url)
            ):
                await self._ensure_profile_model(prof, timeout=5.0)
            return await self._chat_with_oom_guard(
                model=prof.model,
                messages=messages,
                num_ctx=prof.num_ctx,
                options_extra=options,
                timeout=timeout,
                on_partial=on_partial,
                active_gloss=active_gloss,
                source_text=source,
                base_url=prof.base_url,
                prompt_style=prof.prompt_style,
                target_lang=target_lang,
            )

    async def _execute_provider_translation(
        self,
        prof: ProviderProfile,
        source: str,
        history: list[tuple[str, str]] | deque[tuple[str, str]] | None,
        matched: list[tuple[str, str]],
        max_turns: int,
        char_budget: int,
        is_live: bool,
        deadline_sec: float,
        on_partial: Callable[[str], None] | None = None,
        source_lang: str = "ja",
        target_lang: str = DEFAULT_TARGET_LANG,
        previous_translation: str = "",
        final: bool = True,
    ) -> tuple[str, str, bool, float | None]:
        """Execute ONE translation with shared wall-clock deadline across initial call + single retry."""
        if target_lang != DEFAULT_TARGET_LANG:
            matched = []
        active_gloss = dict(matched)
        prompt_args = {"source_lang": source_lang, "target_lang": target_lang,
                       "previous_translation": previous_translation, "final": final}
        default_opts = _opts_for_style(prof.prompt_style, is_live=is_live, loop_retry=False)
        t_exec = time.perf_counter()
        deadline = time.monotonic() + max(0.5, float(deadline_sec))

        def _remaining() -> float:
            rem = deadline - time.monotonic()
            if rem <= 0.1:
                raise TimeoutError(f"翻譯逾時 ({deadline_sec:.1f}s)")
            return rem

        async with asyncio.timeout(max(0.5, float(deadline_sec))):
            messages, used_hist = PromptBuilder.build_messages(
                prof.prompt_style, source, history, matched, max_turns, char_budget, **prompt_args,
            )
            runaway = False
            cleaned = ""
            suspicious_multiline = False
            done_reason: str | None = None
            ttft_ms: float | None = None

            try:
                raw, done_reason, ttft_ms = await self._invoke_provider(
                    prof=prof,
                    messages=messages,
                    options=default_opts,
                    timeout=_remaining(),
                    source=source,
                    active_gloss=active_gloss,
                    on_partial=on_partial,
                    target_lang=target_lang,
                )
                cleaned, suspicious_multiline = _clean_output(raw, source)
                runaway = _has_runaway_loop(cleaned, source)
            except RunawayLoopError:
                runaway = True

            echoed = bool(not runaway and used_hist and _echoes_history(cleaned, used_hist, current_src=source))
            if suspicious_multiline or echoed or runaway:
                if not final:
                    raise _QualityOutputError("串流片段譯文無法使用")
                logger.debug(
                    "Retrying without history (provider=%s, suspicious=%s, echoed=%s, runaway=%s)",
                    prof.id,
                    suspicious_multiline,
                    echoed,
                    runaway,
                )
                retry_msgs, _ = PromptBuilder.build_messages(
                    prof.prompt_style, source, [], matched, 0, char_budget, **prompt_args,
                )
                retry_opts = _opts_for_style(prof.prompt_style, is_live=is_live, loop_retry=runaway)
                try:
                    raw_retry, done_reason, retry_ttft = await self._invoke_provider(
                        prof=prof,
                        messages=retry_msgs,
                        options=retry_opts,
                        timeout=_remaining(),
                        source=source,
                        active_gloss=active_gloss,
                        on_partial=None,
                        target_lang=target_lang,
                    )
                except RunawayLoopError as loop_exc:
                    raise _QualityOutputError("模型輸出出現重複迴圈，重試後仍異常", truncated=False) from loop_exc
                if ttft_ms is None:
                    ttft_ms = retry_ttft
                cleaned, retry_suspicious = _clean_output(raw_retry, source)
                if retry_suspicious or _has_runaway_loop(cleaned, source):
                    raise _QualityOutputError(
                        "模型輸出異常（多行或重複迴圈）",
                        truncated=(done_reason == "length"),
                    )

            if not cleaned:
                raise _QualityOutputError("模型回傳空譯文", truncated=(done_reason == "length"))

            self._active_model = prof.model
            self._active_base_url = normalize_base_url(prof.base_url)
            self._active_provider_id = prof.id
            self._active_mode = "live" if is_live else "quality"
            zh_tw = self._render_target(cleaned, target_lang, active_gloss)
            elapsed_sec = max(0.02, time.perf_counter() - t_exec)
            chars = len(zh_tw.strip())
            self._last_speed = {
                "chars_per_sec": round(chars / elapsed_sec, 1) if chars > 0 else 0.0,
                "chars": chars,
                "elapsed_ms": round(elapsed_sec * 1000.0, 1),
                "ttft_ms": round(ttft_ms, 1) if ttft_ms is not None else None,
                "provider_name": prof.name,
                "updated_at": time.monotonic(),
            }
            return zh_tw, cleaned, (done_reason == "length"), ttft_ms

    # --- Public Translation Methods ---

    async def translate_live(
        self,
        ja_text: str,
        history: list[tuple[str, str]] | None = None,
        on_partial: Callable[[str], None] | None = None,
        source_lang: str = "ja",
        *,
        target_lang: str = DEFAULT_TARGET_LANG,
        profile: ProviderProfile | None = None,
        previous_translation: str = "",
        final: bool = True,
    ) -> TranslationResult:
        source = ja_text.strip()
        if not source:
            return TranslationResult(zh_tw="", zh_raw="", ok=True, fallback_to_source=False, elapsed_ms=0.0)

        source_lang = normalize_source_language(source_lang, default="ja")
        target_lang = normalize_target_language(target_lang)
        t0 = time.perf_counter()
        prof = profile or self.resolve_profile("live", source_lang, target_lang)
        glossary = self._reload_glossary_if_needed()
        matched = self._matched_glossary(source, glossary)

        if prof.kind == "openai_compat":
            cb_entry = self._remote_cb.get(prof.id)
            if cb_entry is not None and time.monotonic() < cb_entry[0]:
                if prof.fallback_to_local:
                    return await self._fallback_live_to_local(
                        source, history, matched, on_partial, f"遠端冷卻中：{cb_entry[1]}", t0,
                        source_lang=source_lang, target_lang=target_lang,
                    )
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=0.0,
                    error=f"遠端引擎冷卻中：{cb_entry[1]}",
                    provider_id=prof.id,
                    used_fallback_provider=False,
                )
            try:
                zh_tw, cleaned, truncated, ttft_ms = await self._execute_provider_translation(
                    prof=prof,
                    source=source,
                    history=history,
                    matched=matched,
                    max_turns=self.live_history_turns,
                    char_budget=1000,
                    is_live=True,
                    deadline_sec=prof.live_timeout_sec,
                    on_partial=on_partial,
                    source_lang=source_lang,
                    target_lang=target_lang,
                )
                self._remote_cb.pop(prof.id, None)
                self._remote_fallback_active = False
                if truncated:
                    return TranslationResult(
                        zh_tw=source,
                        zh_raw="",
                        ok=False,
                        fallback_to_source=True,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        error="譯文遭長度截斷，已保留原文",
                        truncated=True,
                        ttft_ms=ttft_ms,
                        provider_id=prof.id,
                        used_fallback_provider=False,
                    )
                return TranslationResult(
                    zh_tw=zh_tw,
                    zh_raw=cleaned,
                    ok=True,
                    fallback_to_source=False,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    truncated=False,
                    ttft_ms=ttft_ms,
                    provider_id=prof.id,
                    used_fallback_provider=False,
                )
            except (ProviderAuthError, ProviderClientError, _QualityOutputError) as exc:
                err_msg = self._redact(str(exc) or repr(exc))
                logger.warning("Remote live non-fallback error (%s): %s", prof.id, err_msg)
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    error=err_msg,
                    truncated=bool(getattr(exc, "truncated", False)),
                    provider_id=prof.id,
                    used_fallback_provider=False,
                )
            except (ProviderTransientError, TimeoutError) as exc:
                err_msg = self._redact(str(exc) or repr(exc))
                logger.warning("Remote live transient error (%s): %s", prof.id, err_msg)
                self._remote_cb[prof.id] = (time.monotonic() + self._remote_cb_cooldown, err_msg[:120])
                if prof.fallback_to_local:
                    return await self._fallback_live_to_local(
                        source, history, matched, on_partial, err_msg, t0,
                        source_lang=source_lang, target_lang=target_lang,
                    )
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    error=err_msg,
                    provider_id=prof.id,
                    used_fallback_provider=False,
                )

        return await self._run_local_live(
            prof, source, history, matched, on_partial, t0,
            source_lang=source_lang, target_lang=target_lang, previous_translation=previous_translation, final=final,
        )

    async def _fallback_live_to_local(
        self,
        source: str,
        history: list[tuple[str, str]] | None,
        matched: list[tuple[str, str]],
        on_partial: Callable[[str], None] | None,
        remote_err: str,
        t0: float,
        source_lang: str = "ja",
        target_lang: str = DEFAULT_TARGET_LANG,
    ) -> TranslationResult:
        local_prof = self.registry.get_local_fallback_profile("live", source_lang, target_lang)
        if local_prof is None:
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"遠端引擎暫時無法使用，且本機無支援 {source_lang} 的備援模型：{remote_err}",
                used_fallback_provider=False,
            )
        self._remote_fallback_active = True
        cold_grace = max(local_prof.live_timeout_sec, 12.0) if self._active_model != local_prof.model else None
        res = await self._run_local_live(
            local_prof,
            source,
            history,
            matched,
            on_partial,
            t0,
            timeout_override=cold_grace,
            used_fallback=True,
            source_lang=source_lang,
            target_lang=target_lang,
        )
        if not res.error:
            res.error = f"遠端異常已自動回退本機：{remote_err[:80]}"
        return res

    async def _run_local_live(
        self,
        prof: ProviderProfile,
        source: str,
        history: list[tuple[str, str]] | None,
        matched: list[tuple[str, str]],
        on_partial: Callable[[str], None] | None,
        t0: float,
        timeout_override: float | None = None,
        used_fallback: bool = False,
        source_lang: str = "ja",
        target_lang: str = DEFAULT_TARGET_LANG,
        previous_translation: str = "",
        final: bool = True,
    ) -> TranslationResult:
        eff_timeout = float(timeout_override) if timeout_override is not None else prof.live_timeout_sec
        if not final:
            eff_timeout = min(eff_timeout, 2.0)
        if self._cb_open_until > 0.0:
            if time.monotonic() < self._cb_open_until:
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=0.0,
                    error=f"翻譯冷卻中: {self._cb_reason or 'Ollama unstable'}",
                    provider_id=prof.id,
                    used_fallback_provider=used_fallback,
                )
            self._maybe_start_recovery_probe()
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=0.0,
                error="翻譯恢復探測中",
                provider_id=prof.id,
                used_fallback_provider=used_fallback,
            )

        try:
            zh_tw, cleaned, truncated, ttft_ms = await self._execute_provider_translation(
                prof=prof,
                source=source,
                history=history,
                matched=matched,
                max_turns=self.live_history_turns,
                char_budget=1000,
                is_live=True,
                deadline_sec=eff_timeout,
                on_partial=on_partial,
                source_lang=source_lang,
                target_lang=target_lang,
                previous_translation=previous_translation,
                final=final,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if truncated:
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=elapsed_ms,
                    error="譯文遭長度截斷，已保留原文",
                    truncated=True,
                    ttft_ms=ttft_ms,
                    provider_id=prof.id,
                    used_fallback_provider=used_fallback,
                )
            return TranslationResult(
                zh_tw=zh_tw,
                zh_raw=cleaned,
                ok=True,
                fallback_to_source=False,
                elapsed_ms=elapsed_ms,
                truncated=False,
                ttft_ms=ttft_ms,
                provider_id=prof.id,
                used_fallback_provider=used_fallback,
            )
        except TimeoutError:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            reason = f"即時翻譯逾時 ({eff_timeout:.1f}s)"
            if final:
                self._trip_circuit_breaker(reason)
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=elapsed_ms,
                error=reason,
                provider_id=prof.id,
                used_fallback_provider=used_fallback,
            )
        except _QualityOutputError as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=elapsed_ms,
                error=str(exc),
                truncated=exc.truncated,
                provider_id=prof.id,
                used_fallback_provider=used_fallback,
            )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            err_msg = self._redact(str(exc) or repr(exc))
            logger.warning("Local live translation failed (%.1f ms): %r", elapsed_ms, exc)
            low = err_msg.casefold()
            if final and (
                "http 500" in low
                or "illegal memory access" in low
                or "terminated" in low
                or isinstance(exc, (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout, ProviderStreamError))
            ):
                self._trip_circuit_breaker(err_msg)
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=elapsed_ms,
                error=err_msg,
                provider_id=prof.id,
                used_fallback_provider=used_fallback,
            )

    async def translate_line(
        self,
        src: str,
        mode: str,
        history: deque[tuple[str, str]],
        glossary_snapshot: dict[str, str],
        use_glossary: bool = True,
        source_lang: str = "ja",
        execution_policy: dict | None = None,
        *,
        target_lang: str = DEFAULT_TARGET_LANG,
        profile: ProviderProfile | None = None,
    ) -> LineTranslation:
        """Shared single-line core used by both M2 text translation and M3 file jobs."""
        cleaned_src = src.strip()
        if not cleaned_src:
            return LineTranslation(ja="", zh_tw="", zh_raw="", ok=True, truncated=False)

        legacy = bool(execution_policy and execution_policy.get("version") == 1)
        if not legacy:
            source_lang = normalize_source_language(source_lang, default="ja")
            target_lang = normalize_target_language(target_lang)
        prof = profile or (self.get_profile_for_mode(mode) if legacy else self.resolve_profile(mode, source_lang, target_lang))
        prompt_source = "ja" if legacy else source_lang
        max_turns = self.quality_history_turns if mode == "quality" else self.live_history_turns
        prompt_budget = 1600 if mode == "quality" else 800
        max_line_chars = 500 if mode == "quality" else 250

        try:
            chunks = _split_long_line(cleaned_src, max_line_chars)
        except ValueError as exc:
            return LineTranslation(
                ja=cleaned_src,
                zh_tw=cleaned_src,
                zh_raw="",
                ok=False,
                truncated=False,
                error=str(exc),
                provider_id=prof.id,
            )

        chunk_tw: list[str] = []
        chunk_raw: list[str] = []
        used_provider_id = prof.id
        used_fallback = False

        for chunk in chunks:
            if execution_policy and profile_key(prof, mode) != execution_policy["profile"]:
                raise EndpointMismatchError("Job provider changed")
            matched = self._matched_glossary(chunk, glossary_snapshot) if use_glossary else []
            active_prof = prof
            deadline_sec = max(prof.timeout_sec, 15.0) if (prof.kind == "ollama" and mode == "live") else prof.timeout_sec

            try:
                zh_tw, cleaned, truncated, _ttft = await self._execute_provider_translation(
                    prof=active_prof,
                    source=chunk,
                    history=history,
                    matched=matched,
                    max_turns=max_turns,
                    char_budget=prompt_budget,
                    is_live=(mode == "live"),
                    deadline_sec=deadline_sec,
                    on_partial=None,
                    source_lang=prompt_source,
                    target_lang=target_lang,
                )
            except _QualityOutputError as exc:
                return LineTranslation(
                    ja=cleaned_src,
                    zh_tw=cleaned_src,
                    zh_raw="",
                    ok=False,
                    truncated=exc.truncated,
                    error=str(exc),
                    provider_id=active_prof.id,
                    used_fallback_provider=used_fallback,
                )
            except (ProviderAuthError, ProviderClientError) as exc:
                # Never fallback to local on authentication/config/client errors.
                raise TranslatorFatalError(self._redact(str(exc))) from exc
            except (ProviderTransientError, TimeoutError) as exc:
                err_msg = self._redact(str(exc) or repr(exc))
                if active_prof.kind == "openai_compat" and active_prof.fallback_to_local:
                    if execution_policy is not None:
                        expected = execution_policy["fallback"]
                        local_prof = self.registry.get_profile(expected["id"]) if expected else None
                        if expected and (local_prof is None or profile_key(local_prof, mode) != expected):
                            raise EndpointMismatchError("Job fallback changed")
                    else:
                        local_prof = self.registry.get_local_fallback_profile(mode, source_lang, target_lang)
                    if local_prof is not None:
                        logger.warning(
                            "Remote line translation transient error (%s -> %s fallback): %s",
                            active_prof.id,
                            local_prof.id,
                            err_msg,
                        )
                        try:
                            await self.prepare_mode(
                                mode, profile=local_prof, for_file=execution_policy is not None and not legacy,
                            )
                            zh_tw, cleaned, truncated, _ttft = await self._execute_provider_translation(
                                prof=local_prof,
                                source=chunk,
                                history=history,
                                matched=matched,
                                max_turns=max_turns,
                                char_budget=prompt_budget,
                                is_live=(mode == "live"),
                                deadline_sec=max(local_prof.timeout_sec, 15.0),
                                on_partial=None,
                                source_lang=prompt_source,
                                target_lang=target_lang,
                            )
                            used_provider_id = local_prof.id
                            used_fallback = True
                            self._remote_fallback_active = True
                        except _QualityOutputError as q_exc:
                            return LineTranslation(
                                ja=cleaned_src,
                                zh_tw=cleaned_src,
                                zh_raw="",
                                ok=False,
                                truncated=q_exc.truncated,
                                error=str(q_exc),
                                provider_id=local_prof.id,
                                used_fallback_provider=True,
                            )
                        except FileModelBudgetError:
                            raise
                        except Exception as fb_exc:
                            if _is_fatal_ollama_error(fb_exc):
                                raise TranslatorFatalError(self._redact(str(fb_exc))) from fb_exc
                            return LineTranslation(
                                ja=cleaned_src,
                                zh_tw=cleaned_src,
                                zh_raw="",
                                ok=False,
                                truncated=False,
                                error=self._redact(str(fb_exc) or repr(fb_exc)),
                                provider_id=local_prof.id,
                                used_fallback_provider=True,
                            )
                    else:
                        return LineTranslation(
                            ja=cleaned_src,
                            zh_tw=cleaned_src,
                            zh_raw="",
                            ok=False,
                            truncated=False,
                            error=f"遠端引擎暫時無法使用，且本機無支援 {source_lang} 的備援模型：{err_msg}",
                            provider_id=active_prof.id,
                            used_fallback_provider=False,
                        )
                else:
                    if active_prof.kind == "ollama" and _is_fatal_ollama_error(exc):
                        raise TranslatorFatalError(err_msg) from exc
                    return LineTranslation(
                        ja=cleaned_src,
                        zh_tw=cleaned_src,
                        zh_raw="",
                        ok=False,
                        truncated=False,
                        error=err_msg,
                        provider_id=active_prof.id,
                    )
            except Exception as exc:
                err_msg = self._redact(str(exc) or repr(exc))
                if _is_fatal_ollama_error(exc):
                    raise TranslatorFatalError(err_msg) from exc
                return LineTranslation(
                    ja=cleaned_src,
                    zh_tw=cleaned_src,
                    zh_raw="",
                    ok=False,
                    truncated=False,
                    error=err_msg,
                    provider_id=active_prof.id,
                )

            if truncated:
                return LineTranslation(
                    ja=cleaned_src,
                    zh_tw=cleaned_src,
                    zh_raw="",
                    ok=False,
                    truncated=True,
                    error="譯文遭長度截斷，已保留原文",
                    provider_id=used_provider_id,
                    used_fallback_provider=used_fallback,
                )

            chunk_tw.append(zh_tw)
            chunk_raw.append(cleaned)

        separator = "" if target_lang in ("zh", "zh-TW", "ja", "yue") else " "
        joined_tw = separator.join(chunk_tw)
        joined_raw = separator.join(chunk_raw)
        if joined_raw:
            history.append((cleaned_src, joined_raw))
        return LineTranslation(
            ja=cleaned_src,
            zh_tw=joined_tw,
            zh_raw=joined_raw,
            ok=True,
            truncated=False,
            provider_id=used_provider_id,
            used_fallback_provider=used_fallback,
        )

    async def translate_text(
        self,
        text: str,
        mode: str = "quality",
        context: list[dict[str, Any]] | None = None,
        use_glossary: bool = True,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
        source_lang: str = "ja",
        expected_endpoint_sig: str | None = None,
        *,
        target_lang: str = DEFAULT_TARGET_LANG,
    ) -> dict[str, Any]:
        if mode not in ("quality", "live"):
            raise ValueError(f"不支援的翻譯模式：{mode}（僅支援 quality 或 live）")
        if not isinstance(use_glossary, bool):
            raise ValueError("use_glossary 必須是布林值")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("待翻譯文字不可為空")
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"單次輸入超過 {MAX_TEXT_CHARS} 字元上限")
        source_lang = normalize_source_language(source_lang, default="ja")
        target_lang = normalize_target_language(target_lang)
        detected = await asyncio.to_thread(detect_text_language, text) if source_lang == "auto" else source_lang

        raw_lines = text.splitlines()
        non_empty_count = sum(1 for ln in raw_lines if ln.strip())
        if non_empty_count > MAX_TEXT_LINES:
            raise ValueError(f"單次輸入超過 {MAX_TEXT_LINES} 行上限")

        if context is not None:
            if not isinstance(context, list):
                raise ValueError("context 必須是陣列")
            if len(context) > MAX_CONTEXT_ITEMS:
                raise ValueError(f"context 不可超過 {MAX_CONTEXT_ITEMS} 筆")

        max_turns = self.quality_history_turns if mode == "quality" else self.live_history_turns
        t0 = time.perf_counter()

        async with self.session("translate"):
            active_sig = self.get_profile_for_mode(mode).endpoint_signature()
            if expected_endpoint_sig is not None and expected_endpoint_sig.strip() != active_sig:
                raise EndpointMismatchError("引擎設定已在其他分頁變更，請重新同步後再送出翻譯")
            profile = self.resolve_profile(mode, detected, target_lang)

            glossary_snapshot = dict(self._reload_glossary_if_needed()) if use_glossary else {}
            history: deque[tuple[str, str]] = deque(maxlen=max_turns)
            if context:
                for item in context:
                    if not isinstance(item, dict):
                        continue
                    c_ja = str(item.get("ja", "")).strip()
                    c_zh = str(item.get("zh_raw") or item.get("zh_tw") or item.get("zh") or "").strip()
                    if len(c_ja) > MAX_CONTEXT_FIELD_CHARS or len(c_zh) > MAX_CONTEXT_FIELD_CHARS:
                        raise ValueError(f"context 單筆內容不可超過 {MAX_CONTEXT_FIELD_CHARS} 字元")
                    if c_ja and c_zh:
                        history.append((c_ja, c_zh))

            await self.prepare_mode(mode, profile=profile)

            out_lines: list[dict[str, Any]] = []
            combined_zh: list[str] = []
            any_truncated = False
            failed_lines = 0
            aborted = False
            any_fallback = False
            actual_provider_id = profile.id

            for line_idx, raw_line in enumerate(raw_lines):
                if is_disconnected is not None and await is_disconnected():
                    logger.info("Client disconnected during translate_text; stopping before line %d", line_idx)
                    aborted = True
                    break

                src = raw_line.strip()
                if not src:
                    out_lines.append(
                        {"index": line_idx, "ja": "", "zh_tw": "", "ok": True, "truncated": False, "error": None}
                    )
                    combined_zh.append("")
                    continue

                res = await self.translate_line(
                    src=src,
                    mode=mode,
                    history=history,
                    glossary_snapshot=glossary_snapshot,
                    use_glossary=use_glossary,
                    source_lang=detected,
                    target_lang=target_lang,
                    profile=profile,
                )
                if not res.ok:
                    failed_lines += 1
                if res.truncated:
                    any_truncated = True
                if res.used_fallback_provider:
                    any_fallback = True
                if res.provider_id:
                    actual_provider_id = res.provider_id
                out_lines.append(
                    {
                        "index": line_idx,
                        "ja": res.ja,
                        "zh_tw": res.zh_tw,
                        "ok": res.ok,
                        "truncated": res.truncated,
                        "error": res.error,
                        "provider_id": res.provider_id,
                        "used_fallback_provider": res.used_fallback_provider,
                    }
                )
                combined_zh.append(res.zh_tw)

            active_prof = self.registry.get_profile(actual_provider_id) or self.get_profile_for_mode(mode)
            ps = (
                await self.refresh_ps(
                    base_url=active_prof.base_url
                    if normalize_base_url(active_prof.base_url) != self.ollama_base_url
                    else None
                )
                if active_prof.kind == "ollama"
                else self._vram_status
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            reported_model = active_prof.model
            return {
                "zh_tw": "\n".join(combined_zh),
                "lines": out_lines,
                "truncated": any_truncated,
                "failed_lines": failed_lines,
                "aborted": aborted,
                "model": reported_model,
                "provider_id": active_prof.id,
                "provider_kind": active_prof.kind,
                "provider_name": active_prof.name,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "detected_source_lang": detected,
                "used_fallback_provider": any_fallback,
                "mode": mode,
                "elapsed_ms": round(elapsed_ms, 1),
                "degraded_cpu": (
                    False
                    if active_prof.kind != "ollama"
                    else self._is_model_degraded(reported_model, active_prof.base_url)
                ),
                "degraded_reason": (
                    None
                    if active_prof.kind != "ollama"
                    else self._get_degraded_reason(reported_model, active_prof.base_url)
                ),
                "vram_status": ps,
            }

    def get_speed_telemetry(self) -> dict[str, Any]:
        last = self._last_speed
        if last is None:
            return {
                "chars_per_sec": 0.0,
                "last_chars_per_sec": None,
                "ttft_ms": None,
                "elapsed_ms": None,
                "provider_name": None,
                "age_sec": None,
                "busy_mode": self._session_mode,
                "vram_status": self._vram_status,
            }
        age_sec = round(max(0.0, time.monotonic() - float(last["updated_at"])), 1)
        is_active = age_sec <= 8.0
        return {
            "chars_per_sec": float(last["chars_per_sec"]) if is_active else 0.0,
            "last_chars_per_sec": float(last["chars_per_sec"]),
            "ttft_ms": last.get("ttft_ms"),
            "elapsed_ms": last.get("elapsed_ms"),
            "provider_name": last.get("provider_name"),
            "age_sec": age_sec,
            "busy_mode": self._session_mode,
            "vram_status": self._vram_status,
        }

    def get_status(self) -> dict[str, Any]:
        live_prof = self.get_profile_for_mode("live")
        qual_prof = self.get_profile_for_mode("quality")
        return {
            "ollama_reachable": self._ollama.reachable,
            "ollama_base_url": self.ollama_base_url,
            "active_model": self._active_model,
            "active_provider_id": self._active_provider_id,
            "active_mode": self._active_mode,
            "busy_mode": self._session_mode,
            "live_model": live_prof.model,
            "quality_model": qual_prof.model,
            "live_profile": live_prof.id,
            "quality_profile": qual_prof.id,
            "live_provider_kind": live_prof.kind,
            "quality_provider_kind": qual_prof.kind,
            "live_provider_name": live_prof.name,
            "quality_provider_name": qual_prof.name,
            "live_prompt_style": live_prof.prompt_style,
            "quality_prompt_style": qual_prof.prompt_style,
            "live_endpoint_sig": live_prof.endpoint_signature(),
            "quality_endpoint_sig": qual_prof.endpoint_signature(),
            "remote_fallback_active": self._remote_fallback_active,
            "live_active": self.live_active,
            "live_timeout_sec": live_prof.live_timeout_sec,
            "circuit_open": self.circuit_open,
            "circuit_reason": self._cb_reason,
            "degraded_cpu": self.degraded_cpu,
            "degraded_reason": self.degraded_reason,
            "vram_status": self._vram_status,
            "vram_age_sec": (
                round(max(0.0, time.monotonic() - self._vram_updated_at), 1)
                if self._vram_updated_at > 0.0
                else None
            ),
        }

    async def close(self) -> None:
        if self._cb_probe_task is not None and not self._cb_probe_task.done():
            self._cb_probe_task.cancel()
            try:
                await self._cb_probe_task
            except (asyncio.CancelledError, Exception):
                pass
        await self._ollama.close()
        await self._remote.close()
