"""Job uploads, queue controls, results and downloads."""
from __future__ import annotations

import os
import sqlite3
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from core.job_catalog import listing, project
from core.job_models import JobError
from core.jobs import (
    InsufficientStorageError,
    JobManager,
    PayloadTooLargeError,
    ServiceShuttingDownError,
)
from core.translator import EndpointMismatchError, TranslatorBusyError
from routes.common import _read_json_body, ensure_not_shutting_down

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
    expected_instance_id: str | None = Query(None, max_length=64),
    source_lang: str | None = Query(None, max_length=20),
    target_lang: str | None = Query(None, max_length=20),
    declared_input_sha256: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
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
    if jobs.store and (expected_instance_id is not None or request.headers.get("origin")):
        if expected_instance_id != request.app.state.instance_id:
            raise JobError("STALE_INSTANCE")
    previous = jobs.by_request(client_request_id) if client_request_id else None
    try:
        created = await jobs.create_and_start_from_stream(
            filename=filename,
            stream_iter=request.stream(),
            content_length=content_length,
            mode=mode.strip().lower(),
            asr_mode=asr_mode.strip().lower(),
            use_glossary=glossary_flag,
            encoding=encoding.strip().lower(),
            client_request_id=client_request_id,
            expected_endpoint_sig=expected_endpoint_sig,
            source_lang=source_lang,
            target_lang=target_lang,
            declared_input_sha256=declared_input_sha256,
        )
        if not jobs.store:
            return created
        job = jobs._jobs[created["id"]]
        return JSONResponse(project(job, request.app.state.instance_id, detail=True),
                            status_code=200 if previous and job.status != "uploading" else 202)
    except (sqlite3.Error, OSError) as exc:
        raise JobError("STORAGE_WRITE_FAILED", status=500) from exc
    except ServiceShuttingDownError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PayloadTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except InsufficientStorageError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from exc
    except TranslatorBusyError as exc:
        raise JobError("TRANSLATOR_BUSY", str(exc)) from exc
    except EndpointMismatchError as exc:
        raise JobError("ENDPOINT_MISMATCH", str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/v1/jobs")
async def jobs_list(request: Request, limit: int = Query(50, ge=1, le=200),
                    cursor: str | None = None, archived: bool = False,
                    q: str | None = Query(None, max_length=120)):
    jobs = request.app.state.jobs
    if not jobs.store:
        return {"jobs": jobs.list_jobs(), **jobs.get_queue_stats()}
    return listing(jobs, request.app.state.instance_id, limit, cursor, archived, q=q)


def _job(request, jid):
    job = request.app.state.jobs._jobs.get(jid)
    if job is None:
        raise JobError("JOB_NOT_FOUND", status=404)
    return job


@router.get("/v1/jobs/by-request/{request_id}")
async def jobs_by_request(request: Request, request_id: str):
    job = request.app.state.jobs.by_request(request_id)
    if not job:
        raise JobError("JOB_NOT_FOUND", status=404)
    return project(job, request.app.state.instance_id, detail=True)


async def _control_body(request, *, single):
    ensure_not_shutting_down(request.app)
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise JobError("UNSUPPORTED_MEDIA_TYPE", status=415)
    body = await _read_json_body(request, max_bytes=4096)
    if not isinstance(body, dict) or set(body) - {
        "expected_instance_id", "expected_revision", "confirm_delete", "confirm_remote",
        "expected_endpoint_sig", "use_original_glossary",
    }:
        raise JobError("INVALID_ARGUMENT", status=400)
    if body.get("expected_instance_id") != request.app.state.instance_id:
        raise JobError("STALE_INSTANCE")
    if single and type(body.get("expected_revision")) is not int:
        raise JobError("INVALID_ARGUMENT", status=400)
    return body


@router.post("/v1/jobs/pause-all")
@router.post("/v1/jobs/cancel-all")
async def jobs_change_all(request: Request):
    jobs = request.app.state.jobs
    action = "pause" if request.url.path.endswith("/pause-all") else "cancel"
    if not jobs.store:
        return await jobs.change_all(action)
    await _control_body(request, single=False)
    data = await jobs.change_all(action)
    data.update(listing(jobs, request.app.state.instance_id, 50, None, False))
    return data


@router.get("/v1/jobs/{job_id}")
async def jobs_get(request: Request, job_id: str):
    job = _job(request, job_id)
    if not request.app.state.jobs.store:
        return job.to_dict()
    return project(job, request.app.state.instance_id, detail=True)


@router.get("/v1/jobs/{job_id}/compatibility")
async def jobs_compatibility(request: Request, job_id: str):
    jobs = request.app.state.jobs
    report = await jobs.compatibility(_job(request, job_id))
    return {"instance_id": request.app.state.instance_id, **report}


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
    if jobs.store:
        job = _job(request, job_id)
        data.update(instance_id=request.app.state.instance_id, result_revision=job.result_revision)
        if job.published_version:
            data.update(await jobs.store.call(jobs.store.items, job_id, offset, limit))
    return data


@router.post("/v1/jobs/{job_id}/cancel")
@router.post("/v1/jobs/{job_id}/pause")
@router.post("/v1/jobs/{job_id}/resume")
@router.post("/v1/jobs/{job_id}/retry-failed")
@router.post("/v1/jobs/{job_id}/archive")
@router.post("/v1/jobs/{job_id}/restore")
@router.delete("/v1/jobs/{job_id}")
async def jobs_control(request: Request, job_id: str):
    state = request.app.state
    jobs = state.jobs
    action = "delete" if request.method == "DELETE" else request.url.path.rsplit("/", 1)[-1]
    if not jobs.store and action == "cancel":
        _job(request, job_id)
        return jobs.cancel_job(job_id)
    body = await _control_body(request, single=True)
    if action == "delete":
        token = getattr(state, "admin_token", "")
        if not token or request.headers.get("x-pt-admin-token") != token:
            raise JobError("ADMIN_TOKEN_REQUIRED", status=403)
        if body.get("confirm_delete") is not True:
            raise JobError("INVALID_ARGUMENT", status=400)
    try:
        data = await jobs.change(
            job_id, action, revision=body["expected_revision"],
            expected_endpoint_sig=body.get("expected_endpoint_sig"),
            confirm_remote=body.get("confirm_remote") is True,
            use_original_glossary=body.get("use_original_glossary") is True,
        )
    except TranslatorBusyError as exc:
        raise JobError("TRANSLATOR_BUSY", str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise JobError("STORAGE_WRITE_FAILED", status=500) from exc
    if action == "delete":
        return JSONResponse({"instance_id": state.instance_id, **data},
                            status_code=202 if data.get("delete_pending") else 200)
    job = _job(request, job_id)
    pending = action in ("resume", "retry-failed") or job.status in ("pausing", "cancelling")
    return JSONResponse(project(job, state.instance_id, detail=True), status_code=202 if pending else 200)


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
    job = _job(request, job_id)
    if job.delete_pending:
        raise JobError("OUTPUT_NOT_FOUND", status=404)
    jobs.leases[job_id] = jobs.leases.get(job_id, 0) + 1

    def release():
        jobs.leases[job_id] -= 1
        if jobs.leases[job_id] == 0:
            del jobs.leases[job_id]

    class LeasedDownload(FileResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                release()

    try:
        found = await jobs.download(job_id, key, version)
        if found is None and jobs.store:
            rendered = await jobs.render_output(job_id, key, version)
            if rendered is not None:
                data, download_name = rendered
                encoded_name = quote(download_name, safe="")
                release()
                return Response(
                    content=data,
                    media_type="text/plain; charset=utf-8",
                    headers={
                        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
                        "X-Content-Type-Options": "nosniff",
                        "Cache-Control": "no-store",
                    },
                )
    except BaseException:
        release()
        raise
    if found is None:
        release()
        raise HTTPException(status_code=404, detail="找不到指定的輸出檔案")
    file_path, download_name = found
    encoded_name = quote(download_name, safe="")
    return LeasedDownload(
        path=file_path,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_name}",
            "X-Content-Type-Options": "nosniff",
        },
    )
