# -*- coding: utf-8 -*-
"""Unified translation service backed by ProfileRegistry, PromptBuilder, OllamaProvider, and OpenAICompatibleProvider."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from opencc import OpenCC

from core import GLOSSARY_PATH, load_glossary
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

_LEADING_LABEL_RE = re.compile(r"^(?:译文|譯文|翻译|翻譯|中文|翻译结果|翻譯結果)\s*[:：]\s*")
_WRAP_QUOTES = (
    ('"', '"'),
    ("“", "”"),
    ("「", "」"),
    ("『", "』"),
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？…!?])")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[、，；,;])\s*|\s+")
_RUNAWAY_CHAR_RE = re.compile(r"([^\s…。.!！?？~〜ー―\-])\1{9,}")
_RUNAWAY_UNIT_RE = re.compile(r"([^\s…。.!！?？~〜ー―\-]{1,16}?)\1{4,}")
_COMPACT_WS_RE = re.compile(r"\s+")

_SAKURA_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.6,
    "repeat_penalty": 1.12,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_SAKURA_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.20,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_GALTRANSL_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.8,
    "repeat_penalty": 1.05,
    "num_predict": 768,
}
_GALTRANSL_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.18,
    "repeat_last_n": 64,
    "num_predict": 768,
}
_GENERAL_DEFAULT_OPTS: dict[str, Any] = {
    "temperature": 0.1,
    "top_p": 0.8,
    "repeat_penalty": 1.05,
    "num_predict": 768,
}
_GENERAL_LOOP_RETRY_OPTS: dict[str, Any] = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.18,
    "num_predict": 768,
}

MAX_TEXT_CHARS = 12000
MAX_TEXT_LINES = 120
MAX_CONTEXT_ITEMS = 24
MAX_CONTEXT_FIELD_CHARS = 2000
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


def _clean_output(text: str, source_text: str) -> tuple[str, bool]:
    """Return (cleaned_text, suspicious_multiline)."""
    out = text.strip()
    out = _LEADING_LABEL_RE.sub("", out).strip()
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    suspicious_multiline = len(lines) > 1 and ("\n" not in source_text.strip())
    if lines:
        out = lines[0] if len(lines) == 1 else out
    src = source_text.strip()
    for left, right in _WRAP_QUOTES:
        if (
            len(out) >= 2
            and out.startswith(left)
            and out.endswith(right)
            and not (src.startswith(left) and src.endswith(right))
        ):
            out = out[len(left) : -len(right)].strip()
    return out, suspicious_multiline


def _has_runaway_loop(output_text: str, source_text: str) -> bool:
    """Detect pathological token/phrase repetition loops without suppressing legitimate dialogue."""
    compact = _COMPACT_WS_RE.sub("", output_text or "")
    if len(compact) < 10:
        return False
    src_compact = _COMPACT_WS_RE.sub("", source_text or "")

    for m in _RUNAWAY_CHAR_RE.finditer(compact):
        ch = m.group(1)
        if src_compact.count(ch) < 8:
            return True

    for m in _RUNAWAY_UNIT_RE.finditer(compact):
        unit = m.group(1)
        if src_compact.count(unit) < 4:
            return True

    if len(compact) >= max(48, len(src_compact) * 4):
        bigrams = [compact[i : i + 2] for i in range(len(compact) - 1)]
        if bigrams and (len(set(bigrams)) / len(bigrams)) < 0.35:
            return True

    return False


def _echoes_history(
    output_text: str,
    history: list[tuple[str, str]] | None,
    current_src: str = "",
) -> bool:
    if not history or not output_text:
        return False
    out_clean = output_text.strip()
    cur_src_clean = current_src.strip()
    for src, dst in history:
        src_clean = (src or "").strip()
        dst_clean = (dst or "").strip()
        if (dst_clean and len(dst_clean) >= 4 and dst_clean in out_clean) or (
            src_clean and len(src_clean) >= 4 and src_clean in out_clean
        ):
            return True
        if dst_clean and out_clean == dst_clean and cur_src_clean != src_clean:
            return True
    return False


def _split_long_line(text: str, max_chars: int) -> list[str]:
    """Split an overly long single line on natural sentence/clause boundaries."""
    src = text.strip()
    if not src:
        return []
    if len(src) <= max_chars:
        return [src]

    hard_limit = max_chars * 2
    sentences = [s for s in _SENTENCE_SPLIT_RE.split(src) if s]
    parts: list[str] = []
    for sent in sentences:
        if len(sent) <= max_chars:
            parts.append(sent)
            continue
        clauses = [c for c in _CLAUSE_SPLIT_RE.split(sent) if c]
        for clause in clauses:
            if len(clause) > hard_limit:
                raise ValueError("單行文字過長且無自然斷句點，無法安全切分翻譯")
            parts.append(clause)

    chunks: list[str] = []
    current = ""
    for part in parts:
        if not current:
            current = part
        elif len(current) + len(part) <= max_chars:
            current += part
        else:
            chunks.append(current)
            current = part
    if current:
        chunks.append(current)

    for chunk in chunks:
        if len(chunk) > hard_limit:
            raise ValueError("單行文字過長且無自然斷句點，無法安全切分翻譯")
    return chunks


def convert_to_tw_with_glossary(
    text: str,
    glossary: dict[str, str],
    cc: OpenCC,
    cc_t2s: OpenCC | None = None,
) -> str:
    """Protect glossary targets deterministically without placeholder tokens or PUA collisions."""
    if not text:
        return ""
    raw_targets = sorted(
        {v.strip() for v in glossary.values() if isinstance(v, str) and v.strip()},
        key=lambda s: (-len(s), s),
    )
    if not raw_targets:
        return cc.convert(text)

    alias_to_target: dict[str, str] = {t: t for t in raw_targets}
    if cc_t2s is not None:
        simp_groups: dict[str, set[str]] = defaultdict(set)
        for target in raw_targets:
            simp = cc_t2s.convert(target).strip()
            if simp:
                simp_groups[simp].add(target)
        for simp, targets in sorted(simp_groups.items(), key=lambda kv: (-len(kv[0]), kv[0])):
            if simp not in alias_to_target and len(targets) == 1:
                alias_to_target[simp] = next(iter(targets))

    keys = sorted(alias_to_target.keys(), key=lambda s: (-len(s), s))
    occupied = [False] * len(text)
    spans: list[tuple[int, int, str]] = []
    for key in keys:
        start = 0
        klen = len(key)
        canonical = alias_to_target[key]
        while True:
            idx = text.find(key, start)
            if idx == -1:
                break
            end = idx + klen
            if not any(occupied[idx:end]):
                for pos in range(idx, end):
                    occupied[pos] = True
                spans.append((idx, end, canonical))
            start = idx + 1

    if not spans:
        return cc.convert(text)

    spans.sort(key=lambda item: item[0])
    out: list[str] = []
    cursor = 0
    for s, e, val in spans:
        if s > cursor:
            out.append(cc.convert(text[cursor:s]))
        out.append(val)
        cursor = e
    if cursor < len(text):
        out.append(cc.convert(text[cursor:]))
    return "".join(out)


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


def _busy_message(mode: str | None) -> str:
    if mode == "live":
        return "即時字幕進行中，請停止收音後再試"
    if mode == "translate":
        return "文字翻譯進行中，請稍候再試"
    if mode == "job":
        return "檔案翻譯任務進行中，請等待完成或取消後再試"
    return "翻譯引擎忙碌中，請稍候再試"


def _opts_for_style(style: str, is_live: bool, loop_retry: bool) -> dict[str, Any]:
    if style == "galtransl":
        base = dict(_GALTRANSL_LOOP_RETRY_OPTS if loop_retry else _GALTRANSL_DEFAULT_OPTS)
        if is_live:
            base["num_predict"] = min(base["num_predict"], 256)
        return base
    if style == "general":
        base = dict(_GENERAL_LOOP_RETRY_OPTS if loop_retry else _GENERAL_DEFAULT_OPTS)
        if is_live:
            base["num_predict"] = min(base["num_predict"], 256)
        return base
    return dict(_SAKURA_LOOP_RETRY_OPTS if loop_retry else _SAKURA_DEFAULT_OPTS)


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
        local_prof = self.registry.get_local_fallback_profile("live")
        if local_prof is None:
            return
        try:
            async with asyncio.timeout(max(6.0, local_prof.live_timeout_sec * 2.5)):
                async with self._infer_lock:
                    model_opts: dict[str, Any] = {
                        "num_ctx": local_prof.num_ctx,
                        **_SAKURA_DEFAULT_OPTS,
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
                                "messages": messages,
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
        occupied = [False] * len(ja_text)
        matched: list[tuple[str, str]] = []
        for src in sorted(glossary.keys(), key=lambda s: (-len(s), s)):
            found_any = False
            start = 0
            slen = len(src)
            while True:
                idx = ja_text.find(src, start)
                if idx == -1:
                    break
                end = idx + slen
                if not any(occupied[idx:end]):
                    for pos in range(idx, end):
                        occupied[pos] = True
                    found_any = True
                start = idx + 1
            if found_any:
                matched.append((src, glossary[src]))
        return matched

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

    async def _ensure_profile_model(self, prof: ProviderProfile, timeout: float = 5.0) -> None:
        if prof.base_url and prof.base_url.rstrip("/") != self.ollama_base_url:
            await self._ensure_model(prof.model, timeout=timeout, base_url=prof.base_url)
        else:
            await self._ensure_model(prof.model, timeout=timeout)

    async def _ensure_model(self, target_model: str, timeout: float = 5.0, base_url: str | None = None) -> None:
        try:
            ps = await (self.refresh_ps_fresh(base_url=base_url) if base_url else self.refresh_ps_fresh())
        except Exception as exc:
            self._ollama.reachable = False
            raise ModelSwitchError(f"無法連線 Ollama 確認顯存狀態：{exc}") from exc

        others = [m["name"] for m in ps if m.get("name") and not self._model_matches(m["name"], target_model)]
        if not others:
            return
        other_unmanaged = [name for name in others if not self._is_managed_model(name, base_url=base_url)]
        if other_unmanaged:
            raise ModelSwitchError(
                f"偵測到其他程式的模型正在佔用顯存（{', '.join(other_unmanaged)}），請先釋放後再試"
            )
        for name in others:
            confirmed = await self._unload_and_confirm(name, timeout=timeout, base_url=base_url)
            if not confirmed:
                raise ModelSwitchError(f"舊模型卸載失敗或未在 {timeout:.0f}s 內釋放顯存：{name}")

    async def _stream_chat(
        self,
        payload: dict[str, Any],
        timeout: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        active_gloss: dict[str, str] | None = None,
        source_text: str = "",
        base_url: str | None = None,
    ) -> tuple[str, str | None, float | None]:
        gloss = active_gloss or {}

        def _transform(buf: str) -> str:
            cleaned_partial, _ = _clean_output(buf, source_text)
            if not cleaned_partial:
                return ""
            return convert_to_tw_with_glossary(cleaned_partial, gloss, self._cc, self._cc_t2s)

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
            "messages": messages,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": options,
        }

        stream_kwargs: dict[str, Any] = {}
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
                            "messages": msgs,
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

    async def prepare_mode(self, mode: str) -> None:
        if mode not in ("quality", "live"):
            raise ValueError(f"不支援的翻譯模式：{mode}（僅支援 quality 或 live）")
        prof = self.get_profile_for_mode(mode)
        if prof.kind == "openai_compat":
            if not prof.base_url:
                raise ValueError(f"引擎「{prof.name}」尚未設定遠端網址，請先在「雲端／模型」填入端點 URL")
            return
        async with self._infer_lock:
            await self._ensure_profile_model(prof, timeout=5.0)

    async def warmup_live(self) -> None:
        prof = self.get_profile_for_mode("live")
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
            messages, _ = PromptBuilder.build_messages(prof.prompt_style, "こんにちは。", [], [], 0, 800)
            try:
                raw, _done, _ttft = await self._chat_with_oom_guard(
                    model=prof.model,
                    messages=messages,
                    num_ctx=prof.num_ctx,
                    options_extra=_opts_for_style(prof.prompt_style, is_live=True, loop_retry=False),
                    timeout=self.timeout_sec,
                    source_text="こんにちは。",
                    base_url=prof.base_url,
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
    ) -> tuple[str, str | None, float | None]:
        if prof.kind == "openai_compat":
            if not prof.base_url:
                raise ProviderClientError(f"引擎「{prof.name}」尚未設定遠端網址")
            api_key = self.registry.get_bound_api_key(prof)

            def _transform(buf: str) -> str:
                cleaned_p, _ = _clean_output(buf, source)
                return convert_to_tw_with_glossary(cleaned_p, active_gloss, self._cc, self._cc_t2s) if cleaned_p else ""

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
    ) -> tuple[str, str, bool, float | None]:
        """Execute ONE translation with shared wall-clock deadline across initial call + single retry."""
        active_gloss = dict(matched)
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
                prof.prompt_style, source, history, matched, max_turns, char_budget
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
                )
                cleaned, suspicious_multiline = _clean_output(raw, source)
                runaway = _has_runaway_loop(cleaned, source)
            except RunawayLoopError:
                runaway = True

            echoed = bool(not runaway and used_hist and _echoes_history(cleaned, used_hist, current_src=source))
            if suspicious_multiline or echoed or runaway:
                logger.debug(
                    "Retrying without history (provider=%s, suspicious=%s, echoed=%s, runaway=%s)",
                    prof.id,
                    suspicious_multiline,
                    echoed,
                    runaway,
                )
                retry_msgs, _ = PromptBuilder.build_messages(
                    prof.prompt_style, source, [], matched, 0, char_budget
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
            zh_tw = convert_to_tw_with_glossary(cleaned, active_gloss, self._cc, self._cc_t2s)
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
    ) -> TranslationResult:
        source = ja_text.strip()
        if not source:
            return TranslationResult(zh_tw="", zh_raw="", ok=True, fallback_to_source=False, elapsed_ms=0.0)

        t0 = time.perf_counter()
        prof = self.get_profile_for_mode("live")
        glossary = self._reload_glossary_if_needed()
        matched = self._matched_glossary(source, glossary)

        if prof.kind == "openai_compat":
            cb_entry = self._remote_cb.get(prof.id)
            if cb_entry is not None and time.monotonic() < cb_entry[0]:
                if prof.fallback_to_local:
                    return await self._fallback_live_to_local(
                        source, history, matched, on_partial, f"遠端冷卻中：{cb_entry[1]}", t0, source_lang=source_lang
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
                        source, history, matched, on_partial, err_msg, t0, source_lang=source_lang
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

        return await self._run_local_live(prof, source, history, matched, on_partial, t0, used_fallback=False)

    async def _fallback_live_to_local(
        self,
        source: str,
        history: list[tuple[str, str]] | None,
        matched: list[tuple[str, str]],
        on_partial: Callable[[str], None] | None,
        remote_err: str,
        t0: float,
        source_lang: str = "ja",
    ) -> TranslationResult:
        local_prof = self.registry.get_local_fallback_profile("live", source_lang=source_lang)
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
    ) -> TranslationResult:
        eff_timeout = float(timeout_override) if timeout_override is not None else prof.live_timeout_sec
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
            if (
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
    ) -> LineTranslation:
        """Shared single-line core used by both M2 text translation and M3 file jobs."""
        cleaned_src = src.strip()
        if not cleaned_src:
            return LineTranslation(ja="", zh_tw="", zh_raw="", ok=True, truncated=False)

        prof = self.get_profile_for_mode(mode)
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
                    local_prof = self.registry.get_local_fallback_profile(mode, source_lang=source_lang)
                    if local_prof is not None:
                        logger.warning(
                            "Remote line translation transient error (%s -> %s fallback): %s",
                            active_prof.id,
                            local_prof.id,
                            err_msg,
                        )
                        try:
                            async with self._infer_lock:
                                await self._ensure_profile_model(local_prof, timeout=5.0)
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

        joined_tw = "".join(chunk_tw)
        joined_raw = "".join(chunk_raw)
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
    ) -> dict[str, Any]:
        if mode not in ("quality", "live"):
            raise ValueError(f"不支援的翻譯模式：{mode}（僅支援 quality 或 live）")
        if not isinstance(use_glossary, bool):
            raise ValueError("use_glossary 必須是布林值")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("待翻譯文字不可為空")
        if len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"單次輸入超過 {MAX_TEXT_CHARS} 字元上限")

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

            await self.prepare_mode(mode)

            out_lines: list[dict[str, Any]] = []
            combined_zh: list[str] = []
            any_truncated = False
            failed_lines = 0
            aborted = False
            any_fallback = False
            actual_provider_id = self.get_profile_for_mode(mode).id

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
                    source_lang=source_lang,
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
        is_active = self._session_mode is not None or age_sec <= 8.0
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
