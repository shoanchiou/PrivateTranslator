# -*- coding: utf-8 -*-
"""Unified translation provider registry, endpoint-bound secrets, SSRF guard, prompt builder, and streaming transports."""
from __future__ import annotations

import asyncio
import copy
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from core import PROJECT_ROOT, update_config

logger = logging.getLogger(__name__)

SECRETS_PATH = PROJECT_ROOT / "secrets.local.json"
VALID_PROVIDER_KINDS = frozenset({"ollama", "openai_compat"})
VALID_PROMPT_STYLES = frozenset({"sakura", "galtransl", "general"})
VALID_KEY_MODES = frozenset({"stored", "override", "clear"})
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,48}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/=]{4,}")
_AUTH_HEADER_RE = re.compile(r"(?i)\bAuthorization\s*[:=]\s*[^\r\n,;\"']+")

MAX_RESPONSE_BYTES = 262_144
MAX_SSE_LINE_CHARS = 32_768
MAX_ERROR_SNIPPET_CHARS = 300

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

GENERAL_SYS = (
    "你是一位專業的翻譯人員，請將輸入的原文自然、準確地翻譯成簡體中文"
    "（後續會統一轉換為台灣繁體中文），嚴格遵守提供的術語表與上下文，"
    "僅輸出譯文，不添加任何解釋、標註或多餘換行。"
)

DEFAULT_PROFILES: list[dict[str, Any]] = [
    {
        "id": "local_sakura",
        "name": "本機 Sakura-1.5B（即時／快速）",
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
        "name": "本機 GalTransl-4B（精翻）",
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
        "name": "Modal Serverless GPU（$30/月）",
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
        "name": "自訂遠端 API（OpenAI-compatible）",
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

# --- Typed Provider Errors ---


class ProviderError(RuntimeError):
    """Base error for provider transport and validation failures."""


class ProviderAuthError(ProviderError):
    """Authentication/authorization error (HTTP 401/403) — MUST NOT trigger local fallback."""


class ProviderClientError(ProviderError):
    """Client/config/SSRF/redirect error (HTTP 400/404/4xx) — MUST NOT trigger local fallback."""


class ProviderTransientError(ProviderError):
    """Transient transport/availability error (connect/timeout/429/5xx) — eligible for local fallback."""


class ProviderStreamError(ProviderTransientError):
    """Incomplete, corrupt, or oversized streaming response."""


class RunawayLoopError(RuntimeError):
    """Internal signal raised when streaming output enters a runaway repetition loop."""

    def __init__(self, partial: str) -> None:
        super().__init__("模型輸出出現重複迴圈")
        self.partial = partial


class ModelSwitchError(RuntimeError):
    """Raised when unloading a previous model from VRAM cannot be confirmed (HTTP 503)."""


# --- Redaction & URL / SSRF Security Helpers ---


def mask_api_key(api_key: str | None) -> str:
    if not api_key:
        return ""
    if len(api_key) >= 6:
        return "****" + api_key[-4:]
    return "****"


def redact_secrets(text: str, known_secrets: Iterable[str] = ()) -> str:
    out = str(text or "")
    for secret in known_secrets:
        s = (secret or "").strip()
        if s and len(s) >= 4:
            out = out.replace(s, "[REDACTED]")
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _AUTH_HEADER_RE.sub("Authorization: [REDACTED]", out)
    return out


def allow_local_remote_enabled(config_flag: bool = False) -> bool:
    if config_flag:
        return True
    env_val = os.environ.get("PT_ALLOW_LOCAL_REMOTE", "").strip().lower()
    return env_val in ("1", "true", "yes")


def _parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        return None


def _is_loopback_host(hostname: str) -> bool:
    low = hostname.strip().lower()
    if low in _LOOPBACK_HOSTS:
        return True
    ip = _parse_ip_literal(low)
    return ip is not None and ip.is_loopback


def normalize_base_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        return cleaned.rstrip("/")
    host_fmt = f"[{host}]" if ":" in host else host
    port = parsed.port
    default_port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    netloc = f"{host_fmt}:{port}" if (port is not None and port != default_port) else host_fmt
    path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{netloc}{path}"


def validate_provider_url(
    url: str,
    kind: str,
    allow_empty: bool = False,
    allow_insecure_local_remote: bool = False,
) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("端點網址不可為空")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in cleaned):
        raise ValueError("端點網址不可包含空白或控制字元")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"端點網址僅支援 http:// 或 https://：{cleaned}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"端點網址缺少主機名稱：{cleaned}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("端點網址不可內嵌帳號密碼，請改填 API Key / Bearer Token")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError("端點網址不可包含查詢參數或 fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("端點網址通訊埠無效") from exc

    norm = normalize_base_url(cleaned)

    if kind == "ollama":
        if not _is_loopback_host(host):
            raise ValueError("本機 Ollama 端點僅允許 loopback（127.0.0.1 / localhost / ::1）")
        return norm

    # openai_compat SSRF hardening
    is_local_allowed = allow_local_remote_enabled(allow_insecure_local_remote)
    if _is_loopback_host(host):
        if not is_local_allowed:
            raise ValueError("遠端端點預設禁止連線 loopback（若為本機測試請啟用 allow_insecure_local_remote）")
        return norm

    if parsed.scheme != "https":
        raise ValueError("遠端 OpenAI-compatible 端點預設僅允許 HTTPS 連線")

    ip = _parse_ip_literal(host)
    if ip is not None and not ip.is_global:
        raise ValueError(f"遠端端點禁止連線非公開 IP 位址：{host}")

    return norm


def validate_base_url(url: str, allow_empty: bool = False) -> str:
    """Backward-compatible wrapper validating an OpenAI-compatible URL with default strict rules."""
    return validate_provider_url(url, kind="openai_compat", allow_empty=allow_empty)


async def assert_safe_remote_destination(
    url: str,
    allow_insecure_local_remote: bool = False,
) -> str:
    """Validate URL AND verify all DNS-resolved IPs are safe before initiating outbound connection."""
    try:
        norm = validate_provider_url(
            url,
            kind="openai_compat",
            allow_empty=False,
            allow_insecure_local_remote=allow_insecure_local_remote,
        )
    except ValueError as exc:
        raise ProviderClientError(str(exc)) from exc

    parsed = urlparse(norm)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    local_opt_in = allow_local_remote_enabled(allow_insecure_local_remote)

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ProviderTransientError(f"無法解析遠端主機 {host}：{exc}") from exc

    if not infos:
        raise ProviderTransientError(f"遠端主機 {host} 無可用解析位址")

    host_is_loopback = _is_loopback_host(host)
    for info in infos:
        raw_ip = info[4][0]
        # Strip IPv6 zone id if present.
        raw_ip = raw_ip.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ProviderClientError(f"遠端解析到無效 IP 位址：{raw_ip}") from exc
        if host_is_loopback and local_opt_in:
            if not ip.is_loopback:
                raise ProviderClientError(f"本機測試端點解析到非 loopback 位址：{raw_ip}")
        else:
            if not ip.is_global:
                raise ProviderClientError(f"已阻擋連線至非公開網路位址（{host} -> {raw_ip}）")
    return norm


def resolve_chat_completions_url(
    base_url: str,
    allow_insecure_local_remote: bool = False,
) -> str:
    clean = validate_provider_url(
        base_url,
        kind="openai_compat",
        allow_empty=False,
        allow_insecure_local_remote=allow_insecure_local_remote,
    )
    if clean.endswith("/chat/completions"):
        return clean
    if clean.endswith("/v1"):
        return clean + "/chat/completions"
    return clean + "/v1/chat/completions"


# --- Profile Dataclass & Endpoint-Bound Secret Storage ---


def is_japanese_lang(source_lang: str | None) -> bool:
    return (source_lang or "ja").strip().lower() in ("", "ja", "ja-jp", "jp")


def _validate_remote_finish_reason(finish_reason: str | None) -> str:
    fr = (str(finish_reason).strip().lower() if finish_reason is not None else "")
    if fr in ("stop", "length"):
        return fr
    if fr == "content_filter":
        raise ProviderClientError("遠端模型觸發內容過濾（content_filter），已保留原文")
    if not fr:
        raise ProviderStreamError("遠端串流缺少有效的 finish_reason")
    raise ProviderClientError(f"遠端回傳非翻譯終止狀態（finish_reason={fr}）")


@dataclass(slots=True)
class ProviderProfile:
    id: str
    name: str
    kind: str  # "ollama" | "openai_compat"
    base_url: str
    model: str
    prompt_style: str = "sakura"  # "sakura" | "galtransl" | "general"
    timeout_sec: float = 45.0
    live_timeout_sec: float = 4.0
    num_ctx: int = 4096
    fallback_to_local: bool = True
    builtin: bool = False

    def endpoint_signature(self) -> str:
        return f"{self.kind}:{self.id}:{normalize_base_url(self.base_url)}"

    def supports_language(self, source_lang: str | None = "ja") -> bool:
        if self.prompt_style == "general":
            return True
        return is_japanese_lang(source_lang)

    def to_config_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self, api_key: str | None = None) -> dict[str, Any]:
        data = asdict(self)
        data["has_api_key"] = bool(api_key)
        data["api_key_hint"] = mask_api_key(api_key)
        return data

    @classmethod
    def from_dict(
        cls,
        raw: dict[str, Any],
        allow_empty_url: bool = True,
        allow_insecure_local_remote: bool = False,
    ) -> "ProviderProfile":
        if not isinstance(raw, dict):
            raise ValueError("profile 設定必須是物件")
        pid = str(raw.get("id") or "").strip()
        if not _SAFE_ID_RE.match(pid):
            raise ValueError(f"無效的 profile id：{pid!r}（僅限英數、底線、連字號）")
        name = str(raw.get("name") or pid).strip()[:80]
        kind = str(raw.get("kind") or "openai_compat").strip().lower()
        if kind not in VALID_PROVIDER_KINDS:
            raise ValueError(f"不支援的引擎類型：{kind}")
        prompt_style = str(raw.get("prompt_style") or "sakura").strip().lower()
        if prompt_style not in VALID_PROMPT_STYLES:
            raise ValueError(f"不支援的提示詞風格：{prompt_style}")
        raw_url = str(raw.get("base_url") or "")
        base_url = validate_provider_url(
            raw_url,
            kind=kind,
            allow_empty=(allow_empty_url or kind == "openai_compat"),
            allow_insecure_local_remote=allow_insecure_local_remote,
        )
        model = str(raw.get("model") or "").strip()[:160]
        if not model:
            raise ValueError(f"引擎「{name}」的模型名稱不可為空")
        timeout_sec = max(2.0, min(300.0, float(raw.get("timeout_sec", 45.0))))
        live_timeout_sec = max(0.5, min(60.0, float(raw.get("live_timeout_sec", 4.0))))
        num_ctx = max(512, min(32768, int(raw.get("num_ctx", 4096))))
        fallback_to_local = bool(raw.get("fallback_to_local", kind == "openai_compat"))
        builtin = bool(raw.get("builtin", False))
        return cls(
            id=pid,
            name=name,
            kind=kind,
            base_url=base_url,
            model=model,
            prompt_style=prompt_style,
            timeout_sec=timeout_sec,
            live_timeout_sec=live_timeout_sec,
            num_ctx=num_ctx,
            fallback_to_local=fallback_to_local,
            builtin=builtin,
        )


def default_profiles() -> list[ProviderProfile]:
    return [ProviderProfile.from_dict(copy.deepcopy(item)) for item in DEFAULT_PROFILES]


def _load_secret_bindings(
    path: Path,
    profiles: dict[str, ProviderProfile] | None = None,
) -> dict[str, dict[str, str]]:
    """Load v2 endpoint-bound secrets, migrating v1 plain {id: key} only when profile URL is known."""
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}

    bindings: dict[str, dict[str, str]] = {}
    if isinstance(raw.get("bindings"), dict):
        for pid, entry in raw["bindings"].items():
            if not isinstance(pid, str) or not isinstance(entry, dict):
                continue
            key = str(entry.get("api_key") or "").strip()
            kind = str(entry.get("kind") or "").strip().lower()
            base_url = normalize_base_url(str(entry.get("base_url") or ""))
            if key and kind in VALID_PROVIDER_KINDS and base_url:
                bindings[pid.strip()] = {
                    "api_key": key,
                    "kind": kind,
                    "base_url": base_url,
                }
        return bindings

    # Backward-compatible read of v1 {"api_keys": {profile_id: key}}
    legacy = raw.get("api_keys") if isinstance(raw.get("api_keys"), dict) else raw
    for pid, val in legacy.items():
        if not isinstance(pid, str) or not isinstance(val, str):
            continue
        key = val.strip()
        p = pid.strip()
        prof = profiles.get(p) if profiles else None
        if key and prof is not None and prof.base_url:
            bindings[p] = {
                "api_key": key,
                "kind": prof.kind,
                "base_url": normalize_base_url(prof.base_url),
            }
    return bindings


def _save_secret_bindings(bindings: dict[str, dict[str, str]], path: Path) -> None:
    cleaned: dict[str, dict[str, str]] = {}
    for pid, entry in bindings.items():
        if not isinstance(pid, str) or not isinstance(entry, dict):
            continue
        key = str(entry.get("api_key") or "").strip()
        kind = str(entry.get("kind") or "").strip().lower()
        base_url = normalize_base_url(str(entry.get("base_url") or ""))
        if key and kind in VALID_PROVIDER_KINDS and base_url:
            cleaned[pid.strip()] = {
                "api_key": key,
                "kind": kind,
                "base_url": base_url,
            }
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_text(
            json.dumps({"version": 2, "bindings": cleaned}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if tmp_path.is_file():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def load_provider_secrets(path: str | os.PathLike[str] | None = None) -> dict[str, str]:
    """Compatibility helper returning {profile_id: api_key} view."""
    s_path = Path(path) if path is not None else SECRETS_PATH
    bindings = _load_secret_bindings(s_path, profiles=None)
    return {pid: entry["api_key"] for pid, entry in bindings.items()}


def save_provider_secrets(secrets: dict[str, str], path: str | os.PathLike[str] | None = None) -> None:
    """Compatibility helper persisting plain key dict in v2 envelope with placeholder empty-safe check."""
    s_path = Path(path) if path is not None else SECRETS_PATH
    tmp_path = s_path.with_name(f"{s_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    cleaned = {
        str(k).strip(): str(v).strip()
        for k, v in secrets.items()
        if isinstance(k, str) and isinstance(v, str) and str(k).strip() and str(v).strip()
    }
    try:
        tmp_path.write_text(
            json.dumps({"api_keys": cleaned}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, s_path)
    except BaseException:
        try:
            if tmp_path.is_file():
                tmp_path.unlink()
        except OSError:
            pass
        raise


class ProfileRegistry:
    """Single source of truth for provider profiles, active mode bindings, and endpoint-bound secrets."""

    def __init__(
        self,
        profiles: list[dict[str, Any]] | None = None,
        live_profile: str = "local_sakura",
        quality_profile: str = "local_galtransl",
        secrets_path: str | os.PathLike[str] | None = None,
        allow_insecure_local_remote: bool = False,
        fallback_ollama_base_url: str = "http://127.0.0.1:11434",
        fallback_live_model: str = "sakura-1.5b:latest",
        fallback_quality_model: str = "hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S",
        fallback_live_num_ctx: int = 2048,
        fallback_live_timeout_sec: float = 2.5,
        fallback_quality_num_ctx: int = 4096,
        fallback_quality_timeout_sec: float = 45.0,
        fallback_timeout_sec: float = 15.0,
    ) -> None:
        self.secrets_path = Path(secrets_path) if secrets_path is not None else SECRETS_PATH
        self.allow_insecure_local_remote = bool(allow_insecure_local_remote)
        self._fallback_ollama_base_url = normalize_base_url(fallback_ollama_base_url) or "http://127.0.0.1:11434"
        self._profiles: dict[str, ProviderProfile] = {}

        source_profiles = profiles if profiles else DEFAULT_PROFILES
        for item in source_profiles:
            try:
                prof = ProviderProfile.from_dict(
                    item,
                    allow_empty_url=True,
                    allow_insecure_local_remote=self.allow_insecure_local_remote,
                )
                self._profiles[prof.id] = prof
            except Exception as exc:
                logger.warning("Skipping invalid provider profile %r: %r", item, exc)

        if not self._profiles:
            for item in DEFAULT_PROFILES:
                prof = ProviderProfile.from_dict(
                    copy.deepcopy(item),
                    allow_empty_url=True,
                    allow_insecure_local_remote=self.allow_insecure_local_remote,
                )
                self._profiles[prof.id] = prof

        # When caller passes NO explicit profiles list (e.g. unit tests constructing Translator directly),
        # honor the constructor's explicit local model / URL / timeout args on built-in local profiles.
        if profiles is None:
            if "local_sakura" in self._profiles:
                ls = self._profiles["local_sakura"]
                ls.base_url = self._fallback_ollama_base_url
                ls.model = fallback_live_model
                ls.num_ctx = int(fallback_live_num_ctx)
                ls.live_timeout_sec = max(0.5, float(fallback_live_timeout_sec))
                ls.timeout_sec = max(2.0, float(fallback_timeout_sec))
            if "local_galtransl" in self._profiles:
                lg = self._profiles["local_galtransl"]
                lg.base_url = self._fallback_ollama_base_url
                lg.model = fallback_quality_model
                lg.num_ctx = int(fallback_quality_num_ctx)
                lg.timeout_sec = max(2.0, float(fallback_quality_timeout_sec))

        # A3 safety: if requested profile is missing, NEVER silently pick an arbitrary remote profile.
        self.live_profile_id = (
            live_profile
            if live_profile in self._profiles
            else self._safe_default_local_id("live")
        )
        self.quality_profile_id = (
            quality_profile
            if quality_profile in self._profiles
            else self._safe_default_local_id("quality")
        )
        self._bindings: dict[str, dict[str, str]] = _load_secret_bindings(
            self.secrets_path,
            profiles=self._profiles,
        )

    def _safe_default_local_id(self, mode: str) -> str:
        preferred = "local_galtransl" if mode == "quality" else "local_sakura"
        if preferred in self._profiles and self._profiles[preferred].kind == "ollama":
            return preferred
        for pid, prof in self._profiles.items():
            if prof.kind == "ollama":
                return pid
        return preferred

    def all_profiles(self) -> list[ProviderProfile]:
        return list(self._profiles.values())

    def get_profile(self, profile_id: str) -> ProviderProfile | None:
        return self._profiles.get(profile_id)

    def get_local_fallback_profile(self, mode: str = "live", source_lang: str = "ja") -> ProviderProfile | None:
        preferred = "local_galtransl" if mode == "quality" else "local_sakura"
        prof = self._profiles.get(preferred)
        if prof is not None and prof.kind == "ollama" and prof.supports_language(source_lang):
            return prof
        for p in self._profiles.values():
            if p.kind == "ollama" and p.supports_language(source_lang):
                return p
        return None

    def get_profile_for_mode(self, mode: str) -> ProviderProfile:
        pid = self.quality_profile_id if mode == "quality" else self.live_profile_id
        prof = self._profiles.get(pid)
        if prof is not None:
            return prof
        local = self.get_local_fallback_profile(mode)
        if local is not None:
            return local
        raise ProviderClientError(f"找不到可用的本機備援引擎（mode={mode}）")

    def get_bound_api_key(self, profile: ProviderProfile) -> str | None:
        if profile.kind != "openai_compat":
            return None
        norm_url = normalize_base_url(profile.base_url)
        if not norm_url:
            return None
        entry = self._bindings.get(profile.id)
        if entry is None:
            return None
        if entry.get("kind") != profile.kind or entry.get("base_url") != norm_url:
            return None
        return entry.get("api_key") or None

    def all_known_secrets(self) -> tuple[str, ...]:
        return tuple(e["api_key"] for e in self._bindings.values() if e.get("api_key"))

    def resolve_test_api_key(
        self,
        prof: ProviderProfile,
        key_mode: str = "stored",
        override_api_key: str | None = None,
    ) -> str | None:
        mode = (key_mode or "stored").strip().lower()
        if mode not in VALID_KEY_MODES:
            raise ValueError(f"無效的 key_mode：{key_mode!r}（僅支援 stored、override、clear）")
        if mode == "clear":
            return None
        if mode == "override":
            key = (override_api_key or "").strip()
            if not key:
                raise ValueError("key_mode 為 override 時必須提供非空的 api_key")
            return key
        # mode == "stored": strictly verify profile ID + kind + normalized base_url match saved binding.
        saved = self._profiles.get(prof.id)
        entry = self._bindings.get(prof.id)
        if entry is None:
            return None
        norm_url = normalize_base_url(prof.base_url)
        if (
            saved is None
            or saved.kind != prof.kind
            or normalize_base_url(saved.base_url) != norm_url
            or entry.get("kind") != prof.kind
            or entry.get("base_url") != norm_url
        ):
            raise ProviderClientError(
                "端點網址或引擎類型已變更，禁止沿用舊金鑰；請重新輸入 API Key 或選擇清除金鑰"
            )
        return entry.get("api_key") or None

    def is_managed_ollama_model(
        self,
        name: str | None,
        match_fn: Callable[[str | None, str], bool],
        base_url: str | None = None,
    ) -> bool:
        if not name:
            return False
        target_url = normalize_base_url(base_url) if base_url else None
        for prof in self._profiles.values():
            if prof.kind != "ollama":
                continue
            if target_url is not None and normalize_base_url(prof.base_url) != target_url:
                continue
            if match_fn(name, prof.model):
                return True
        return False

    def get_public_view(self) -> dict[str, Any]:
        return {
            "live_profile": self.live_profile_id,
            "quality_profile": self.quality_profile_id,
            "allow_insecure_local_remote": self.allow_insecure_local_remote,
            "profiles": [
                p.to_public_dict(self.get_bound_api_key(p))
                for p in self._profiles.values()
            ],
        }

    def update(
        self,
        live_profile: str | None = None,
        quality_profile: str | None = None,
        profiles: list[dict[str, Any]] | None = None,
        api_keys: dict[str, str] | None = None,
        clear_api_keys: list[str] | None = None,
        persist_config: bool = False,
        config_target: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        new_profiles = copy.deepcopy(self._profiles)
        if profiles is not None:
            if not isinstance(profiles, list) or not profiles:
                raise ValueError("profiles 必須是非空陣列")
            parsed: dict[str, ProviderProfile] = {}
            for raw in profiles:
                prof = ProviderProfile.from_dict(
                    raw,
                    allow_empty_url=True,
                    allow_insecure_local_remote=self.allow_insecure_local_remote,
                )
                parsed[prof.id] = prof
            new_profiles = parsed

        new_live_id = (
            live_profile.strip()
            if isinstance(live_profile, str) and live_profile.strip()
            else self.live_profile_id
        )
        new_quality_id = (
            quality_profile.strip()
            if isinstance(quality_profile, str) and quality_profile.strip()
            else self.quality_profile_id
        )
        if new_live_id not in new_profiles:
            raise ValueError(f"找不到指定的即時字幕引擎：{new_live_id}")
        if new_quality_id not in new_profiles:
            raise ValueError(f"找不到指定的精翻／檔案引擎：{new_quality_id}")

        # Build endpoint-bound secrets: drop keys when profile removed, cleared, or endpoint/kind changed.
        clear_set = {
            pid.strip() for pid in (clear_api_keys or []) if isinstance(pid, str) and pid.strip()
        }
        new_bindings: dict[str, dict[str, str]] = {}
        for pid, entry in self._bindings.items():
            if pid in clear_set:
                continue
            np = new_profiles.get(pid)
            if np is None or np.kind != "openai_compat":
                continue
            norm_url = normalize_base_url(np.base_url)
            if not norm_url:
                continue
            if entry.get("kind") == np.kind and entry.get("base_url") == norm_url:
                new_bindings[pid] = copy.deepcopy(entry)

        if api_keys:
            for pid, val in api_keys.items():
                if not isinstance(pid, str) or not isinstance(val, str):
                    continue
                clean_id = pid.strip()
                clean_key = val.strip()
                if not clean_key:
                    continue
                np = new_profiles.get(clean_id)
                if np is None:
                    raise ValueError(f"無法為不存在的設定檔設定金鑰：{clean_id}")
                norm_url = normalize_base_url(np.base_url)
                if not norm_url:
                    raise ValueError(f"引擎「{np.name}」尚未填入端點網址，無法綁定 API Key")
                new_bindings[clean_id] = {
                    "api_key": clean_key,
                    "kind": np.kind,
                    "base_url": norm_url,
                }

        # Atomic two-file commit with rollback on config write failure.
        had_old_secrets = self.secrets_path.is_file()
        old_secrets_bytes = self.secrets_path.read_bytes() if had_old_secrets else None

        _save_secret_bindings(new_bindings, self.secrets_path)
        try:
            if persist_config:
                ls = new_profiles.get("local_sakura")
                lg = new_profiles.get("local_galtransl")
                serialized_profiles = [p.to_config_dict() for p in new_profiles.values()]

                def _mutate_cfg(cfg: dict[str, Any]) -> None:
                    tr_cfg = cfg.setdefault("translator", {})
                    tr_cfg["live_profile"] = new_live_id
                    tr_cfg["quality_profile"] = new_quality_id
                    tr_cfg["profiles"] = serialized_profiles
                    if ls is not None and ls.kind == "ollama":
                        tr_cfg["live_model"] = ls.model
                        tr_cfg["live_timeout_sec"] = ls.live_timeout_sec
                        tr_cfg["live_num_ctx"] = ls.num_ctx
                        tr_cfg["ollama_base_url"] = ls.base_url
                    if lg is not None and lg.kind == "ollama":
                        tr_cfg["quality_model"] = lg.model
                        tr_cfg["quality_timeout_sec"] = lg.timeout_sec
                        tr_cfg["quality_num_ctx"] = lg.num_ctx

                updated_cfg = update_config(_mutate_cfg)
                if config_target is not None:
                    config_target["translator"] = copy.deepcopy(updated_cfg["translator"])
        except BaseException:
            # Roll back secrets file so secrets.local.json and config.json stay consistent.
            try:
                if had_old_secrets and old_secrets_bytes is not None:
                    tmp = self.secrets_path.with_name(
                        f"{self.secrets_path.name}.{os.getpid()}.rollback.tmp"
                    )
                    tmp.write_bytes(old_secrets_bytes)
                    os.replace(tmp, self.secrets_path)
                elif self.secrets_path.is_file():
                    self.secrets_path.unlink()
            except OSError as rb_exc:
                logger.error("Failed to roll back secrets file: %r", rb_exc)
            raise

        # Commit in-memory state strictly AFTER disk writes succeed.
        self._profiles = new_profiles
        self._bindings = new_bindings
        self.live_profile_id = new_live_id
        self.quality_profile_id = new_quality_id
        return self.get_public_view()


# --- Unified PromptBuilder ---


class PromptBuilder:
    """Single shared prompt/message builder for sakura, galtransl, and general multilingual styles."""

    @staticmethod
    def build_messages(
        style: str,
        text: str,
        history: list[tuple[str, str]] | deque[tuple[str, str]] | None,
        matched_glossary: list[tuple[str, str]],
        max_turns: int,
        char_budget: int,
    ) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
        effective_hist = list(history)[-max_turns:] if (history and max_turns > 0) else []
        while True:
            if style == "general":
                messages = PromptBuilder._general_messages(text, effective_hist, matched_glossary)
            elif style == "galtransl":
                messages = PromptBuilder._galtransl_messages(text, effective_hist, matched_glossary)
            else:
                messages = PromptBuilder._sakura_messages(text, effective_hist, matched_glossary)
            total_chars = sum(len(m["content"]) for m in messages)
            if total_chars <= char_budget or not effective_hist:
                return messages, effective_hist
            effective_hist = effective_hist[1:]

    @staticmethod
    def _sakura_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [{"role": "system", "content": SAKURA_SYS}]
        for src, dst in hist:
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
                + text.strip()
            )
        else:
            user_content = "将下面的日文文本翻译成中文：" + text.strip()
        messages.append({"role": "user", "content": user_content})
        return messages

    @staticmethod
    def _galtransl_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        parts: list[str] = []
        recent = [
            f"{src}\n{dst}"
            for src, dst in hist
            if (src or "").strip() and (dst or "").strip()
        ]
        if recent:
            parts.append("历史翻译：\n" + "\n".join(recent))
        if matched_glossary:
            gloss_block = "\n".join(f"{src}->{dst}" for src, dst in matched_glossary)
            parts.append("参考以下术语表（可为空，格式为src->dst #备注）：\n" + gloss_block)
            parts.append(
                "根据以上术语表的对应关系和备注，结合历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + text.strip()
            )
        else:
            parts.append(
                "根据以上历史剧情和上下文，将下面的文本从日文翻译成简体中文：\n"
                + text.strip()
            )
        return [
            {"role": "system", "content": GALTRANSL_SYS},
            {"role": "user", "content": "\n\n".join(parts)},
        ]

    @staticmethod
    def _general_messages(
        text: str,
        hist: list[tuple[str, str]],
        matched_glossary: list[tuple[str, str]],
    ) -> list[dict[str, str]]:
        messages: list[dict[str, str]] = [{"role": "system", "content": GENERAL_SYS}]
        for src, dst in hist:
            s = (src or "").strip()
            d = (dst or "").strip()
            if s and d:
                messages.append({"role": "user", "content": "請翻譯以下文字：\n" + s})
                messages.append({"role": "assistant", "content": d})
        if matched_glossary:
            gloss_lines = "\n".join(f"{s} -> {d}" for s, d in matched_glossary)
            user_content = f"術語表（請嚴格遵守）：\n{gloss_lines}\n\n請翻譯以下文字：\n{text.strip()}"
        else:
            user_content = "請翻譯以下文字：\n" + text.strip()
        messages.append({"role": "user", "content": user_content})
        return messages


def build_general_messages(
    text: str,
    history: deque[tuple[str, str]] | list[tuple[str, str]] | None,
    matched_glossary: list[tuple[str, str]],
    max_turns: int = 4,
    char_budget: int = 1600,
) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
    """Compatibility helper delegating to PromptBuilder."""
    return PromptBuilder.build_messages("general", text, history, matched_glossary, max_turns, char_budget)


# --- HTTP Status Classification Helper ---


def _classify_http_error(status: int, body: str, label: str, known_secrets: Iterable[str]) -> ProviderError:
    snippet = redact_secrets(body, known_secrets)[:MAX_ERROR_SNIPPET_CHARS]
    msg = f"{label} HTTP {status}: {snippet}"
    if status in (401, 403):
        return ProviderAuthError(msg)
    if 300 <= status < 400:
        return ProviderClientError(f"{label} 已拒絕重新導向（HTTP {status}）")
    if status in (408, 429) or status >= 500:
        return ProviderTransientError(msg)
    return ProviderClientError(msg)


# --- Streaming Providers ---


class OpenAICompatibleProvider:
    """Hardened async streaming client for OpenAI-compatible HTTPS endpoints (Modal, vLLM, APIs)."""

    def __init__(self, allow_insecure_local_remote: bool = False) -> None:
        self.allow_insecure_local_remote = bool(allow_insecure_local_remote)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=8.0),
            follow_redirects=False,
            trust_env=False,
        )

    async def stream_chat(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        messages: list[dict[str, str]],
        options: dict[str, Any] | None = None,
        timeout: float = 45.0,
        on_partial: Callable[[str], None] | None = None,
        check_loop: Callable[[str], bool] | None = None,
        transform_partial: Callable[[str], str] | None = None,
        loop_error_factory: Callable[[str], Exception] | None = None,
        known_secrets: Iterable[str] = (),
    ) -> tuple[str, str | None, float | None]:
        secrets = tuple(s for s in (*known_secrets, api_key or "") if s)
        norm_base = await assert_safe_remote_destination(
            base_url,
            allow_insecure_local_remote=self.allow_insecure_local_remote,
        )
        endpoint = resolve_chat_completions_url(
            norm_base,
            allow_insecure_local_remote=self.allow_insecure_local_remote,
        )
        opts = options or {}
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if "temperature" in opts:
            payload["temperature"] = opts["temperature"]
        if "top_p" in opts:
            payload["top_p"] = opts["top_p"]
        if "num_predict" in opts:
            payload["max_tokens"] = opts["num_predict"]
        if "max_tokens" in opts:
            payload["max_tokens"] = opts["max_tokens"]

        t0 = time.perf_counter()
        ttft_ms: float | None = None
        parts: list[str] = []
        buf = ""
        finish_reason: str | None = None
        saw_done = False
        total_bytes = 0
        last_emit = 0.0
        last_loop_check_len = 0
        eff_timeout = max(0.5, float(timeout))

        try:
            async with asyncio.timeout(eff_timeout):
                async with self._client.stream(
                    "POST",
                    endpoint,
                    json=payload,
                    headers=headers,
                    timeout=httpx.Timeout(eff_timeout, connect=min(8.0, eff_timeout)),
                ) as resp:
                    if 300 <= resp.status_code < 400:
                        raise _classify_http_error(resp.status_code, "", "遠端", secrets)
                    if resp.status_code >= 400:
                        raw_err = await resp.aread()
                        body = raw_err[:2048].decode("utf-8", errors="replace")
                        raise _classify_http_error(resp.status_code, body, "遠端", secrets)

                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/event-stream" not in ctype and "application/json" in ctype:
                        raw_bytes = await resp.aread()
                        if len(raw_bytes) > MAX_RESPONSE_BYTES:
                            raise ProviderStreamError("遠端 JSON 回應超過大小上限")
                        try:
                            data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError as exc:
                            raise ProviderStreamError(f"遠端 JSON 格式錯誤：{exc}") from exc
                        if not isinstance(data, dict):
                            raise ProviderStreamError("遠端 JSON 回應格式錯誤")
                        if data.get("error"):
                            err = data["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            raise ProviderTransientError(redact_secrets(f"遠端錯誤：{msg}", secrets))
                        choices = data.get("choices") or []
                        if not choices:
                            raise ProviderStreamError("遠端回傳缺少 choices")
                        choice = choices[0]
                        message = choice.get("message") or {}
                        text = str(message.get("content") or "")
                        ttft_ms = (time.perf_counter() - t0) * 1000.0 if text else None
                        fr = _validate_remote_finish_reason(choice.get("finish_reason"))
                        return text, fr, ttft_ms

                    async for raw_line in resp.aiter_lines():
                        total_bytes += len(raw_line.encode("utf-8", errors="replace")) + 1
                        if total_bytes > MAX_RESPONSE_BYTES:
                            raise ProviderStreamError("遠端串流回應超過大小上限")
                        if len(raw_line) > MAX_SSE_LINE_CHARS:
                            raise ProviderStreamError("遠端串流單行長度超過上限")
                        if not raw_line:
                            continue
                        line = raw_line.strip()
                        if (
                            not line
                            or line.startswith(":")
                            or line.startswith("event:")
                            or line.startswith("id:")
                            or line.startswith("retry:")
                        ):
                            continue
                        if line.startswith("data:"):
                            data_str = line[5:].strip()
                        else:
                            # Reject unexpected bare non-SSE junk loudly.
                            raise ProviderStreamError("遠端串流格式錯誤（缺少 data: 前綴）")
                        if data_str == "[DONE]":
                            saw_done = True
                            break
                        try:
                            data = json.loads(data_str)
                        except json.JSONDecodeError as exc:
                            raise ProviderStreamError(f"遠端 SSE JSON 解析失敗：{exc}") from exc
                        if not isinstance(data, dict):
                            raise ProviderStreamError("遠端 SSE 區塊必須是 JSON 物件")
                        if data.get("error"):
                            err = data["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            raise ProviderTransientError(redact_secrets(f"遠端錯誤：{msg}", secrets))
                        choices = data.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        delta_obj = choice.get("delta") or {}
                        delta = delta_obj.get("content")
                        if delta is None and isinstance(choice.get("message"), dict):
                            delta = choice["message"].get("content")
                        if isinstance(delta, str) and delta:
                            if ttft_ms is None:
                                ttft_ms = (time.perf_counter() - t0) * 1000.0
                            parts.append(delta)
                            buf = "".join(parts)
                            if check_loop is not None and len(buf) >= 24 and (len(buf) - last_loop_check_len) >= 8:
                                last_loop_check_len = len(buf)
                                if check_loop(buf):
                                    if loop_error_factory is not None:
                                        raise loop_error_factory(buf)
                                    raise RunawayLoopError(buf)
                            if on_partial is not None and buf.strip():
                                now = time.perf_counter()
                                if (now - last_emit) >= 0.05:
                                    out_partial = transform_partial(buf) if transform_partial is not None else buf
                                    if out_partial:
                                        try:
                                            on_partial(out_partial)
                                        except Exception:
                                            pass
                                        last_emit = now
                        fr = choice.get("finish_reason")
                        if fr is not None:
                            finish_reason = str(fr)
                            break

            if not saw_done and finish_reason is None:
                raise ProviderStreamError("遠端串流提前中斷（未收到 [DONE] 或有效 finish_reason）")
            validated_fr = _validate_remote_finish_reason(finish_reason)
            return buf, validated_fr, ttft_ms
        except (ProviderError, RunawayLoopError):
            raise
        except TimeoutError as exc:
            raise ProviderTransientError(f"遠端請求逾時 ({eff_timeout:.1f}s)") from exc
        except httpx.HTTPError as exc:
            raise ProviderTransientError(redact_secrets(f"遠端連線錯誤：{exc}", secrets)) from exc

    async def close(self) -> None:
        await self._client.aclose()


# Backward-compatible class name alias
OpenAICompatClient = OpenAICompatibleProvider


class OllamaProvider:
    """Loopback-only Ollama transport with strict done=true stream verification and safe VRAM helpers."""

    def __init__(self, base_url: str = "http://127.0.0.1:11434", timeout_sec: float = 15.0) -> None:
        self._default_base_url = validate_provider_url(base_url, kind="ollama", allow_empty=False)
        self._default_timeout = float(timeout_sec)
        self._clients: dict[str, httpx.AsyncClient] = {}
        self.reachable: bool | None = None

    def _get_client(self, base_url: str | None = None) -> httpx.AsyncClient:
        target = validate_provider_url(base_url or self._default_base_url, kind="ollama", allow_empty=False)
        client = self._clients.get(target)
        if client is None:
            client = httpx.AsyncClient(
                base_url=target,
                timeout=httpx.Timeout(self._default_timeout, connect=5.0),
                follow_redirects=False,
                trust_env=False,
            )
            self._clients[target] = client
        return client

    def set_default_base_url(self, base_url: str) -> None:
        norm = validate_provider_url(base_url, kind="ollama", allow_empty=False)
        self._default_base_url = norm

    async def refresh_ps_fresh(self, base_url: str | None = None) -> list[dict[str, Any]]:
        client = self._get_client(base_url)
        resp = await client.get("/api/ps", timeout=3.0)
        resp.raise_for_status()
        data = resp.json()
        self.reachable = True
        models: list[dict[str, Any]] = []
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
        return models

    async def unload_model(self, model_name: str, base_url: str | None = None) -> bool:
        if not model_name:
            return True
        try:
            client = self._get_client(base_url)
            resp = await client.post(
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

    async def post_chat(
        self,
        payload: dict[str, Any],
        timeout: float | None = None,
        base_url: str | None = None,
    ) -> tuple[str, str | None]:
        req_timeout = self._default_timeout if timeout is None else float(timeout)
        client = self._get_client(base_url)
        resp = await client.post("/api/chat", json=payload, timeout=req_timeout)
        if resp.status_code >= 400:
            raise _classify_http_error(resp.status_code, resp.text[:500], "Ollama", ())
        data = resp.json()
        if data.get("error"):
            raise ProviderTransientError(f"Ollama error: {data['error']}")
        if data.get("done") is False:
            raise ProviderStreamError("Ollama 回應未完成（done=false）")
        msg = data.get("message") or {}
        return str(msg.get("content", "")), data.get("done_reason")

    async def stream_chat(
        self,
        payload: dict[str, Any],
        timeout: float | None = None,
        base_url: str | None = None,
        on_partial: Callable[[str], None] | None = None,
        check_loop: Callable[[str], bool] | None = None,
        transform_partial: Callable[[str], str] | None = None,
        loop_error_factory: Callable[[str], Exception] | None = None,
    ) -> tuple[str, str | None, float | None]:
        req_timeout = max(0.5, self._default_timeout if timeout is None else float(timeout))
        stream_payload = {**payload, "stream": True}
        client = self._get_client(base_url)

        t0 = time.perf_counter()
        ttft_ms: float | None = None
        parts: list[str] = []
        buf = ""
        done_reason: str | None = None
        saw_done = False
        total_bytes = 0
        last_emit = 0.0
        last_loop_check_len = 0

        try:
            async with asyncio.timeout(req_timeout):
                async with client.stream("POST", "/api/chat", json=stream_payload, timeout=req_timeout) as resp:
                    if resp.status_code >= 400:
                        raw_err = await resp.aread()
                        body = raw_err[:2048].decode("utf-8", errors="replace")
                        raise _classify_http_error(resp.status_code, body, "Ollama", ())
                    async for raw_line in resp.aiter_lines():
                        total_bytes += len(raw_line.encode("utf-8", errors="replace")) + 1
                        if total_bytes > MAX_RESPONSE_BYTES:
                            raise ProviderStreamError("Ollama 串流回應超過大小上限")
                        if not raw_line:
                            continue
                        try:
                            data = json.loads(raw_line)
                        except json.JSONDecodeError as exc:
                            raise ProviderStreamError(f"Ollama 串流 JSON 解析失敗：{exc}") from exc
                        if not isinstance(data, dict):
                            raise ProviderStreamError("Ollama 串流區塊必須是 JSON 物件")
                        if data.get("error"):
                            raise ProviderTransientError(f"Ollama error: {data['error']}")
                        msg = data.get("message") or {}
                        delta = str(msg.get("content", ""))
                        if delta:
                            if ttft_ms is None:
                                ttft_ms = (time.perf_counter() - t0) * 1000.0
                            parts.append(delta)
                            buf = "".join(parts)
                            if check_loop is not None and len(buf) >= 24 and (len(buf) - last_loop_check_len) >= 8:
                                last_loop_check_len = len(buf)
                                if check_loop(buf):
                                    if loop_error_factory is not None:
                                        raise loop_error_factory(buf)
                                    raise RunawayLoopError(buf)
                            if on_partial is not None and not data.get("done") and buf.strip():
                                now = time.perf_counter()
                                if (now - last_emit) >= 0.05:
                                    out_partial = transform_partial(buf) if transform_partial is not None else buf
                                    if out_partial:
                                        try:
                                            on_partial(out_partial)
                                        except Exception:
                                            pass
                                        last_emit = now
                        if data.get("done") is True:
                            saw_done = True
                            done_reason = data.get("done_reason")
                            break

            if not saw_done:
                raise ProviderStreamError("Ollama 串流提前中斷（未收到 done=true）")
            if done_reason not in (None, "", "stop", "length"):
                raise ProviderStreamError(f"Ollama 異常終止狀態（done_reason={done_reason}）")
            self.reachable = True
            return buf, done_reason, ttft_ms
        except (ProviderError, RunawayLoopError):
            raise
        except TimeoutError as exc:
            raise ProviderTransientError(f"Ollama 請求逾時 ({req_timeout:.1f}s)") from exc
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.ConnectError):
                self.reachable = False
            raise ProviderTransientError(f"Ollama 連線錯誤：{exc}") from exc

    async def close(self) -> None:
        for client in self._clients.values():
            try:
                await client.aclose()
            except Exception:
                pass
        self._clients.clear()
