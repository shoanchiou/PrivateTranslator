"""Job uploads, queue controls, results and downloads."""
from __future__ import annotations

import os
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse

from core.jobs import (
    InsufficientStorageError,
    JobManager,
    PayloadTooLargeError,
    ServiceShuttingDownError,
)
from core.translator import EndpointMismatchError, TranslatorBusyError
from routes.common import ensure_not_shutting_down

router = APIRouter()


def _parse_bool_query(value: str | bool, name: str = "use_glossary") -> bool:
    if isinstance(value, bool):
        return value
    low = value.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    raise HTTPException(status_code=400, detail=f"{name} 必須是 true 或 false")


@router.post("/v1/jobs", status_code=202)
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
    ensure_not_shutting_down(request.app)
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

    jobs: JobManager = request.app.state.jobs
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


@router.get("/v1/jobs")
async def jobs_list(request: Request):
    jobs: JobManager = request.app.state.jobs
    return {"jobs": jobs.list_jobs(), **jobs.get_queue_stats()}


@router.post("/v1/jobs/cancel-all")
async def jobs_cancel_all(request: Request):
    jobs: JobManager = request.app.state.jobs
    return jobs.cancel_all_jobs()


@router.get("/v1/jobs/{job_id}")
async def jobs_get(request: Request, job_id: str):
    jobs: JobManager = request.app.state.jobs
    data = jobs.get_job(job_id)
    if data is None:
        raise HTTPException(status_code=404, detail="找不到指定的任務")
    return data


@router.get("/v1/jobs/{job_id}/items")
async def jobs_items(
    request: Request,
    job_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=1000),
):
    jobs: JobManager = request.app.state.jobs
    data = jobs.get_job_items(job_id, offset=offset, limit=limit)
    if data is None:
        raise HTTPException(status_code=404, detail="找不到指定的任務")
    return data


@router.post("/v1/jobs/{job_id}/cancel")
async def jobs_cancel(request: Request, job_id: str):
    jobs: JobManager = request.app.state.jobs
    data = jobs.cancel_job(job_id)
    if data is None:
        raise HTTPException(status_code=404, detail="找不到指定的任務")
    return data


@router.post("/v1/jobs/{job_id}/open-folder")
async def jobs_open_folder(request: Request, job_id: str):
    jobs: JobManager = request.app.state.jobs
    folder = jobs.get_output_dir(job_id)
    if folder is None:
        raise HTTPException(status_code=404, detail="找不到指定的任務輸出資料夾")
    try:
        os.startfile(str(folder))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"無法開啟資料夾：{exc}") from exc
    return {"ok": True, "path": str(folder)}


@router.get("/v1/jobs/{job_id}/download/{key}")
async def jobs_download(request: Request, job_id: str, key: str, version: int | None = Query(None, ge=1)):
    jobs: JobManager = request.app.state.jobs
    found = await jobs.download(job_id, key, version)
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
