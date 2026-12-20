# -*- coding: utf-8 -*-
"""FastAPI local service (127.0.0.1) — M1 live routes + M2 translate/glossary/OpenAI shell + M3 file jobs."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from core import load_config, load_glossary, save_glossary, update_config
from core.asr import ASREngine
from core.gpu import get_gpu_telemetry_async
from core.jobs import (
    InsufficientStorageError,
    JobManager,
    PayloadTooLargeError,
    ServiceShuttingDownError,
)
from core.live import LivePipeline
from core.translator import (
    EndpointMismatchError,
    ModelSwitchError,
    Translator,
    TranslatorBusyError,
    TranslatorFatalError,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

_TRUSTED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_JSON_BYTES = 262_144
_MAX_GLOSSARY_ENTRIES = 2000
_MAX_GLOSSARY_TEXT_LEN = 200
_MAX_CHAT_MESSAGES = 64

_CHAT_MODEL_MAP = {
    "live": "live",
    "sakura": "live",
    "sakura-1.5b": "live",
    "sakura-1.5b:latest": "live",
    "quality": "quality",
    "galtransl": "quality",
    "galtransl-4b": "quality",
    "hf.co/sakurallm/galtransl-v4-4b-2601:q5_k_s": "quality",
}


def _parse_host_header(raw_host: str | None) -> tuple[str, int | None] | None:
    if not raw_host:
        return None
    value = raw_host.strip().lower()
    if not value or any(ch.isspace() for ch in value) or "/" in value or "@" in value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None
        hostname = value[1:end]
        rest = value[end + 1 :]
        if not rest:
            return hostname, None
        if not rest.startswith(":") or not rest[1:].isdecimal():
            return None
        port = int(rest[1:])
        return (hostname, port) if 1 <= port <= 65535 else None
    if value.count(":") > 1:
        return None
    if ":" in value:
        hostname, port_str = value.split(":", 1)
        if not port_str.isdecimal():
            return None
        port = int(port_str)
        return (hostname, port) if (hostname and 1 <= port <= 65535) else None
    return value, None


def _validate_local_request(headers: Any, scope: dict[str, Any], fallback_port: int) -> tuple[bool, str]:
    server = scope.get("server")
    server_port = int(server[1]) if (isinstance(server, (tuple, list)) and len(server) >= 2 and isinstance(server[1], int)) else fallback_port

    parsed_host = _parse_host_header(headers.get("host"))
    if parsed_host is None:
        return False, "Missing or invalid Host header"
    host_name, host_port = parsed_host
    if host_name not in _TRUSTED_HOSTS:
        return False, "Untrusted Host header"
    effective_host_port = host_port if host_port is not None else 80
    if effective_host_port != server_port:
        return False, "Untrusted Host port"

    origin = headers.get("origin")
    # Native clients (PySide6 overlay, PotPlayer, LunaTranslator, curl) omit Origin.
    if not origin:
        return True, ""

    parsed_origin = urlparse(origin.strip())
    if parsed_origin.scheme != "http":
        return False, "Untrusted Origin scheme"
    if parsed_origin.username is not None or parsed_origin.password is not None:
        return False, "Untrusted Origin credentials"
    if parsed_origin.path not in ("", "/") or parsed_origin.params or parsed_origin.query or parsed_origin.fragment:
        return False, "Invalid Origin header"
    origin_host = (parsed_origin.hostname or "").lower()
    if origin_host not in _TRUSTED_HOSTS:
        return False, "Untrusted Origin host"
    try:
        origin_port = parsed_origin.port if parsed_origin.port is not None else 80
    except ValueError:
        return False, "Invalid Origin port"
    if origin_port != server_port:
        return False, "Untrusted Origin port"
    return True, ""


async def _read_json_body(request: Request, max_bytes: int = _MAX_JSON_BYTES, allow_empty: bool = False) -> Any:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            declared = int(raw_len)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="無效的 Content-Length") from exc
        if declared > max_bytes:
            raise HTTPException(status_code=413, detail=f"請求內容超過 {max_bytes} 位元組上限")

    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HTTPException(status_code=413, detail=f"請求內容超過 {max_bytes} 位元組上限")

    if not buf or (allow_empty and not buf.strip()):
        if allow_empty:
            return None
        raise HTTPException(status_code=400, detail="請求內容不可為空")
    try:
        return json.loads(buf.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="無效的 JSON 內容") from exc


def _extract_message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    return ""


def _parse_bool_query(value: str | bool, name: str = "use_glossary") -> bool:
    if isinstance(value, bool):
        return value
    low = value.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise HTTPException(status_code=400, detail=f"{name} 必須是 true 或 false")


def create_app() -> FastAPI:
    initial_cfg = load_config()
    fallback_port = int(initial_cfg.get("server", {}).get("port", 18765))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg = load_config()
        asr_cfg = cfg["asr"]
        tr_cfg = cfg["translator"]

        asr = ASREngine(
            model_path=asr_cfg["model_path"],
            device=str(asr_cfg.get("device", "cpu")),
            compute_type=str(asr_cfg.get("compute_type", "int8")),
            cpu_threads=int(asr_cfg.get("cpu_threads", 8)),
            default_language=str(asr_cfg.get("language", "ja")),
            sensevoice_model_path=asr_cfg.get("sensevoice_model_path"),
            sensevoice_tokens_path=asr_cfg.get("sensevoice_tokens_path"),
            sensevoice_use_itn=bool(asr_cfg.get("sensevoice_use_itn", True)),
        )

        translator = Translator(
            ollama_base_url=str(tr_cfg.get("ollama_base_url", "http://127.0.0.1:11434")),
            live_model=str(tr_cfg.get("live_model", "sakura-1.5b:latest")),
            quality_model=str(
                tr_cfg.get("quality_model", "hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S")
            ),
            live_num_ctx=int(tr_cfg.get("live_num_ctx", 2048)),
            live_history_turns=int(tr_cfg.get("live_history_turns", 2)),
            live_timeout_sec=float(tr_cfg.get("live_timeout_sec", 2.5)),
            quality_num_ctx=int(tr_cfg.get("quality_num_ctx", 4096)),
            quality_history_turns=int(tr_cfg.get("quality_history_turns", 6)),
            quality_timeout_sec=float(tr_cfg.get("quality_timeout_sec", 45.0)),
            timeout_sec=float(tr_cfg.get("timeout_sec", 15.0)),
            opencc_config=str(tr_cfg.get("opencc_config", "s2twp")),
            keep_alive=str(tr_cfg.get("keep_alive", "10m")),
            profiles=tr_cfg.get("profiles"),
            live_profile=str(tr_cfg.get("live_profile", "local_sakura")),
            quality_profile=str(tr_cfg.get("quality_profile", "local_galtransl")),
            allow_insecure_local_remote=bool(tr_cfg.get("allow_insecure_local_remote", False)),
        )
        live = LivePipeline(cfg=cfg, asr=asr, translator=translator)
        jobs = JobManager(cfg=cfg, asr=asr, translator=translator)

        app.state.config = cfg
        app.state.asr = asr
        app.state.translator = translator
        app.state.live = live
        app.state.jobs = jobs
        app.state.instance_id = getattr(app.state, "expected_instance_id", None) or uuid.uuid4().hex[:12]
        app.state.admin_token = uuid.uuid4().hex
        app.state.shutting_down = bool(getattr(app.state, "shutting_down", False))
        app.state.overlay_callbacks = getattr(app.state, "overlay_callbacks", None)

        await translator.refresh_ps()
        try:
            yield
        finally:
            app.state.shutting_down = True
            await jobs.shutdown()
            await live.shutdown()
            await translator.close()

    app = FastAPI(title="PrivateTranslator Local Kernel", version="1.0.0", lifespan=lifespan)

    def _ensure_not_shutting_down() -> None:
        if getattr(app.state, "shutting_down", False):
            raise HTTPException(status_code=503, detail="服務正在關閉中")

    def _require_provider_admin(request: Request) -> None:
        raw_ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if raw_ct != "application/json":
            raise HTTPException(
                status_code=415,
                detail="此管理端點僅接受 Content-Type: application/json",
            )
        expected = getattr(app.state, "admin_token", "")
        supplied = request.headers.get("x-pt-admin-token") or ""
        if not expected or supplied != expected:
            raise HTTPException(
                status_code=403,
                detail="缺少或無效的本機管理憑證（請重新整理控制台）",
            )

    @app.middleware("http")
    async def local_origin_guard(request: Request, call_next):
        ok, reason = _validate_local_request(request.headers, request.scope, fallback_port)
        if not ok:
            return JSONResponse(status_code=403, content={"detail": reason})
        return await call_next(request)

    @app.get("/health")
    async def health():
        translator: Translator = app.state.translator
        asr: ASREngine = app.state.asr
        live: LivePipeline = app.state.live
        jobs: JobManager = app.state.jobs
        await translator.refresh_ps_if_stale(10.0)
        cb = getattr(app.state, "overlay_callbacks", None)
        asr_status = asr.get_status()
        tr_status = translator.get_status()
        vad_path = str(app.state.config.get("vad_live", {}).get("model_path", ""))
        return {
            "status": "ok",
            "app_id": "PrivateTranslator",
            "instance_id": getattr(app.state, "instance_id", ""),
            "api_version": "1.0",
            "shutting_down": bool(getattr(app.state, "shutting_down", False)),
            "overlay": {
                "available": cb is not None,
                "visible": bool(cb["is_visible"]()) if cb is not None else False,
                "click_through": bool(cb["is_click_through"]()) if (cb is not None and "is_click_through" in cb) else False,
            },
            "env": {
                "ollama_ok": tr_status.get("ollama_reachable") is True,
                "sensevoice_ok": bool(asr_status.get("sensevoice_ready")),
                "whisper_ok": bool(asr_status.get("whisper_ready")),
                "vad_ok": bool(vad_path and os.path.isfile(vad_path)),
            },
            "asr": asr_status,
            "translator": tr_status,
            "live": live.get_status(),
            "job": jobs.get_active_summary(),
        }

    @app.get("/v1/telemetry")
    async def telemetry_get():
        translator: Translator = app.state.translator
        gpu = await get_gpu_telemetry_async()
        return {
            "speed": translator.get_speed_telemetry(),
            "gpu": gpu,
        }

    @app.post("/v1/overlay/show")
    async def overlay_show():
        _ensure_not_shutting_down()
        cb = getattr(app.state, "overlay_callbacks", None)
        if cb is None:
            raise HTTPException(status_code=503, detail="目前以純後端模式執行，無桌面浮窗")
        cb["show"]()
        return {"ok": True, "available": True, "visible": True}

    @app.get("/v1/overlay/prefs")
    async def overlay_get_prefs():
        cb = getattr(app.state, "overlay_callbacks", None)
        if cb is not None and "get_prefs" in cb:
            return cb["get_prefs"]()
        ov = load_config().get("overlay", {})
        return {
            "style": str(ov.get("style", "card")) if ov.get("style") in ("card", "cinema") else "card",
            "theme": str(ov.get("theme", "yellow_white")) if ov.get("theme") in ("yellow_white", "cyan_yellow") else "yellow_white",
            "font_size": max(14, min(44, int(ov.get("font_size", 24)))),
            "opacity": max(0.0, min(0.98, float(ov.get("opacity", 0.86)))),
            "show_original": bool(ov.get("show_original", True)),
            "original_first": bool(ov.get("original_first", True)),
            "max_lines": max(1, min(8, int(ov.get("max_lines", 8)))),
            "font_family": str(ov.get("font_family", "Microsoft JhengHei UI")),
            "click_through": bool(cb["is_click_through"]()) if (cb is not None and "is_click_through" in cb) else False,
        }

    @app.put("/v1/overlay/prefs")
    async def overlay_put_prefs(request: Request):
        _ensure_not_shutting_down()
        body = await _read_json_body(request, max_bytes=8192)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="請求內容必須是 JSON 物件")

        valid_fonts = {"Microsoft JhengHei UI", "Noto Sans TC", "DFKai-SB", "Segoe UI"}
        updates: dict[str, Any] = {}
        if "style" in body:
            val = str(body["style"]).strip().lower()
            if val not in ("card", "cinema"):
                raise HTTPException(status_code=400, detail="style 僅支援 card 或 cinema")
            updates["style"] = val
        if "theme" in body:
            val = str(body["theme"]).strip().lower()
            if val not in ("yellow_white", "cyan_yellow"):
                raise HTTPException(status_code=400, detail="theme 僅支援 yellow_white 或 cyan_yellow")
            updates["theme"] = val
        if "font_size" in body:
            try:
                updates["font_size"] = max(14, min(44, int(body["font_size"])))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="font_size 必須是數字") from exc
        if "opacity" in body:
            try:
                updates["opacity"] = max(0.0, min(0.98, round(float(body["opacity"]), 2)))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="opacity 必須是數字") from exc
        if "show_original" in body:
            if not isinstance(body["show_original"], bool):
                raise HTTPException(status_code=400, detail="show_original 必須是布林值")
            updates["show_original"] = body["show_original"]
        if "original_first" in body:
            if not isinstance(body["original_first"], bool):
                raise HTTPException(status_code=400, detail="original_first 必須是布林值")
            updates["original_first"] = body["original_first"]
        if "max_lines" in body:
            try:
                updates["max_lines"] = max(1, min(8, int(body["max_lines"])))
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="max_lines 必須是數字") from exc
        if "font_family" in body:
            fam = str(body["font_family"]).strip()
            if fam not in valid_fonts:
                raise HTTPException(status_code=400, detail="不支援的字體名稱")
            updates["font_family"] = fam

        runtime_updates = dict(updates)
        if "click_through" in body:
            if not isinstance(body["click_through"], bool):
                raise HTTPException(status_code=400, detail="click_through 必須是布林值")
            if updates:
                raise HTTPException(
                    status_code=400,
                    detail="click_through 必須獨立更新，不可與其他外觀設定合併提交",
                )
            runtime_updates["click_through"] = body["click_through"]

        if updates:
            def _apply_cfg(cfg: dict) -> None:
                ov = cfg.setdefault("overlay", {})
                ov.update(updates)
            new_cfg = update_config(_apply_cfg)
            app.state.config = new_cfg

        cb = getattr(app.state, "overlay_callbacks", None)
        if cb is not None and "apply_prefs" in cb:
            try:
                if "click_through" in runtime_updates:
                    return await asyncio.to_thread(cb["apply_prefs"], runtime_updates)
                return cb["apply_prefs"](runtime_updates)
            except TimeoutError as exc:
                raise HTTPException(status_code=504, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"套用浮窗設定失敗：{exc}") from exc

        ov = load_config().get("overlay", {})
        return {
            "style": str(ov.get("style", "card")),
            "theme": str(ov.get("theme", "yellow_white")),
            "font_size": int(ov.get("font_size", 24)),
            "opacity": float(ov.get("opacity", 0.86)),
            "show_original": bool(ov.get("show_original", True)),
            "original_first": bool(ov.get("original_first", True)),
            "max_lines": int(ov.get("max_lines", 8)),
            "font_family": str(ov.get("font_family", "Microsoft JhengHei UI")),
            "click_through": bool(runtime_updates.get("click_through", False)),
        }

    # --- M1 Live Routes ---

    @app.post("/v1/live/start")
    async def live_start(request: Request):
        _ensure_not_shutting_down()
        expected_endpoint_sig: str | None = None
        expected_stop_gen: int | None = None
        expected_instance_id: str | None = None
        parsed = await _read_json_body(request, max_bytes=4096, allow_empty=True)
        if parsed is not None:
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=400, detail="請求內容必須是 JSON 物件")
            if "expected_endpoint_sig" in parsed and parsed["expected_endpoint_sig"] is not None:
                if not isinstance(parsed["expected_endpoint_sig"], str):
                    raise HTTPException(status_code=400, detail="expected_endpoint_sig 必須是字串")
                expected_endpoint_sig = parsed["expected_endpoint_sig"]
            if "expected_stop_gen" in parsed and parsed["expected_stop_gen"] is not None:
                val = parsed["expected_stop_gen"]
                if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                    raise HTTPException(status_code=400, detail="expected_stop_gen 必須是非負整數")
                expected_stop_gen = val
            if "expected_instance_id" in parsed and parsed["expected_instance_id"] is not None:
                if not isinstance(parsed["expected_instance_id"], str):
                    raise HTTPException(status_code=400, detail="expected_instance_id 必須是字串")
                expected_instance_id = parsed["expected_instance_id"]
        if expected_instance_id is not None:
            current_inst = str(getattr(app.state, "instance_id", ""))
            if current_inst and expected_instance_id != current_inst:
                raise HTTPException(status_code=409, detail="後端服務已重新啟動，請重新確認目前模型後再開始收音")
        live: LivePipeline = app.state.live
        try:
            return await live.start(
                expected_endpoint_sig=expected_endpoint_sig,
                expected_stop_gen=expected_stop_gen,
            )
        except (TranslatorBusyError, EndpointMismatchError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ModelSwitchError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to start live capture: {exc}") from exc

    @app.post("/v1/live/stop")
    async def live_stop():
        live: LivePipeline = app.state.live
        return await live.stop()

    @app.get("/v1/live/status")
    async def live_status():
        live: LivePipeline = app.state.live
        return live.get_status()

    @app.post("/v1/live/engine")
    async def live_set_engine(request: Request):
        _ensure_not_shutting_down()
        body = await _read_json_body(request, max_bytes=4096)
        if not isinstance(body, dict) or not isinstance(body.get("engine"), str):
            raise HTTPException(status_code=400, detail="請求必須包含 engine 字串欄位")
        live: LivePipeline = app.state.live
        try:
            return await live.set_asr_engine(body["engine"])
        except TranslatorBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Order A: Multi-Provider Management Routes (Ollama / Modal / OpenAI-compatible) ---

    @app.get("/v1/providers")
    async def providers_get():
        translator: Translator = app.state.translator
        return {
            **translator.get_providers_public(),
            "admin_token": getattr(app.state, "admin_token", ""),
        }

    @app.put("/v1/providers")
    async def providers_put(request: Request):
        _ensure_not_shutting_down()
        _require_provider_admin(request)
        body = await _read_json_body(request, max_bytes=262_144)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="請求內容必須是 JSON 物件")
        translator: Translator = app.state.translator
        api_keys = body.get("api_keys")
        if api_keys is not None and not isinstance(api_keys, dict):
            raise HTTPException(status_code=400, detail="api_keys 必須是物件")
        clear_keys = body.get("clear_api_keys")
        if clear_keys is not None and not isinstance(clear_keys, list):
            raise HTTPException(status_code=400, detail="clear_api_keys 必須是陣列")
        try:
            return translator.update_providers(
                live_profile=body.get("live_profile"),
                quality_profile=body.get("quality_profile"),
                profiles=body.get("profiles"),
                api_keys=api_keys,
                clear_api_keys=clear_keys,
                persist_cfg=app.state.config,
            )
        except TranslatorBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/v1/providers/test")
    async def providers_test(request: Request):
        _ensure_not_shutting_down()
        _require_provider_admin(request)
        body = await _read_json_body(request, max_bytes=65_536)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="請求內容必須是 JSON 物件")
        translator: Translator = app.state.translator
        profile_payload = body.get("profile") if "profile" in body else body.get("profile_id")
        if profile_payload is None:
            raise HTTPException(status_code=400, detail="請提供 profile 或 profile_id")
        override_key = body.get("api_key")
        if override_key is not None and not isinstance(override_key, str):
            raise HTTPException(status_code=400, detail="api_key 必須是字串")
        raw_key_mode = body.get("key_mode")
        if raw_key_mode is None:
            key_mode = "override" if (isinstance(override_key, str) and override_key.strip()) else "stored"
        elif isinstance(raw_key_mode, str):
            key_mode = raw_key_mode.strip().lower()
        else:
            raise HTTPException(status_code=400, detail="key_mode 必須是 stored、override 或 clear")
        if key_mode not in ("stored", "override", "clear"):
            raise HTTPException(status_code=400, detail="key_mode 必須是 stored、override 或 clear")
        return await translator.test_provider(
            profile_payload,
            key_mode=key_mode,
            override_api_key=override_key,
        )

    # --- M2 Glossary & Text Translation Routes ---

    @app.get("/v1/glossary")
    async def glossary_get():
        data = load_glossary()
        return {"glossary": data, "count": len(data)}

    @app.put("/v1/glossary")
    async def glossary_put(request: Request):
        body = await _read_json_body(request, max_bytes=262_144)
        raw_map = body.get("glossary") if isinstance(body, dict) and isinstance(body.get("glossary"), dict) else body
        if not isinstance(raw_map, dict):
            raise HTTPException(status_code=400, detail="術語表必須是 {原文: 譯名} JSON 物件")
        if len(raw_map) > _MAX_GLOSSARY_ENTRIES:
            raise HTTPException(status_code=400, detail=f"術語表不可超過 {_MAX_GLOSSARY_ENTRIES} 筆")
        for k, v in raw_map.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise HTTPException(status_code=400, detail="術語表的鍵與值必須都是字串")
            if len(k) > _MAX_GLOSSARY_TEXT_LEN or len(v) > _MAX_GLOSSARY_TEXT_LEN:
                raise HTTPException(status_code=400, detail=f"單筆術語長度不可超過 {_MAX_GLOSSARY_TEXT_LEN} 字元")
        saved = save_glossary(raw_map)
        return {"glossary": saved, "count": len(saved)}

    @app.post("/v1/translate")
    async def translate_endpoint(request: Request):
        _ensure_not_shutting_down()
        translator: Translator = app.state.translator
        body = await _read_json_body(request, max_bytes=262_144)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="請求內容必須是 JSON 物件")

        text = body.get("text", "")
        mode = str(body.get("mode", "quality")).strip().lower()
        context = body.get("context")
        use_glossary = body.get("use_glossary", True)
        if not isinstance(use_glossary, bool):
            raise HTTPException(status_code=400, detail="use_glossary 必須是布林值")

        source_lang = body.get("source_lang")
        eff_source_lang = "ja"
        if source_lang is not None:
            if not isinstance(source_lang, str):
                raise HTTPException(status_code=400, detail="source_lang 必須是字串")
            sl = source_lang.strip().lower()
            prof = translator.get_profile_for_mode(mode if mode in ("live", "quality") else "quality")
            allowed = ("ja", "ja-jp", "jp", "auto", "en", "ko", "zh") if prof.prompt_style == "general" else ("ja", "ja-jp", "jp")
            if sl not in allowed:
                hint = "若要翻譯非日語，請先於「模型設定 → 進階設定」切換提示詞風格為「通用多語」" if prof.prompt_style != "general" else "不支援的來源語言"
                raise HTTPException(status_code=400, detail=hint)
            eff_source_lang = sl

        expected_endpoint_sig = body.get("expected_endpoint_sig")
        if expected_endpoint_sig is not None and not isinstance(expected_endpoint_sig, str):
            raise HTTPException(status_code=400, detail="expected_endpoint_sig 必須是字串")

        if context is not None and not isinstance(context, list):
            raise HTTPException(status_code=400, detail="context 必須是陣列")

        try:
            return await translator.translate_text(
                text=text,
                mode=mode,
                context=context,
                use_glossary=use_glossary,
                is_disconnected=request.is_disconnected,
                source_lang=eff_source_lang,
                expected_endpoint_sig=expected_endpoint_sig,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (TranslatorBusyError, EndpointMismatchError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ModelSwitchError, TranslatorFatalError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"翻譯失敗：{exc}") from exc

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        """Minimal non-streaming OpenAI-compatible shell for third-party apps."""
        _ensure_not_shutting_down()
        translator: Translator = app.state.translator
        body = await _read_json_body(request, max_bytes=262_144)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        stream_flag = body.get("stream", False)
        if not isinstance(stream_flag, bool):
            raise HTTPException(status_code=400, detail="stream must be a boolean")
        if stream_flag:
            raise HTTPException(status_code=400, detail="Streaming (stream=true) is not supported")

        raw_model = str(body.get("model", "quality")).strip().lower()
        mode = _CHAT_MODEL_MAP.get(raw_model)
        if mode is None:
            raise HTTPException(status_code=400, detail=f"Unknown model '{raw_model}'. Use 'live' or 'quality'.")

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise HTTPException(status_code=400, detail="messages must be a non-empty list")
        if len(messages) > _MAX_CHAT_MESSAGES:
            raise HTTPException(status_code=400, detail=f"messages cannot exceed {_MAX_CHAT_MESSAGES} entries")

        last_user_idx = -1
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if isinstance(msg, dict) and msg.get("role") == "user":
                last_user_idx = idx
                break
        if last_user_idx < 0:
            raise HTTPException(status_code=400, detail="No user message found in messages")

        source_text = _extract_message_text(messages[last_user_idx].get("content")).strip()
        if not source_text:
            raise HTTPException(status_code=400, detail="User message content is empty")

        context: list[dict] = []
        pending_user: str | None = None
        for msg in messages[:last_user_idx]:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = _extract_message_text(msg.get("content")).strip()
            if role == "user" and content:
                pending_user = content
            elif role == "assistant" and content and pending_user:
                context.append({"ja": pending_user, "zh_tw": content})
                pending_user = None

        try:
            result = await translator.translate_text(
                text=source_text,
                mode=mode,
                context=context,
                use_glossary=True,
                is_disconnected=request.is_disconnected,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except TranslatorBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (ModelSwitchError, TranslatorFatalError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Translation failed: {exc}") from exc

        if result.get("failed_lines", 0) > 0:
            first_err = next(
                (str(ln.get("error") or "unknown") for ln in result.get("lines", []) if ln.get("ok") is False),
                "unknown",
            )
            raise HTTPException(
                status_code=502,
                detail=f"翻譯失敗（{result['failed_lines']} 句失敗）：{first_err}",
            )

        finish_reason = "length" if result.get("truncated") else "stop"
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": mode,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": result["zh_tw"]},
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    # --- M3 File Translation Job Routes (raw binary streaming body, zero multipart dep) ---

    @app.post("/v1/jobs", status_code=202)
    async def jobs_create(
        request: Request,
        filename: str = Query(..., min_length=1, max_length=255),
        mode: str = Query("quality"),
        asr_mode: str = Query("quality"),
        use_glossary: str = Query("true"),
        encoding: str = Query("auto"),
        client_request_id: str | None = Query(None, max_length=64),
        expected_endpoint_sig: str | None = Query(None, max_length=512),
    ):
        _ensure_not_shutting_down()
        content_type = (request.headers.get("content-type") or "").lower()
        if "multipart/form-data" in content_type:
            raise HTTPException(
                status_code=415,
                detail="請改用原始位元組串流上傳（Content-Type: application/octet-stream）並以 ?filename=... 傳遞檔名",
            )

        glossary_flag = _parse_bool_query(use_glossary, "use_glossary")
        raw_len = request.headers.get("content-length")
        content_length: int | None = None
        if raw_len is not None:
            try:
                content_length = int(raw_len)
                if content_length < 0:
                    raise ValueError("negative length")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="無效的 Content-Length") from exc

        jobs: JobManager = app.state.jobs
        try:
            return await jobs.create_and_start_from_stream(
                filename=filename,
                stream_iter=request.stream(),
                content_length=content_length,
                mode=mode.strip().lower(),
                asr_mode=asr_mode.strip().lower(),
                use_glossary=glossary_flag,
                encoding=encoding.strip().lower(),
                client_request_id=client_request_id,
                expected_endpoint_sig=expected_endpoint_sig,
            )
        except ServiceShuttingDownError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PayloadTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except InsufficientStorageError as exc:
            raise HTTPException(status_code=507, detail=str(exc)) from exc
        except (TranslatorBusyError, EndpointMismatchError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/jobs")
    async def jobs_list():
        jobs: JobManager = app.state.jobs
        return {"jobs": jobs.list_jobs(), **jobs.get_queue_stats()}

    @app.post("/v1/jobs/cancel-all")
    async def jobs_cancel_all():
        jobs: JobManager = app.state.jobs
        return jobs.cancel_all_jobs()

    @app.get("/v1/jobs/{job_id}")
    async def jobs_get(job_id: str):
        jobs: JobManager = app.state.jobs
        data = jobs.get_job(job_id)
        if data is None:
            raise HTTPException(status_code=404, detail="找不到指定的任務")
        return data

    @app.get("/v1/jobs/{job_id}/items")
    async def jobs_items(
        job_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=1000),
    ):
        jobs: JobManager = app.state.jobs
        data = jobs.get_job_items(job_id, offset=offset, limit=limit)
        if data is None:
            raise HTTPException(status_code=404, detail="找不到指定的任務")
        return data

    @app.post("/v1/jobs/{job_id}/cancel")
    async def jobs_cancel(job_id: str):
        jobs: JobManager = app.state.jobs
        data = jobs.cancel_job(job_id)
        if data is None:
            raise HTTPException(status_code=404, detail="找不到指定的任務")
        return data

    @app.post("/v1/jobs/{job_id}/open-folder")
    async def jobs_open_folder(job_id: str):
        jobs: JobManager = app.state.jobs
        folder = jobs.get_output_dir(job_id)
        if folder is None:
            raise HTTPException(status_code=404, detail="找不到指定的任務輸出資料夾")
        try:
            os.startfile(str(folder))  # type: ignore[attr-defined]
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"無法開啟資料夾：{exc}") from exc
        return {"ok": True, "path": str(folder)}

    @app.get("/v1/jobs/{job_id}/download/{key}")
    async def jobs_download(job_id: str, key: str):
        jobs: JobManager = app.state.jobs
        found = jobs.get_download_file(job_id, key)
        if found is None:
            raise HTTPException(status_code=404, detail="找不到指定的輸出檔案")
        file_path, download_name = found
        encoded_name = quote(download_name, safe="")
        return FileResponse(
            path=file_path,
            media_type="text/plain; charset=utf-8",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
                "X-Content-Type-Options": "nosniff",
            },
        )

    # --- Pure Read-Only Caption Broadcast WS ---

    @app.websocket("/v1/captions")
    async def captions_ws(websocket: WebSocket):
        ok, _reason = _validate_local_request(websocket.headers, websocket.scope, fallback_port)
        if not ok:
            await websocket.close(code=1008)
            return

        await websocket.accept()
        live: LivePipeline = app.state.live
        sub_q = live.subscribe()

        async def _sender() -> None:
            while True:
                msg = await sub_q.get()
                await websocket.send_json(msg)

        async def _receiver() -> None:
            try:
                while True:
                    msg = await websocket.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
            except (WebSocketDisconnect, RuntimeError):
                pass

        sender_task = asyncio.create_task(_sender())
        receiver_task = asyncio.create_task(_receiver())
        try:
            done, _pending = await asyncio.wait(
                {sender_task, receiver_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    logger.debug("WS /v1/captions closed: %r", exc)
        finally:
            for task in (sender_task, receiver_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sender_task, receiver_task, return_exceptions=True)
            live.unsubscribe(sub_q)

    @app.get("/", include_in_schema=False)
    def console_redirect():
        return RedirectResponse("/control/")

    web = Path(__file__).resolve().parent / "ui" / "web"
    app.mount("/control", StaticFiles(directory=web, html=True), name="control")

    return app


app = create_app()
