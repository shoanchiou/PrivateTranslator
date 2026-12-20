# -*- coding: utf-8 -*-
"""Cached, non-blocking NVIDIA GPU telemetry via nvidia-smi (zero console flash on Windows)."""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

_CACHE_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_CACHE_AT = 0.0
_CACHE_TTL = 2.5
_CACHE_VALUE: dict[str, Any] = {"available": False}


def _probe_nvidia_smi() -> dict[str, Any]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"available": False}

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=1.5,
            creationflags=creationflags,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"available": False}

        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 4:
            return {"available": False}

        name = parts[0]
        gpu_util = max(0, min(100, int(round(float(parts[1])))))
        vram_used = max(0, int(round(float(parts[2]))))
        vram_total = max(1, int(round(float(parts[3]))))
        vram_pct = round(min(100.0, (vram_used / vram_total) * 100.0), 1)
        temp_c: int | None = None
        if len(parts) >= 5:
            try:
                temp_c = int(round(float(parts[4])))
            except ValueError:
                temp_c = None

        return {
            "available": True,
            "name": name,
            "gpu_util_pct": gpu_util,
            "vram_used_mb": vram_used,
            "vram_total_mb": vram_total,
            "vram_pct": vram_pct,
            "temp_c": temp_c,
        }
    except Exception:
        return {"available": False}


def get_gpu_telemetry() -> dict[str, Any]:
    global _CACHE_AT, _CACHE_TTL, _CACHE_VALUE
    now = time.monotonic()
    with _CACHE_LOCK:
        if _CACHE_AT > 0.0 and (now - _CACHE_AT) < _CACHE_TTL:
            return dict(_CACHE_VALUE)

    with _PROBE_LOCK:
        now = time.monotonic()
        with _CACHE_LOCK:
            if _CACHE_AT > 0.0 and (now - _CACHE_AT) < _CACHE_TTL:
                return dict(_CACHE_VALUE)

        result = _probe_nvidia_smi()
        with _CACHE_LOCK:
            _CACHE_VALUE = result
            _CACHE_AT = time.monotonic()
            _CACHE_TTL = 2.5 if result.get("available") else 30.0
            return dict(_CACHE_VALUE)


async def get_gpu_telemetry_async() -> dict[str, Any]:
    return await asyncio.to_thread(get_gpu_telemetry)
