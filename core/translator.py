# -*- coding: utf-8 -*-
"""Ollama GPU-first translator with owner-token sessions, safe VRAM switching, context budgets, glossary protection, and OpenCC s2twp."""
from __future__ import annotations

import asyncio
import json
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

import httpx
from opencc import OpenCC

from core import GLOSSARY_PATH, load_glossary

logger = logging.getLogger(__name__)

SAKURA_SYS = (
    "你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。"
)

# Official GalTransl-v4-4B-2601 / Sakura-GalTransl-7B-v3.7 system prompt.
GALTRANSL_SYS = (
    "你是一个视觉小说翻译模型，可以通顺地使用给定的术语表以指定的风格将日文翻译成简体中文，"
    "并联系上下文正确使用人称代词，注意不要混淆使役态和被动态的主语和宾语，"
    "不要擅自添加原文中没有的特殊符号，也不要擅自增加或减少换行。"
)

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

_SAKURA_DEFAULT_OPTS: dict = {
    "temperature": 0.1,
    "top_p": 0.6,
    "repeat_penalty": 1.12,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_SAKURA_LOOP_RETRY_OPTS: dict = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.20,
    "repeat_last_n": 64,
    "num_predict": 256,
}
_GALTRANSL_DEFAULT_OPTS: dict = {
    "temperature": 0.1,
    "top_p": 0.8,
    "repeat_penalty": 1.05,
    "num_predict": 768,
}
_GALTRANSL_LOOP_RETRY_OPTS: dict = {
    "temperature": 0.3,
    "top_p": 0.85,
    "repeat_penalty": 1.18,
    "repeat_last_n": 64,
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

    # Phase 1: Register exact target values first.
    alias_to_target: dict[str, str] = {t: t for t in raw_targets}

    # Phase 2: Register unambiguous simplified aliases only (skip collisions such as 發/髮 -> 发).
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


class _RunawayLoopError(RuntimeError):
    """Internal signal raised when streaming output enters a runaway repetition loop."""

    def __init__(self, partial: str) -> None:
        super().__init__("模型輸出出現重複迴圈")
        self.partial = partial


@dataclass(slots=True)
class LineTranslation:
    ja: str
    zh_tw: str
    zh_raw: str
    ok: bool
    truncated: bool
    error: str | None = None


class TranslatorBusyError(RuntimeError):
    """Raised when another active session occupies the translator (HTTP 409)."""


class ModelSwitchError(RuntimeError):
    """Raised when unloading a previous model from VRAM cannot be confirmed (HTTP 503)."""


class TranslatorFatalError(RuntimeError):
    """Raised when Ollama is unreachable, model is missing, or VRAM switch fails (aborts batch jobs)."""


def _busy_message(mode: str | None) -> str:
    if mode == "live":
        return "即時字幕進行中，請停止收音後再試"
    if mode == "translate":
        return "文字翻譯進行中，請稍候再試"
    if mode == "job":
        return "檔案翻譯任務進行中，請等待完成或取消後再試"
    return "翻譯引擎忙碌中，請稍候再試"


def _is_fatal_ollama_error(exc: Exception) -> bool:
    if isinstance(exc, (httpx.ConnectError, ModelSwitchError, TranslatorFatalError)):
        return True
    msg = str(exc).casefold()
    if "ollama http 404" in msg or ("not found" in msg and "model" in msg):
        return True
    return False


class Translator:
    """Single shared Ollama translator enforcing GPU-first priority, safe VRAM switching, and owner-token mutual exclusion."""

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
    ) -> None:
        self.ollama_base_url = ollama_base_url.rstrip("/")
        self.live_model = live_model
        self.quality_model = quality_model
        self.live_num_ctx = int(live_num_ctx)
        self.live_history_turns = max(0, int(live_history_turns))
        self.live_timeout_sec = max(0.5, float(live_timeout_sec))
        self.quality_num_ctx = int(quality_num_ctx)
        self.quality_history_turns = max(0, int(quality_history_turns))
        self.quality_timeout_sec = max(5.0, float(quality_timeout_sec))
        self.timeout_sec = float(timeout_sec)
        self.keep_alive = keep_alive
        self.glossary_path = Path(glossary_path) if glossary_path is not None else GLOSSARY_PATH

        self._cc = OpenCC(opencc_config)
        self._cc_t2s = OpenCC("t2s")
        self._infer_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(
            base_url=self.ollama_base_url,
            timeout=httpx.Timeout(self.timeout_sec, connect=5.0),
        )

        self._active_model: str | None = None
        self._active_mode: str | None = None
        self._session_mode: str | None = None  # None | "live" | "translate" | "job"
        self._session_token: str | None = None
        # Per-model CPU degradation map: model -> (reason, monotonic_timestamp).
        self._degraded_models: dict[str, tuple[str, float]] = {}
        self._vram_status: list[dict] = []
        self._vram_updated_at: float = 0.0
        self._ollama_reachable: bool | None = None

        # Live circuit breaker (prevents slow Ollama hangs from stalling audio/ASR).
        self._cb_open_until: float = 0.0
        self._cb_base_cooldown: float = 30.0
        self._cb_cooldown: float = self._cb_base_cooldown
        self._cb_max_cooldown: float = 120.0
        self._cb_reason: str | None = None
        self._cb_probe_task: asyncio.Task | None = None

        self._glossary: dict[str, str] = {}
        self._glossary_mtime: float = -1.0
        self._reload_glossary_if_needed()

    def _is_model_degraded(self, model: str) -> bool:
        entry = self._degraded_models.get(model)
        if entry is None:
            return False
        _reason, ts = entry
        if time.monotonic() - ts >= DEGRADE_COOLDOWN_SEC:
            self._degraded_models.pop(model, None)
            return False
        return True

    def _get_degraded_reason(self, model: str) -> str | None:
        if not self._is_model_degraded(model):
            return None
        entry = self._degraded_models.get(model)
        return entry[0] if entry is not None else None

    def _current_tracked_model(self) -> str:
        return self._active_model or self.live_model

    @property
    def degraded_cpu(self) -> bool:
        return self._is_model_degraded(self._current_tracked_model())

    @property
    def degraded_reason(self) -> str | None:
        return self._get_degraded_reason(self._current_tracked_model())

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
        """Reserve translator for live mode BEFORE ASR warmup starts."""
        return self.acquire_session("live")

    async def release_live_session(self, token: str | None = None) -> None:
        """Cancel any pending recovery probe and release live occupancy if owned by token."""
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

    def _reset_circuit_breaker(self) -> None:
        self._cb_open_until = 0.0
        self._cb_cooldown = self._cb_base_cooldown
        self._cb_reason = None

    def _trip_circuit_breaker(self, reason: str) -> None:
        self._cb_reason = reason[:160]
        self._cb_open_until = time.monotonic() + self._cb_cooldown
        logger.warning(
            "Translator circuit breaker OPEN for %.0fs: %s",
            self._cb_cooldown,
            self._cb_reason,
        )

    def _maybe_start_recovery_probe(self) -> None:
        if self._cb_probe_task is not None and not self._cb_probe_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._cb_probe_task = loop.create_task(self._probe_recovery())

    async def _probe_recovery(self) -> None:
        """Probe Ollama health with 2 short consecutive sentences outside the hot live path."""
        probes = ("こんにちは。", "ありがとう。")
        try:
            async with asyncio.timeout(max(6.0, self.live_timeout_sec * 2.5)):
                async with self._infer_lock:
                    model_opts: dict = {
                        "num_ctx": self.live_num_ctx,
                        **_SAKURA_DEFAULT_OPTS,
                        "num_predict": 64,
                    }
                    if self._is_model_degraded(self.live_model):
                        model_opts["num_gpu"] = 0
                    for ja in probes:
                        messages = self._build_sakura_messages(ja, history=None, matched_glossary=[])
                        raw, _done = await self._post_chat(
                            {
                                "model": self.live_model,
                                "messages": messages,
                                "stream": False,
                                "keep_alive": self.keep_alive,
                                "options": model_opts,
                            },
                            timeout=self.timeout_sec,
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
            self._cb_reason = str(exc)[:160]
            logger.warning(
                "Translator recovery probe failed; extending cooldown to %.0fs: %s",
                self._cb_cooldown,
                self._cb_reason,
            )

    def _reload_glossary_if_needed(self) -> dict[str, str]:
        try:
            mtime = self.glossary_path.stat().st_mtime if self.glossary_path.is_file() else -1.0
        except OSError:
            mtime = -1.0
        if mtime != self._glossary_mtime:
            self._glossary = load_glossary(self.glossary_path)
            self._glossary_mtime = mtime
        return self._glossary

    def _matched_glossary(self, ja_text: str, glossary: dict[str, str]) -> list[tuple[str, str]]:
        """Mark ALL non-overlapping occurrences of longer source terms first."""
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

    def _build_sakura_messages(
        self,
        ja_text: str,
        history: list[tuple[str, str]] | None,
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        """Sakura-1.5B native Qwen2 ChatML multi-turn messages to prevent context echoing."""
        messages: list[dict[str, str]] = [{"role": "system", "content": SAKURA_SYS}]
        if history and self.live_history_turns > 0:
            recent = history[-self.live_history_turns :]
            for src, dst in recent:
                s = (src or "").strip()
                d = (dst or "").strip()
                if s and d:
                    messages.append({"role": "user", "content": "将下面的日文文本翻译成中文：" + s})
                    messages.append({"role": "assistant", "content": d})
        if matched_glossary:
            gloss_lines = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            user_content = (
                "根据以下术语表（可以为空）：\n"
                + gloss_lines
                + "\n\n将下面的日文文本翻译成中文："
                + ja_text.strip()
            )
        else:
            user_content = "将下面的日文文本翻译成中文：" + ja_text.strip()
        messages.append({"role": "user", "content": user_content})
        return messages

    def _build_budgeted_sakura_messages(
        self,
        chunk: str,
        history: deque[tuple[str, str]],
        matched: list[tuple[str, str]],
        max_turns: int,
        char_budget: int,
    ) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
        effective_hist = list(history)[-max_turns:] if max_turns > 0 else []
        while True:
            messages = self._build_sakura_messages(chunk, effective_hist, matched)
            total_chars = sum(len(m["content"]) for m in messages)
            if total_chars <= char_budget or not effective_hist:
                return messages, effective_hist
            effective_hist = effective_hist[1:]

    def _build_sakura_prompt(
        self,
        ja_text: str,
        history: list[tuple[str, str]] | None,
        matched_glossary: list[tuple[str, str]],
    ) -> str:
        """Sakura-1.5B native instruction with cleanly separated reference history."""
        parts: list[str] = []

        if history and self.live_history_turns > 0:
            recent = history[-self.live_history_turns :]
            ctx_lines = [f"- {src} => {dst}" for src, dst in recent if src.strip() and dst.strip()]
            if ctx_lines:
                parts.append("参考上文（仅理解语境，不要输出）：\n" + "\n".join(ctx_lines))

        if matched_glossary:
            gloss_lines = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            parts.append("根据以下术语表（可以为空）：\n" + gloss_lines)

        parts.append("将下面的日文文本翻译成中文：" + ja_text.strip())
        return "\n\n".join(parts)

    def _build_galtransl_prompt(
        self,
        ja_text: str,
        history_pairs: list[tuple[str, str]] | None,
        matched_glossary: list[tuple[str, str]],
    ) -> str:
        """GalTransl-v4-4B prompt using paired JA/ZH history to prevent echoing prior lines."""
        parts: list[str] = []
        if history_pairs and self.quality_history_turns > 0:
            recent = [
                f"{src}\n{dst}"
                for src, dst in history_pairs[-self.quality_history_turns :]
                if src.strip() and dst.strip()
            ]
            if recent:
                parts.append("历史翻译：\n" + "\n".join(recent))
        if matched_glossary:
            gloss_block = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            parts.append("参考以下术语表（可为空，格式为src->dst #备注）：\n" + gloss_block)
            parts.append(
                "根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + ja_text.strip()
            )
        else:
            parts.append(
                "根据以上历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + ja_text.strip()
            )
        return "\n\n".join(parts)

    async def refresh_ps_fresh(self) -> list[dict]:
        """Fetch fresh resident-model VRAM snapshot; raises on error (never returns stale cache)."""
        resp = await self._client.get("/api/ps", timeout=3.0)
        resp.raise_for_status()
        data = resp.json()
        self._ollama_reachable = True
        models = []
        for m in data.get("models", []):
            size = int(m.get("size", 0) or 0)
            size_vram = int(m.get("size_vram", 0) or 0)
            gpu_pct = round(size_vram * 100.0 / size, 1) if size > 0 else 0.0
            models.append(
                {
                    "name": m.get("name") or m.get("model"),
                    "size": size,
                    "size_vram": size_vram,
                    "gpu_pct": gpu_pct,
                    "context_length": m.get("context_length"),
                }
            )
        self._vram_status = models
        self._vram_updated_at = time.monotonic()
        return models

    async def refresh_ps(self) -> list[dict]:
        try:
            return await self.refresh_ps_fresh()
        except Exception as exc:
            self._ollama_reachable = False
            logger.debug("Ollama /api/ps check failed: %r", exc)
            return self._vram_status

    async def refresh_ps_if_stale(self, max_age_sec: float = 10.0) -> list[dict]:
        if self._vram_updated_at > 0.0 and (time.monotonic() - self._vram_updated_at) < max_age_sec:
            return self._vram_status
        return await self.refresh_ps()

    async def unload_model(self, model_name: str) -> bool:
        if not model_name:
            return True
        try:
            resp = await self._client.post(
                "/api/generate",
                json={"model": model_name, "prompt": "", "stream": False, "keep_alive": 0},
                timeout=10.0,
            )
            if resp.status_code >= 400:
                logger.warning("Failed to unload model %s: HTTP %d %s", model_name, resp.status_code, resp.text[:200])
                return False
            logger.info("Unloaded Ollama model: %s", model_name)
            return True
        except Exception as exc:
            logger.warning("Failed to unload model %s: %r", model_name, exc)
            return False

    @staticmethod
    def _model_matches(loaded_name: str | None, target_model: str) -> bool:
        if not loaded_name:
            return False
        ln = loaded_name.casefold()
        tm = target_model.casefold()
        return ln == tm or (":" not in tm and ln == tm + ":latest")

    def _is_managed_model(self, name: str | None) -> bool:
        if not name:
            return False
        return self._model_matches(name, self.live_model) or self._model_matches(name, self.quality_model)

    async def _unload_and_confirm(self, model_name: str, timeout: float = 5.0) -> bool:
        ok = await self.unload_model(model_name)
        if not ok:
            return False
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            await asyncio.sleep(0.25)
            try:
                ps = await self.refresh_ps_fresh()
            except Exception as exc:
                self._ollama_reachable = False
                logger.warning("Failed to confirm unload of %s: %r", model_name, exc)
                return False
            still_loaded = any(m.get("name") and self._model_matches(m["name"], model_name) for m in ps)
            if not still_loaded:
                return True
        return False

    async def _ensure_model(self, target_model: str, timeout: float = 5.0) -> None:
        """Ensure no other managed Ollama model stays resident, and never evict foreign apps' models."""
        try:
            ps = await self.refresh_ps_fresh()
        except Exception as exc:
            self._ollama_reachable = False
            raise ModelSwitchError(f"無法連線 Ollama 確認顯存狀態：{exc}") from exc

        others = [m["name"] for m in ps if m.get("name") and not self._model_matches(m["name"], target_model)]
        if not others:
            return

        other_unmanaged = [name for name in others if not self._is_managed_model(name)]
        if other_unmanaged:
            raise ModelSwitchError(
                f"偵測到其他程式的模型正在佔用顯存（{', '.join(other_unmanaged)}），請先釋放後再試"
            )

        for name in others:
            confirmed = await self._unload_and_confirm(name, timeout=timeout)
            if not confirmed:
                raise ModelSwitchError(f"舊模型卸載失敗或未在 {timeout:.0f}s 內釋放顯存：{name}")

    async def _post_generate(self, payload: dict, timeout: float | None = None) -> tuple[str, str | None]:
        req_timeout = self.timeout_sec if timeout is None else timeout
        resp = await self._client.post("/api/generate", json=payload, timeout=req_timeout)
        if resp.status_code >= 400:
            body = resp.text[:500]
            raise RuntimeError(f"Ollama HTTP {resp.status_code}: {body}")
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"Ollama error: {data['error']}")
        return str(data.get("response", "")), data.get("done_reason")

    async def _post_chat(self, payload: dict, timeout: float | None = None) -> tuple[str, str | None]:
        req_timeout = self.timeout_sec if timeout is None else timeout
        resp = await self._client.post("/api/chat", json=payload, timeout=req_timeout)
        if resp.status_code >= 400:
            body = resp.text[:500]
            raise RuntimeError(f"Ollama HTTP {resp.status_code}: {body}")
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"Ollama error: {data['error']}")
        msg = data.get("message") or {}
        return str(msg.get("content", "")), data.get("done_reason")

    async def _stream_chat(
        self,
        payload: dict,
        timeout: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        active_gloss: dict[str, str] | None = None,
        source_text: str = "",
    ) -> tuple[str, str | None, float | None]:
        req_timeout = self.timeout_sec if timeout is None else timeout
        stream_payload = {**payload, "stream": True}
        t0 = time.perf_counter()
        ttft_ms: float | None = None
        parts: list[str] = []
        buf = ""
        done_reason: str | None = None
        last_emit = 0.0
        last_loop_check_len = 0
        gloss = active_gloss or {}

        async with self._client.stream("POST", "/api/chat", json=stream_payload, timeout=req_timeout) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:500]
                raise RuntimeError(f"Ollama HTTP {resp.status_code}: {body}")
            async for raw_line in resp.aiter_lines():
                if not raw_line:
                    continue
                data = json.loads(raw_line)
                if data.get("error"):
                    raise RuntimeError(f"Ollama error: {data['error']}")
                msg = data.get("message") or {}
                delta = str(msg.get("content", ""))
                if delta:
                    if ttft_ms is None:
                        ttft_ms = (time.perf_counter() - t0) * 1000.0
                    parts.append(delta)
                    buf = "".join(parts)
                    if len(buf) >= 24 and (len(buf) - last_loop_check_len) >= 8:
                        last_loop_check_len = len(buf)
                        if _has_runaway_loop(buf, source_text):
                            raise _RunawayLoopError(buf)
                    if on_partial is not None and not data.get("done") and buf.strip():
                        now = time.perf_counter()
                        if (now - last_emit) >= 0.05:
                            cleaned_partial, _ = _clean_output(buf, source_text)
                            if cleaned_partial:
                                partial_tw = convert_to_tw_with_glossary(
                                    cleaned_partial, gloss, self._cc, self._cc_t2s
                                )
                                try:
                                    on_partial(partial_tw)
                                except Exception:
                                    pass
                                last_emit = now
                if data.get("done"):
                    done_reason = data.get("done_reason")
                    break
        return buf, done_reason, ttft_ms

    async def _chat_with_oom_guard(
        self,
        model: str,
        messages: list[dict[str, str]],
        num_ctx: int,
        options_extra: dict | None = None,
        timeout: float | None = None,
        on_partial: Callable[[str], None] | None = None,
        active_gloss: dict[str, str] | None = None,
        source_text: str = "",
    ) -> tuple[str, str | None, float | None]:
        options: dict = {"num_ctx": num_ctx, **_SAKURA_DEFAULT_OPTS}
        if options_extra:
            options.update(options_extra)
        degraded = self._is_model_degraded(model)
        if degraded:
            options["num_gpu"] = 0

        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
            "keep_alive": self.keep_alive,
            "options": options,
        }

        try:
            raw, done_reason, ttft_ms = await self._stream_chat(
                payload,
                timeout=timeout,
                on_partial=on_partial,
                active_gloss=active_gloss,
                source_text=source_text,
            )
            self._ollama_reachable = True
            return raw, done_reason, ttft_ms
        except _RunawayLoopError:
            raise
        except Exception as first_exc:
            err_msg = str(first_exc)
            if isinstance(first_exc, httpx.ConnectError):
                self._ollama_reachable = False
            if degraded or not _is_gpu_oom_error(err_msg):
                raise

            logger.warning("GPU OOM error on %s (%s); unloading and retrying once on GPU", model, err_msg)
            unloaded_first = await self._unload_and_confirm(model, timeout=5.0)
            if not unloaded_first:
                raise ModelSwitchError(f"GPU OOM 後首次卸載未確認：{model}") from first_exc
            try:
                raw, done_reason, ttft_ms = await self._stream_chat(
                    payload,
                    timeout=timeout,
                    on_partial=on_partial,
                    active_gloss=active_gloss,
                    source_text=source_text,
                )
                self._ollama_reachable = True
                return raw, done_reason, ttft_ms
            except _RunawayLoopError:
                raise
            except Exception as second_exc:
                second_msg = str(second_exc)
                if not _is_gpu_oom_error(second_msg):
                    raise
                logger.error("GPU retry failed on %s (%s); attempting CPU fallback", model, second_msg)
                unloaded = await self._unload_and_confirm(model, timeout=5.0)
                if not unloaded:
                    raise ModelSwitchError(f"GPU OOM 後無法確認卸載模型：{model}") from second_exc
                cpu_payload = {
                    **payload,
                    "options": {**options, "num_gpu": 0},
                }
                raw, done_reason, ttft_ms = await self._stream_chat(
                    cpu_payload,
                    timeout=timeout,
                    on_partial=on_partial,
                    active_gloss=active_gloss,
                    source_text=source_text,
                )
                if raw.strip():
                    self._degraded_models[model] = (f"GPU OOM error: {second_msg[:180]}", time.monotonic())
                self._ollama_reachable = True
                return raw, done_reason, ttft_ms

    async def _generate_with_oom_guard(
        self,
        model: str,
        system: str,
        prompt: str,
        num_ctx: int,
        options_extra: dict | None = None,
        timeout: float | None = None,
    ) -> tuple[str, str | None]:
        options: dict = {"num_ctx": num_ctx, "temperature": 0.0, "top_p": 0.3, "num_predict": 256}
        if options_extra:
            options.update(options_extra)
        degraded = self._is_model_degraded(model)
        if degraded:
            options["num_gpu"] = 0

        payload = {
            "model": model,
            "system": system,
            "prompt": prompt,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }

        try:
            raw, done_reason = await self._post_generate(payload, timeout=timeout)
            self._ollama_reachable = True
            return raw, done_reason
        except Exception as first_exc:
            err_msg = str(first_exc)
            if isinstance(first_exc, httpx.ConnectError):
                self._ollama_reachable = False
            if degraded or not _is_gpu_oom_error(err_msg):
                raise

            logger.warning("GPU OOM error on %s (%s); unloading and retrying once on GPU", model, err_msg)
            unloaded_first = await self._unload_and_confirm(model, timeout=5.0)
            if not unloaded_first:
                raise ModelSwitchError(f"GPU OOM 後首次卸載未確認：{model}") from first_exc
            try:
                raw, done_reason = await self._post_generate(payload, timeout=timeout)
                self._ollama_reachable = True
                return raw, done_reason
            except Exception as second_exc:
                second_msg = str(second_exc)
                if not _is_gpu_oom_error(second_msg):
                    raise
                logger.error("GPU retry failed on %s (%s); attempting CPU fallback", model, second_msg)
                unloaded = await self._unload_and_confirm(model, timeout=5.0)
                if not unloaded:
                    raise ModelSwitchError(f"GPU OOM 後無法確認卸載模型：{model}") from second_exc
                cpu_payload = {
                    **payload,
                    "options": {**options, "num_gpu": 0},
                }
                raw, done_reason = await self._post_generate(cpu_payload, timeout=timeout)
                if raw.strip():
                    self._degraded_models[model] = (f"GPU OOM error: {second_msg[:180]}", time.monotonic())
                self._ollama_reachable = True
                return raw, done_reason

    async def prepare_mode(self, mode: str) -> None:
        if mode not in ("quality", "live"):
            raise ValueError(f"不支援的翻譯模式：{mode}（僅支援 quality 或 live）")
        target_model = self.quality_model if mode == "quality" else self.live_model
        async with self._infer_lock:
            await self._ensure_model(target_model, timeout=5.0)

    def _mode_params(self, mode: str) -> tuple[str, str, int, int, float, dict, int, int]:
        if mode == "quality":
            return (
                self.quality_model,
                GALTRANSL_SYS,
                self.quality_num_ctx,
                self.quality_history_turns,
                self.quality_timeout_sec,
                dict(_GALTRANSL_DEFAULT_OPTS),
                1600,  # prompt char budget
                500,   # max single-chunk chars
            )
        return (
            self.live_model,
            SAKURA_SYS,
            self.live_num_ctx,
            self.live_history_turns,
            max(15.0, self.timeout_sec),
            dict(_SAKURA_DEFAULT_OPTS),
            800,
            250,
        )

    async def warmup_live(self) -> None:
        async with self._infer_lock:
            self._reset_circuit_breaker()
            await self._ensure_model(self.live_model, timeout=5.0)

            messages = self._build_sakura_messages("こんにちは。", history=None, matched_glossary=[])
            try:
                raw, _done, _ttft = await self._chat_with_oom_guard(
                    model=self.live_model,
                    messages=messages,
                    num_ctx=self.live_num_ctx,
                    options_extra=_SAKURA_DEFAULT_OPTS,
                    timeout=self.timeout_sec,
                    source_text="こんにちは。",
                )
                if not raw.strip():
                    raise RuntimeError("預熱回傳空結果")
                self._active_model = self.live_model
                self._active_mode = "live"
            except ModelSwitchError:
                raise
            except Exception as exc:
                logger.warning("Live translator warmup failed: %r", exc)
                self._trip_circuit_breaker(f"即時翻譯預熱失敗: {exc}")
            ps = await self.refresh_ps()
            logger.info("Ollama VRAM status after warmup: %s", ps)

    async def translate_live(
        self,
        ja_text: str,
        history: list[tuple[str, str]] | None = None,
        on_partial: Callable[[str], None] | None = None,
    ) -> TranslationResult:
        source = ja_text.strip()
        if not source:
            return TranslationResult(zh_tw="", zh_raw="", ok=True, fallback_to_source=False, elapsed_ms=0.0)

        if self._cb_open_until > 0.0:
            now = time.monotonic()
            if now < self._cb_open_until:
                return TranslationResult(
                    zh_tw=source,
                    zh_raw="",
                    ok=False,
                    fallback_to_source=True,
                    elapsed_ms=0.0,
                    error=f"翻譯冷卻中: {self._cb_reason or 'Ollama unstable'}",
                )
            self._maybe_start_recovery_probe()
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=0.0,
                error="翻譯恢復探測中",
            )

        t0 = time.perf_counter()
        try:
            async with asyncio.timeout(self.live_timeout_sec):
                async with self._infer_lock:
                    glossary = self._reload_glossary_if_needed()
                    if self._active_model and self._active_model != self.live_model:
                        await self._ensure_model(self.live_model, timeout=5.0)

                    matched = self._matched_glossary(source, glossary)
                    active_gloss = dict(matched)
                    effective_hist = history[-self.live_history_turns :] if (history and self.live_history_turns > 0) else []
                    messages = self._build_sakura_messages(source, history=effective_hist, matched_glossary=matched)

                    runaway = False
                    cleaned = ""
                    suspicious_multiline = False
                    done_reason: str | None = None
                    ttft_ms: float | None = None
                    try:
                        raw, done_reason, ttft_ms = await self._chat_with_oom_guard(
                            model=self.live_model,
                            messages=messages,
                            num_ctx=self.live_num_ctx,
                            options_extra=_SAKURA_DEFAULT_OPTS,
                            timeout=self.live_timeout_sec,
                            on_partial=on_partial,
                            active_gloss=active_gloss,
                            source_text=source,
                        )
                        cleaned, suspicious_multiline = _clean_output(raw, source)
                        runaway = _has_runaway_loop(cleaned, source)
                    except _RunawayLoopError:
                        runaway = True

                    echoed = bool(
                        not runaway
                        and effective_hist
                        and _echoes_history(cleaned, effective_hist, current_src=source)
                    )
                    if suspicious_multiline or echoed or runaway:
                        logger.debug(
                            "Live retry without history (suspicious=%s, echoed=%s, runaway=%s)",
                            suspicious_multiline,
                            echoed,
                            runaway,
                        )
                        retry_messages = self._build_sakura_messages(source, history=None, matched_glossary=matched)
                        retry_opts = _SAKURA_LOOP_RETRY_OPTS if runaway else _SAKURA_DEFAULT_OPTS
                        try:
                            raw_retry, done_reason, retry_ttft = await self._chat_with_oom_guard(
                                model=self.live_model,
                                messages=retry_messages,
                                num_ctx=self.live_num_ctx,
                                options_extra=retry_opts,
                                timeout=self.live_timeout_sec,
                                on_partial=None,
                                active_gloss=active_gloss,
                                source_text=source,
                            )
                        except _RunawayLoopError as loop_exc:
                            raise RuntimeError("模型輸出異常（重複迴圈）") from loop_exc
                        if ttft_ms is None:
                            ttft_ms = retry_ttft
                        cleaned, retry_suspicious = _clean_output(raw_retry, source)
                        if retry_suspicious or _has_runaway_loop(cleaned, source) or not cleaned:
                            raise RuntimeError("模型輸出異常（多行或重複迴圈）")
                    if not cleaned:
                        raise RuntimeError("Empty translation returned by Ollama")
                    self._active_model = self.live_model
                    self._active_mode = "live"
                    zh_tw = convert_to_tw_with_glossary(cleaned, active_gloss, self._cc, self._cc_t2s)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    return TranslationResult(
                        zh_tw=zh_tw,
                        zh_raw=cleaned,
                        ok=True,
                        fallback_to_source=False,
                        elapsed_ms=elapsed_ms,
                        truncated=(done_reason == "length"),
                        ttft_ms=ttft_ms,
                    )
        except TimeoutError:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            reason = f"即時翻譯逾時 ({self.live_timeout_sec:.1f}s)"
            self._trip_circuit_breaker(reason)
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=elapsed_ms,
                error=reason,
            )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            err_msg = str(exc) or repr(exc)
            logger.warning("Live translation failed (%.1f ms): %r", elapsed_ms, exc)
            low = err_msg.casefold()
            if (
                "http 500" in low
                or "illegal memory access" in low
                or "terminated" in low
                or isinstance(exc, (httpx.ConnectError, httpx.ReadTimeout, httpx.WriteTimeout))
            ):
                self._trip_circuit_breaker(err_msg)
            return TranslationResult(
                zh_tw=source,
                zh_raw="",
                ok=False,
                fallback_to_source=True,
                elapsed_ms=elapsed_ms,
                error=err_msg,
            )

    def _build_budgeted_prompt(
        self,
        mode: str,
        chunk: str,
        history: deque[tuple[str, str]],
        matched: list[tuple[str, str]],
        max_turns: int,
        prompt_char_budget: int,
    ) -> tuple[str, list[tuple[str, str]]]:
        effective_hist = list(history)[-max_turns:] if max_turns > 0 else []
        while True:
            prompt = (
                self._build_galtransl_prompt(chunk, effective_hist, matched)
                if mode == "quality"
                else self._build_sakura_prompt(chunk, effective_hist, matched)
            )
            if len(prompt) <= prompt_char_budget or not effective_hist:
                return prompt, effective_hist
            effective_hist = effective_hist[1:]

    async def translate_line(
        self,
        src: str,
        mode: str,
        history: deque[tuple[str, str]],
        glossary_snapshot: dict[str, str],
        use_glossary: bool = True,
    ) -> LineTranslation:
        """Shared single-line core used by both M2 text translation and M3 file jobs."""
        cleaned_src = src.strip()
        if not cleaned_src:
            return LineTranslation(ja="", zh_tw="", zh_raw="", ok=True, truncated=False)

        target_model, system_prompt, num_ctx, max_turns, req_timeout, extra_opts, prompt_budget, max_line_chars = (
            self._mode_params(mode)
        )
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
            )

        chunk_tw: list[str] = []
        chunk_raw: list[str] = []
        any_truncated = False

        for chunk in chunks:
            try:
                async with self._infer_lock:
                    matched = self._matched_glossary(chunk, glossary_snapshot) if use_glossary else []
                    active_gloss = dict(matched)
                    runaway = False
                    cleaned = ""
                    suspicious = False
                    done_reason: str | None = None
                    effective_hist: list[tuple[str, str]] = []

                    if mode == "live":
                        messages, effective_hist = self._build_budgeted_sakura_messages(
                            chunk=chunk,
                            history=history,
                            matched=matched,
                            max_turns=max_turns,
                            char_budget=prompt_budget,
                        )
                        try:
                            raw_out, done_reason, _ttft = await self._chat_with_oom_guard(
                                model=target_model,
                                messages=messages,
                                num_ctx=num_ctx,
                                options_extra=extra_opts,
                                timeout=req_timeout,
                                source_text=chunk,
                            )
                            cleaned, suspicious = _clean_output(raw_out, chunk)
                            runaway = _has_runaway_loop(cleaned, chunk)
                        except _RunawayLoopError:
                            runaway = True
                    else:
                        prompt, effective_hist = self._build_budgeted_prompt(
                            mode=mode,
                            chunk=chunk,
                            history=history,
                            matched=matched,
                            max_turns=max_turns,
                            prompt_char_budget=prompt_budget,
                        )
                        raw_out, done_reason = await self._generate_with_oom_guard(
                            model=target_model,
                            system=system_prompt,
                            prompt=prompt,
                            num_ctx=num_ctx,
                            options_extra=extra_opts,
                            timeout=req_timeout,
                        )
                        cleaned, suspicious = _clean_output(raw_out, chunk)
                        runaway = _has_runaway_loop(cleaned, chunk)

                    echoed = bool(
                        not runaway
                        and effective_hist
                        and _echoes_history(cleaned, effective_hist, current_src=chunk)
                    )
                    if suspicious or echoed or runaway:
                        logger.debug(
                            "Retrying line without history (suspicious=%s, echoed=%s, runaway=%s)",
                            suspicious,
                            echoed,
                            runaway,
                        )
                        if mode == "live":
                            retry_messages = self._build_sakura_messages(chunk, None, matched)
                            retry_opts = _SAKURA_LOOP_RETRY_OPTS if runaway else extra_opts
                            try:
                                raw_retry, done_reason, _ttft = await self._chat_with_oom_guard(
                                    model=target_model,
                                    messages=retry_messages,
                                    num_ctx=num_ctx,
                                    options_extra=retry_opts,
                                    timeout=req_timeout,
                                    source_text=chunk,
                                )
                            except _RunawayLoopError:
                                return LineTranslation(
                                    ja=cleaned_src,
                                    zh_tw=cleaned_src,
                                    zh_raw="",
                                    ok=False,
                                    truncated=(done_reason == "length"),
                                    error="模型輸出出現重複迴圈，重試後仍異常",
                                )
                        else:
                            retry_prompt = self._build_galtransl_prompt(chunk, [], matched)
                            retry_opts = _GALTRANSL_LOOP_RETRY_OPTS if runaway else extra_opts
                            raw_retry, done_reason = await self._generate_with_oom_guard(
                                model=target_model,
                                system=system_prompt,
                                prompt=retry_prompt,
                                num_ctx=num_ctx,
                                options_extra=retry_opts,
                                timeout=req_timeout,
                            )
                        cleaned, retry_suspicious = _clean_output(raw_retry, chunk)
                        if retry_suspicious or _has_runaway_loop(cleaned, chunk):
                            return LineTranslation(
                                ja=cleaned_src,
                                zh_tw=cleaned_src,
                                zh_raw="",
                                ok=False,
                                truncated=(done_reason == "length"),
                                error="模型輸出異常（多行或重複迴圈）",
                            )
                    if not cleaned:
                        return LineTranslation(
                            ja=cleaned_src,
                            zh_tw=cleaned_src,
                            zh_raw="",
                            ok=False,
                            truncated=False,
                            error="Ollama 回傳空譯文",
                        )

                    self._active_model = target_model
                    self._active_mode = mode
                    any_truncated = any_truncated or (done_reason == "length")
                    zh_tw = convert_to_tw_with_glossary(cleaned, active_gloss, self._cc, self._cc_t2s)
                    chunk_tw.append(zh_tw)
                    chunk_raw.append(cleaned)
            except Exception as exc:
                if _is_fatal_ollama_error(exc):
                    raise TranslatorFatalError(str(exc)) from exc
                return LineTranslation(
                    ja=cleaned_src,
                    zh_tw=cleaned_src,
                    zh_raw="",
                    ok=False,
                    truncated=False,
                    error=str(exc) or repr(exc),
                )

        joined_tw = "".join(chunk_tw)
        joined_raw = "".join(chunk_raw)
        # Never pollute rolling history with truncated or failed translations.
        if not any_truncated and joined_raw:
            history.append((cleaned_src, joined_raw))
        return LineTranslation(
            ja=cleaned_src,
            zh_tw=joined_tw,
            zh_raw=joined_raw,
            ok=True,
            truncated=any_truncated,
        )

    async def translate_text(
        self,
        text: str,
        mode: str = "quality",
        context: list[dict] | None = None,
        use_glossary: bool = True,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    ) -> dict:
        """Translate multi-line Japanese text using the shared single-line core under an owner-token session."""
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

        target_model, _sys, _ctx, max_turns, _timeout, _opts, _budget, _max_line = self._mode_params(mode)
        t0 = time.perf_counter()

        async with self.session("translate"):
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

            out_lines: list[dict] = []
            combined_zh: list[str] = []
            any_truncated = False
            failed_lines = 0
            aborted = False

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
                )
                if not res.ok:
                    failed_lines += 1
                if res.truncated:
                    any_truncated = True
                out_lines.append(
                    {
                        "index": line_idx,
                        "ja": res.ja,
                        "zh_tw": res.zh_tw,
                        "ok": res.ok,
                        "truncated": res.truncated,
                        "error": res.error,
                    }
                )
                combined_zh.append(res.zh_tw)

            ps = await self.refresh_ps()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return {
                "zh_tw": "\n".join(combined_zh),
                "lines": out_lines,
                "truncated": any_truncated,
                "failed_lines": failed_lines,
                "aborted": aborted,
                "model": target_model,
                "mode": mode,
                "elapsed_ms": round(elapsed_ms, 1),
                "degraded_cpu": self._is_model_degraded(target_model),
                "degraded_reason": self._get_degraded_reason(target_model),
                "vram_status": ps,
            }

    def get_status(self) -> dict:
        return {
            "ollama_reachable": self._ollama_reachable,
            "ollama_base_url": self.ollama_base_url,
            "active_model": self._active_model,
            "active_mode": self._active_mode,
            "busy_mode": self._session_mode,
            "live_model": self.live_model,
            "quality_model": self.quality_model,
            "live_active": self.live_active,
            "live_timeout_sec": self.live_timeout_sec,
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
        await self._client.aclose()
