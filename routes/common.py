"""Request guards shared by the application and route modules."""
import json
from typing import Any

from fastapi import FastAPI, HTTPException, Request


def ensure_not_shutting_down(app: FastAPI) -> None:
    if getattr(app.state, "shutting_down", False):
        raise HTTPException(status_code=503, detail="服務正在關閉中")


async def _read_json_body(request: Request, max_bytes: int = 262_144, allow_empty: bool = False) -> Any:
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
