# -*- coding: utf-8 -*-
"""In-memory file translation job manager with raw stream uploads, cooperative cancellation, and atomic output commits."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from core import PROJECT_ROOT
from core.asr import ASREngine
from core.job_catalog import delete_registered
from core.job_contract import load_document
from core.job_checkpoints import restore
from core.job_executor import JobExecutor
from core.job_exports import (
    build_export_specs,
    build_format_specs_for_source,
    commit_tmp_files,
    safe_rmdir_if_empty,
    safe_unlink,
    write_bytes,
)
from core.job_files import RESERVED, canonical, digest, replace
from core.job_policy import check_policy, glossary, make_policy, new_policy_version, read_snapshot, snapshot
from core.job_store import JobStore
from core.job_models import (
    JobError,
    ACTIVE_STATUSES,
    ERROR_LOG_LIMIT,
    PREVIEW_LIMIT,
    TERMINAL_STATUSES,
    InsufficientStorageError,
    JobRecord,
    PayloadTooLargeError,
    ServiceShuttingDownError,
)
from core.subtitles import ALLOWED_ENCODINGS, render_document
from core.translator import EndpointMismatchError, Translator

logger = logging.getLogger(__name__)

MEDIA_EXTS = frozenset({".mp3", ".wav", ".mp4", ".mkv"})
SUBTITLE_EXTS = frozenset({".srt", ".vtt", ".lrc"})
TEXT_EXTS = frozenset({".txt"})
ALL_EXTS = MEDIA_EXTS | SUBTITLE_EXTS | TEXT_EXTS

MAX_TEXT_BYTES = 20 * 1024 * 1024
MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024
MAX_JOBS_MEMORY = 50
MAX_QUEUED_JOBS = 20
UPLOAD_CHUNK_TIMEOUT_SEC = 30.0
MIN_FREE_DISK_BYTES = 64 * 1024 * 1024

_SAFE_STEM_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _sanitize_stem(filename: str) -> str:
    base = Path(filename.replace("\\", "/")).name
    stem = Path(base).stem.strip().strip(".")
    stem = _SAFE_STEM_RE.sub("_", stem)[:80].strip(" _.")
    if RESERVED.match(stem):
        stem = "_" + stem
    return stem or "output"


def _clean_display_name(filename: str) -> str:
    base = Path(filename.replace("\\", "/")).name.strip()
    return base[:160] or "upload"


class JobManager:
    """Manages a FIFO batch queue of file-translation jobs with disk outputs under output/{job_id}/."""

    def __init__(
        self,
        cfg: dict,
        asr: ASREngine,
        translator: Translator,
        output_root: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.asr = asr
        self.translator = translator
        self.output_root = Path(output_root) if output_root is not None else (PROJECT_ROOT / "output")
        self._jobs: dict[str, JobRecord] = {}
        self.capacity = MAX_QUEUED_JOBS + 1
        self.leases: dict[str, int] = {}
        self._active_job_id: str | None = None
        self._active_task: asyncio.Task | None = None
        self._worker_task: asyncio.Task | None = None
        self._session_token: str | None = None
        self._uploading_ids: set[str] = set()
        self._queue: deque[tuple[JobRecord, Path]] = deque()
        self._shutting_down = False
        self._media_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-job")
        self._executor = JobExecutor(cfg, asr, translator, self._media_executor)

        self.store: JobStore | None = None
        self._control_lock = asyncio.Lock()
        self._executor.lock = self._control_lock
        self._inflight_uploads = 0
        self._uploads_done = asyncio.Event()
        self._uploads_done.set()

    async def initialize(self) -> None:
        """Enable persistence at service startup before any work is accepted."""
        if self.store or self._jobs:
            raise RuntimeError("Manager already in use")
        store = JobStore(self.output_root)
        self._jobs = await store.initialize()
        self.store = self._executor.store = store

    async def _save(self, job, publish=False):
        if self.store:
            await self.store.save(job, publish)

    def _ensure_job_session(self) -> str:
        if self._session_token is None:
            self._session_token = self.translator.acquire_session("job")
        return self._session_token

    def _maybe_release_session(self) -> None:
        if (
            not self._uploading_ids
            and self._active_job_id is None
            and not self._queue
            and self._session_token is not None
        ):
            token = self._session_token
            self._session_token = None
            self.translator.release_session(token)

    def _trim_history(self) -> None:
        if self.store or len(self._jobs) <= MAX_JOBS_MEMORY:
            return
        # Evict oldest finished jobs from memory only; never delete user files on disk.
        finished_ids = [
            jid
            for jid, rec in sorted(self._jobs.items(), key=lambda kv: kv[1].created_at)
            if rec.status in TERMINAL_STATUSES
        ]
        for jid in finished_ids:
            if len(self._jobs) <= MAX_JOBS_MEMORY:
                break
            self._jobs.pop(jid, None)

    def get_active_summary(self) -> dict[str, Any] | None:
        if self._active_job_id is not None:
            rec = self._jobs.get(self._active_job_id)
            if rec is not None and rec.status not in TERMINAL_STATUSES and not rec._publishing:
                return rec.to_summary()
        for jid in self._uploading_ids:
            rec = self._jobs.get(jid)
            if rec is not None and rec.status not in TERMINAL_STATUSES and not rec._publishing:
                return rec.to_summary()
        for rec, _path in self._queue:
            if rec.status not in TERMINAL_STATUSES:
                return rec.to_summary()
        return None

    def get_queue_stats(self) -> dict[str, int]:
        active_count = 0
        if self._active_job_id is not None:
            rec = self._jobs.get(self._active_job_id)
            if rec is not None and rec.status not in TERMINAL_STATUSES and not rec._publishing:
                active_count = 1
        return {
            "active_count": active_count,
            "queued_count": len(self._queue),
            "uploading_count": len(self._uploading_ids),
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        recs = sorted(self._jobs.values(), key=lambda r: r.created_at_ms, reverse=True)[:MAX_JOBS_MEMORY]
        return [r.to_summary() for r in recs]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        rec = self._jobs.get(job_id)
        return rec.to_dict() if rec is not None else None

    def get_output_dir(self, job_id: str) -> Path | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        if self.store:
            if rec.delete_pending or not rec._file_map:
                return None
            folder = self.store.output_path(job_id, rec.published_version)
            return folder if folder.is_dir() else None
        resolved = Path(rec.output_dir).resolve()
        expected_root = self.output_root.resolve()
        if resolved.parent != expected_root or not resolved.is_dir():
            return None
        return resolved

    def get_job_items(self, job_id: str, offset: int = 0, limit: int = 200) -> dict[str, Any] | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        safe_offset = max(0, int(offset))
        safe_limit = max(1, min(1000, int(limit)))
        total = len(rec._items)
        chunk = rec._items[safe_offset : safe_offset + safe_limit]
        return {
            "job_id": rec.id,
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": (safe_offset + len(chunk)) < total,
            "unit_label": rec.unit_label,
            "items": chunk,
        }

    @staticmethod
    def _signal_cancel(rec: JobRecord) -> None:
        rec._cancel_event.set()
        loop = rec._loop
        evt = rec._cancel_async_event
        if loop is not None and evt is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass

    def _cleanup_queued_record(self, rec: JobRecord, input_path: Path) -> None:
        if rec.status in TERMINAL_STATUSES:
            return
        if not self.store:
            self._safe_unlink(input_path)
            self._safe_rmdir_if_empty(Path(rec.output_dir))
        rec.transition("cancelled")
        rec.error = None
        rec.finished_at = time.monotonic()

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        if rec.status in TERMINAL_STATUSES or rec._publishing:
            return rec.to_dict()
        if rec.status in ("paused", "interrupted"):
            rec.transition("cancelled")
            return rec.to_dict()
        if rec.status == "queued":
            remaining: deque[tuple[JobRecord, Path]] = deque()
            removed_path: Path | None = None
            while self._queue:
                q_rec, q_path = self._queue.popleft()
                if q_rec.id == job_id and removed_path is None:
                    removed_path = q_path
                else:
                    remaining.append((q_rec, q_path))
            self._queue = remaining
            if removed_path is not None:
                self._cleanup_queued_record(rec, removed_path)
            else:
                rec.transition("cancelled")
                rec.error = None
                rec.finished_at = time.monotonic()
            self._maybe_release_session()
            return rec.to_dict()
        self._signal_cancel(rec)
        rec.transition("cancelling")
        # Do NOT release the translator session token here; _run_worker finally releases after full cleanup.
        return rec.to_dict()

    def cancel_all_jobs(self) -> dict[str, Any]:
        cancelled_ids: list[str] = []
        while self._queue:
            q_rec, q_path = self._queue.popleft()
            if q_rec.status not in TERMINAL_STATUSES:
                self._cleanup_queued_record(q_rec, q_path)
                cancelled_ids.append(q_rec.id)
        for jid in list(self._uploading_ids):
            rec = self._jobs.get(jid)
            if rec is not None and rec.status not in TERMINAL_STATUSES and not rec._publishing:
                self._signal_cancel(rec)
                rec.transition("cancelling")
                cancelled_ids.append(jid)
        if self._active_job_id is not None:
            rec = self._jobs.get(self._active_job_id)
            if rec is not None and rec.status not in TERMINAL_STATUSES and not rec._publishing:
                self._signal_cancel(rec)
                rec.transition("cancelling")
                if rec.id not in cancelled_ids:
                    cancelled_ids.append(rec.id)
        self._maybe_release_session()
        return {"cancelled_ids": cancelled_ids, "jobs": self.list_jobs(), **self.get_queue_stats()}

    async def download(self, jid, key, version=None):
        job = self._jobs.get(jid)
        if not job or job.delete_pending:
            return None
        if job.status == "legacy":
            entry = job._file_map.get(key)
            if entry and self.store.output_path(jid, None, entry[1]).is_file():
                return entry
            return None
        if self.store and job.published_version:
            files = job.outputs
            if version is not None and version != job.published_version:
                files = await self.store.call(self.store.outputs, jid, version)
            return await asyncio.to_thread(self.store.check_file, jid, version or job.published_version, key, files)
        return self.get_download_file(jid, key)

    async def render_output(self, jid: str, key: str, version: int | None = None) -> tuple[bytes, str] | None:
        """Render non-primary subtitle/text formats on demand from persisted cues and SQLite items."""
        job = self._jobs.get(jid)
        if not job or not self.store or job.delete_pending or job.status == "legacy":
            return None
        if not job.published_version or not job.document_sha256:
            return None
        target_version = version if version is not None else job.published_version
        if target_version != job.published_version:
            return None
        # Never mask a corrupted or missing primary on-disk file by regenerating it.
        disk_files = await self.store.call(self.store.outputs, jid, target_version)
        if any(o.get("key") == key for o in disk_files):
            return None
        spec = next(
            (s for s in build_format_specs_for_source(
                job.source_format, job.safe_stem, job.policy.get("target_lang", "zh-TW"),
            ) if s[0] == key),
            None,
        )
        if spec is None:
            return None
        _, _, download_name, out_fmt, out_mode = spec
        items = await self.store.call(self.store.items_for_version, jid, target_version)
        if items is None:
            return None
        try:
            doc = await asyncio.to_thread(load_document, self.store, job)
        except JobError:
            return None
        by_id = {int(item["id"]): item for item in items if "id" in item}
        if len(by_id) != len(doc.cues):
            return None
        for cue in doc.cues:
            item = by_id.get(cue.id)
            if item is None:
                return None
            cue.translation = item.get("zh_tw") or cue.text
            cue.truncated = bool(item.get("truncated"))
            cue.error = item.get("error")
        rendered = await asyncio.to_thread(render_document, doc, out_fmt, out_mode)
        return rendered, download_name

    def get_download_file(self, job_id: str, key: str) -> tuple[Path, str] | None:
        rec = self._jobs.get(job_id)
        if rec is None or rec.delete_pending:
            return None
        if self.store and rec.published_version:
            return self.store.check_file(rec.id, rec.published_version, key, rec.outputs)
        if rec.status not in ("completed", "completed_with_errors"):
            return None
        entry = rec._file_map.get(key)
        if entry is None:
            return None
        file_path, download_name = entry
        resolved = file_path.resolve()
        expected_parent = Path(rec.output_dir).resolve()
        if resolved.parent != expected_parent or not resolved.is_file():
            return None
        return resolved, download_name

    @staticmethod
    def _write_chunk(fh, chunk: bytes) -> None:
        fh.write(chunk)

    _safe_unlink = staticmethod(safe_unlink)
    _safe_rmdir_if_empty = staticmethod(safe_rmdir_if_empty)

    async def compatibility(self, job):
        blocking, warnings, confirmations = [], [], []
        if not self.store or not job.policy or job.status == "legacy" or job.delete_pending:
            blocking.append("INVALID_JOB_STATE")
        else:
            try:
                await asyncio.to_thread(self.store.verify_input, job)
                await asyncio.to_thread(read_snapshot, self.store, job)
                check_policy(self.cfg, self.translator, job)
                if job.document_sha256:
                    doc = await asyncio.to_thread(load_document, self.store, job)
                    await self.store.call(restore, self.store, job, doc)
                if job.use_glossary:
                    try:
                        current = digest(canonical(await asyncio.to_thread(glossary, True)))
                    except JobError:
                        current = None
                    if current != job.policy["glossary"]:
                        warnings.append("GLOSSARY_CHANGED")
                        confirmations.append("use_original_glossary")
                if job.policy["profile"]["kind"] == "openai_compat":
                    confirmations.append("confirm_remote")
            except JobError as exc:
                blocking.append(exc.code)
            except (OSError, KeyError, ValueError, TypeError):
                blocking.append("CHECKPOINT_INVALID")
        return {"job_id": job.id, "compatible": not blocking, "confirmation_required": bool(confirmations),
                "warning_codes": warnings, "blocking_codes": blocking, "required_confirmations": confirmations}

    async def change_all(self, action):
        async with self._control_lock:
            if self._shutting_down:
                raise ServiceShuttingDownError()
            if action == "cancel":
                reply = self.cancel_all_jobs()
                ids = reply["cancelled_ids"]
            else:
                ids = []
                for job in self._jobs.values():
                    if job.status in ("queued", "running") and not job._publishing:
                        self._pause(job)
                        ids.append(job.id)
                reply = {"paused_ids": ids, "jobs": self.list_jobs(), **self.get_queue_stats()}
            for jid in ids:
                await self._save(self._jobs[jid])
            return reply

    def _pause(self, job):
        if job.status == "queued":
            self._queue = deque(pair for pair in self._queue if pair[0] is not job)
            job.transition("paused")
            self._maybe_release_session()
        elif job.status == "running":
            job._pause_event.set()
            job.transition("pausing")
        elif job.status not in {"paused", "pausing"}:
            raise JobError("INVALID_JOB_STATE")

    async def change(self, jid, action, *, revision=None, expected_endpoint_sig=None,
                     confirm_remote=False, use_original_glossary=False):
        async with self._control_lock:
            job = self._jobs.get(jid)
            if not job:
                raise JobError("JOB_NOT_FOUND", status=404)
            if self._shutting_down:
                raise ServiceShuttingDownError()
            if job._publishing or (job.delete_pending and action != "delete") or job.status == "legacy":
                raise JobError("INVALID_JOB_STATE")
            if revision is not None and revision != job.revision:
                raise JobError("REVISION_CONFLICT")
            if action == "cancel":
                self.cancel_job(jid)
            elif action == "pause":
                self._pause(job)
            elif action in ("archive", "restore", "delete"):
                if not self.store or job.status in ACTIVE_STATUSES:
                    raise JobError("INVALID_JOB_STATE")
                if action == "delete":
                    if self.leases.get(jid):
                        raise JobError("OUTPUT_IN_USE")
                    job.delete_pending = True
                    job.revision += 1
                    await self._save(job)
                    try:
                        await self.store.call(delete_registered, self.store, job)
                    except OSError:
                        return {"id": jid, "delete_pending": True}
                    if job.client_request_id:
                        self.store.deleted.add(job.client_request_id)
                    del self._jobs[jid]
                    return {"id": jid, "deleted": True}
                if job.archived != (action == "archive"):
                    job.archived = action == "archive"
                    job.revision += 1
            elif action in ("resume", "retry-failed"):
                retry = action == "retry-failed"
                if not self.store or job.archived:
                    raise JobError("INVALID_JOB_STATE")
                if retry:
                    if job.status != "completed_with_errors":
                        raise JobError("NO_FAILED_CUES")
                elif (job.status not in ("paused", "interrupted", "failed")
                        or (job.status != "paused" and not job.recoverable)):
                    raise JobError("INVALID_JOB_STATE")
                self._require_capacity()
                # Validate on the disk thread before acquiring the shared translator.
                report = await self.compatibility(job)
                if report["blocking_codes"]:
                    raise JobError(report["blocking_codes"][0])
                if "use_original_glossary" in report["required_confirmations"] and not use_original_glossary:
                    raise JobError("GLOSSARY_CONFIRM_REQUIRED")
                path = self.store.input_path(job)
                check_policy(self.cfg, self.translator, job)
                if expected_endpoint_sig and expected_endpoint_sig != job.expected_endpoint_sig:
                    raise JobError("ENDPOINT_MISMATCH")
                if job.policy["profile"]["kind"] == "openai_compat" and (
                        not confirm_remote or expected_endpoint_sig != job.expected_endpoint_sig):
                    raise JobError("REMOTE_CONFIRM_REQUIRED")
                self._require_capacity()
                self._ensure_job_session()
                previous = job.to_store_dict()
                self._uploading_ids.add(jid)
                try:
                    job.saved_elapsed_ms = job.elapsed_ms()
                    job.started_at = job.finished_at = None
                    job.error = job.error_code = None
                    job._pause_event.clear()
                    job._shutdown_event.clear()
                    job._cancel_event.clear()
                    job.transition("queued")
                    job.stage = "queued"
                    if retry:
                        job.run_kind = "retry_failed"
                        await self.store.call(self.store.start_retry, job.to_store_dict())
                    else:
                        await self._save(job)
                    self._enqueue(job, path)
                except BaseException:
                    self._jobs[jid] = JobRecord.from_store_dict(previous, self.output_root)
                    raise
                finally:
                    self._uploading_ids.discard(jid)
                    self._maybe_release_session()
                return job.to_dict()
            else:
                raise JobError("INVALID_JOB_STATE")
            await self._save(job)
            return job.to_dict()

    def by_request(self, request_id):
        if self.store and request_id in self.store.deleted:
            raise JobError("REQUEST_DELETED", status=410)
        return next((r for r in self._jobs.values() if r.client_request_id == request_id), None)

    def _require_capacity(self):
        if self._shutting_down:
            raise ServiceShuttingDownError("Service shutting down")
        occupied = int(self._active_job_id is not None) + len(self._queue) + len(self._uploading_ids)
        if occupied >= MAX_QUEUED_JOBS + 1:
            raise JobError("QUEUE_FULL", status=429)

    def _enqueue(self, job, path):
        if self._active_job_id is not None or self._queue or (self._worker_task and not self._worker_task.done()):
            self._queue.append((job, path))
        else:
            self._start(job)
            self._worker_task = self._active_task = asyncio.create_task(self._run_worker(job, path))

    def _start(self, job):
        self._active_job_id = job.id
        job.transition("running")
        job.run_epoch += 1
        job.started_at = time.monotonic()
        job.stage = "transcribe" if job.kind == "media" else "parse"
        job.progress = None if job.kind == "media" else 0.0

    async def create_and_start_from_stream(
        self,
        filename: str,
        stream_iter: AsyncIterator[bytes],
        content_length: int | None,
        mode: str = "quality",
        asr_mode: str = "quality",
        use_glossary: bool = True,
        encoding: str = "auto",
        client_request_id: str | None = None,
        expected_endpoint_sig: str | None = None,
        source_lang: str | None = None,
        declared_input_sha256: str | None = None,
        target_lang: str | None = None,
    ) -> dict[str, Any]:
        if self._shutting_down:
            raise ServiceShuttingDownError("服務正在關閉，暫停接收新任務")

        display_name = _clean_display_name(filename)
        ext = Path(display_name).suffix.lower()
        if ext not in ALL_EXTS:
            raise ValueError(f"不支援的檔案格式：{ext or '(無副檔名)'}（支援 MP3/WAV/MP4/MKV/TXT/SRT/VTT/LRC）")
        if mode not in ("quality", "live"):
            raise ValueError("mode 僅支援 quality 或 live")
        if asr_mode not in ("quality", "fast"):
            raise ValueError("asr_mode 僅支援 quality 或 fast")
        if not isinstance(use_glossary, bool):
            raise ValueError("use_glossary 必須是布林值")
        enc = (encoding or "auto").strip().lower()
        if enc not in ALLOWED_ENCODINGS:
            raise ValueError(f"不支援的編碼：{encoding}")

        is_media = ext in MEDIA_EXTS
        kind = "media" if is_media else ("text" if ext in TEXT_EXTS else "subtitle")
        max_bytes = MAX_MEDIA_BYTES if is_media else MAX_TEXT_BYTES
        unit_label = "非空行" if kind == "text" else "句"
        req_id = client_request_id
        if req_id is not None and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", req_id):
            raise JobError("INVALID_REQUEST_ID", status=400)
        request_fields = [display_name, content_length, mode, asr_mode, enc, use_glossary,
                          source_lang, expected_endpoint_sig, declared_input_sha256]
        if target_lang is not None:
            request_fields.append(target_lang)
        request_sha = digest(canonical(request_fields))
        if req_id:
            previous = self.by_request(req_id)
            if previous:
                if request_sha != previous.request_sha256:
                    raise JobError("REQUEST_ID_CONFLICT")
                return previous.to_dict()

        if content_length is not None and content_length > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise PayloadTooLargeError(f"檔案大小超過上限（{limit_mb} MiB）")

        self._require_capacity()

        self.output_root.mkdir(parents=True, exist_ok=True)
        required_free = max(MIN_FREE_DISK_BYTES, (content_length or 0) + 32 * 1024 * 1024)
        free_bytes = shutil.disk_usage(self.output_root).free
        if free_bytes < required_free:
            raise InsufficientStorageError("磁碟剩餘空間不足，無法儲存上傳檔案與輸出成品")

        selected_profile = self.translator.get_profile_for_mode(mode)
        actual_sig = selected_profile.endpoint_signature()
        if expected_endpoint_sig is not None and actual_sig != expected_endpoint_sig:
            self._ensure_job_session()
            self._maybe_release_session()
            raise EndpointMismatchError("Provider endpoint changed")
        job_id = uuid.uuid4().hex[:12]
        while (job_id in self._jobs or (self.output_root / job_id).exists()
               or (self.store and (job_id in self.store.quarantined or self.store.job_path(job_id).exists()))):
            job_id = uuid.uuid4().hex[:12]
        job_dir = self.output_root / job_id
        input_path = job_dir / f"_input{ext}"
        tmp_path = input_path
        hasher = hashlib.sha256()
        self._ensure_job_session()
        self._uploading_ids.add(job_id)
        self._inflight_uploads += 1
        self._uploads_done.clear()
        job: JobRecord | None = None
        fh = None
        handed_off = False
        try:
            now = time.monotonic()
            job = JobRecord(
                id=job_id,
                filename=display_name,
                safe_stem=_sanitize_stem(display_name),
                source_format=ext.lstrip("."),
                kind=kind,
                mode=mode,
                asr_mode=asr_mode,
                use_glossary=use_glossary,
                encoding=enc,
                output_dir=str(job_dir),
                created_at=now,
                request_sha256=request_sha,
                bytes_total=content_length,
                client_request_id=req_id,
                expected_endpoint_sig=expected_endpoint_sig,
                unit_label=unit_label,
            )
            version = new_policy_version(selected_profile, source_lang, target_lang)
            if self.store or version == 2:
                job.policy = make_policy(self.cfg, self.translator, job, source_lang, target_lang, version=version)
                if job.policy["profile"]["kind"] == "openai_compat" and not expected_endpoint_sig:
                    raise JobError("REMOTE_CONFIRM_REQUIRED")
                job.expected_endpoint_sig = actual_sig
            if self.store:
                input_path = self.store.input_path(job)
                tmp_path = input_path.with_suffix(".upload.tmp")
            self._jobs[job_id] = job
            self._trim_history()

            loop = asyncio.get_running_loop()
            cancel_evt = asyncio.Event()
            job._loop = loop
            job._cancel_async_event = cancel_evt

            if self.store:
                await self.store.save(job)
                job.policy["glossary"] = await asyncio.to_thread(snapshot, self.store, job)
                job.contract_sha256 = digest(canonical(job.policy))
            tmp_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(tmp_path, "xb")
            total = 0
            ait = stream_iter.__aiter__()
            while True:
                if job._cancel_event.is_set() or cancel_evt.is_set():
                    raise asyncio.CancelledError("上傳已取消")
                next_task = asyncio.create_task(ait.__anext__())
                cancel_task = asyncio.create_task(cancel_evt.wait())
                done, pending = await asyncio.wait(
                    {next_task, cancel_task},
                    timeout=UPLOAD_CHUNK_TIMEOUT_SEC,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for pt in pending:
                    pt.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if cancel_task in done or job._cancel_event.is_set():
                    if next_task in done:
                        try:
                            next_task.result()
                        except (StopAsyncIteration, asyncio.CancelledError, Exception):
                            pass
                    raise asyncio.CancelledError("上傳已取消")
                if not done:
                    raise ValueError("上傳閒置逾時，請重新上傳")
                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    break
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    limit_mb = max_bytes // (1024 * 1024)
                    raise PayloadTooLargeError(f"檔案大小超過上限（{limit_mb} MiB）")
                hasher.update(chunk)
                await asyncio.to_thread(self._write_chunk, fh, chunk)
                job.bytes_received = total
                if job.bytes_total and job.bytes_total > 0:
                    job.progress = min(1.0, total / job.bytes_total)

            await asyncio.to_thread(fh.flush)
            if self.store:
                await asyncio.to_thread(os.fsync, fh.fileno())
            fh.close()
            fh = None

            if self._shutting_down or job._cancel_event.is_set() or cancel_evt.is_set():
                raise asyncio.CancelledError("上傳已取消")

            if total == 0:
                raise ValueError("上傳檔案不可為空")

            if self.store:
                if content_length is not None and content_length != total:
                    raise JobError("UPLOAD_INCOMPLETE", status=400)
                if declared_input_sha256 and declared_input_sha256 != hasher.hexdigest():
                    raise JobError("INPUT_DAMAGED", status=400)
                await asyncio.to_thread(replace, tmp_path, input_path)
                job.input_sha256 = hasher.hexdigest()
            async with self._control_lock:
                if self._shutting_down or job._cancel_event.is_set():
                    raise asyncio.CancelledError
                job.transition("queued")
                job.stage = "queued"
                job.progress = 0.0
                await self._save(job)
                self._uploading_ids.discard(job_id)
                self._enqueue(job, input_path)
            handed_off = True
            return job.to_dict()
        except asyncio.CancelledError:
            if job is not None:
                job.transition("failed" if self._shutting_down else "cancelled")
                job.error = "上傳已取消"
            raise
        except Exception as exc:
            if job is not None:
                job.transition("failed")
                job.error = str(exc) or repr(exc)
            raise
        finally:
            self._uploading_ids.discard(job_id)
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            try:
                if not handed_off:
                    self._safe_unlink(tmp_path)
                    if not self.store:
                        self._safe_rmdir_if_empty(job_dir)
                    if job_id in self._jobs:
                        job.finished_at = time.monotonic()
                        if self.store:
                            job.error_code = "UPLOAD_INCOMPLETE"
                            job.error = job.error_code
                            await self._save(job)
            finally:
                self._inflight_uploads -= 1
                if not self._inflight_uploads:
                    self._uploads_done.set()
                self._maybe_release_session()

    _build_export_specs = staticmethod(build_export_specs)
    _write_bytes_sync = staticmethod(write_bytes)
    _commit_tmp_files = staticmethod(commit_tmp_files)

    async def _run_worker(self, first_job: JobRecord, first_input: Path) -> None:
        current_pair: tuple[JobRecord, Path] | None = (first_job, first_input)
        try:
            while current_pair is not None:
                job, input_path = current_pair
                current_pair = None
                if job.status in TERMINAL_STATUSES:
                    pass
                elif job._cancel_event.is_set():
                    self._cleanup_queued_record(job, input_path)
                    await self._save(job)
                else:
                    if job.status == "queued":
                        self._start(job)
                    await self._execute_single_job(job, input_path)
                if self._shutting_down:
                    break
                if self._queue:
                    current_pair = self._queue.popleft()
        finally:
            self._active_job_id = None
            if self._worker_task is asyncio.current_task():
                self._worker_task = None
            if self._active_task is asyncio.current_task():
                self._active_task = None
            self._maybe_release_session()

    async def _execute_single_job(self, job: JobRecord, input_path: Path) -> None:
        try:
            await self._save(job)
            await self._executor.execute(job, input_path)
            if job.status not in ("completed", "completed_with_errors"):
                await self._save(job)
        except Exception as exc:
            job.transition("failed")
            job.error_code = "STORAGE_WRITE_FAILED"
            job.error = job.error_code
            logger.error("Job storage failed (%s)", type(exc).__name__)
        finally:
            if self._active_job_id == job.id:
                self._active_job_id = None

    async def shutdown(self) -> None:
        try:
            async with self._control_lock:
                self._shutting_down = True
                for jid in self._uploading_ids:
                    self._signal_cancel(self._jobs[jid])
                if self._active_job_id in self._jobs:
                    self._jobs[self._active_job_id]._shutdown_event.set()
                pending = list(self._queue)
                self._queue.clear()
                for job, _ in pending:
                    job.transition("interrupted")
                    job.recoverable = True
                    await self._save(job)
        finally:
            try:
                await self._uploads_done.wait()
                task = self._worker_task or self._active_task
                if task:
                    await asyncio.shield(task)
            finally:
                try:
                    self._maybe_release_session()
                    await asyncio.to_thread(self._media_executor.shutdown, wait=True, cancel_futures=True)
                finally:
                    if self.store and self.store.ready:
                        await self.store.close()
