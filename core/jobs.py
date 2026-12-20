# -*- coding: utf-8 -*-
"""In-memory file translation job manager with raw stream uploads, cooperative cancellation, and atomic output commits."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core import PROJECT_ROOT, load_glossary
from core.asr import ASREngine
from core.media import MediaCancelledError, extract_and_transcribe_media
from core.subtitles import (
    ALLOWED_ENCODINGS,
    Cue,
    SubtitleDocument,
    parse_document,
    render_document,
)
from core.translator import (
    EndpointMismatchError,
    ModelSwitchError,
    Translator,
    TranslatorFatalError,
)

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
PREVIEW_LIMIT = 20
ERROR_LOG_LIMIT = 20
MIN_FREE_DISK_BYTES = 64 * 1024 * 1024

ACTIVE_STATUSES = frozenset({"uploading", "queued", "running", "cancelling"})
TERMINAL_STATUSES = frozenset({"completed", "completed_with_errors", "cancelled", "failed"})

_SAFE_STEM_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


class PayloadTooLargeError(ValueError):
    """Raised when uploaded file exceeds the format's byte limit (HTTP 413)."""


class InsufficientStorageError(RuntimeError):
    """Raised when free disk space is insufficient for upload/output (HTTP 507)."""


class ServiceShuttingDownError(RuntimeError):
    """Raised when a new job is rejected because the service is shutting down (HTTP 503)."""


def _sanitize_stem(filename: str) -> str:
    base = Path(filename.replace("\\", "/")).name
    stem = Path(base).stem.strip().strip(".")
    stem = _SAFE_STEM_RE.sub("_", stem)[:80].strip(" _.")
    return stem or "output"


def _clean_display_name(filename: str) -> str:
    base = Path(filename.replace("\\", "/")).name.strip()
    return base[:160] or "upload"


@dataclass
class JobRecord:
    id: str
    filename: str
    safe_stem: str
    source_format: str
    kind: str  # "media" | "subtitle" | "text"
    mode: str
    asr_mode: str
    use_glossary: bool
    encoding: str
    output_dir: str
    created_at: float
    client_request_id: str | None = None
    expected_endpoint_sig: str | None = None
    total_chars: int = 0
    preview_limit: int = PREVIEW_LIMIT
    unit_label: str = "句"
    failed_line_numbers: list[int] = field(default_factory=list)
    detected_encoding: str | None = None
    status: str = "uploading"  # uploading | running | cancelling | completed | completed_with_errors | cancelled | failed
    stage: str = "upload"  # upload | parse | transcribe | translate | export
    progress: float | None = 0.0
    bytes_received: int = 0
    bytes_total: int | None = None
    processed_ms: int = 0
    duration_ms: int | None = None
    current_item: int = 0
    total_items: int = 0
    failed_cues: int = 0
    truncated_cues: int = 0
    started_at: float | None = None
    finished_at: float | None = None
    outputs: list[dict[str, Any]] = field(default_factory=list)
    preview: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    _items: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _file_map: dict[str, tuple[Path, str]] = field(default_factory=dict, repr=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _cancel_async_event: asyncio.Event | None = field(default=None, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)

    def to_summary(self) -> dict[str, Any]:
        elapsed_ms = 0.0
        if self.started_at is not None:
            end = self.finished_at if self.finished_at is not None else time.monotonic()
            elapsed_ms = round((end - self.started_at) * 1000.0, 1)
        return {
            "id": self.id,
            "filename": self.filename,
            "source_format": self.source_format,
            "kind": self.kind,
            "mode": self.mode,
            "asr_mode": self.asr_mode,
            "use_glossary": self.use_glossary,
            "status": self.status,
            "stage": self.stage,
            "progress": round(self.progress, 4) if self.progress is not None else None,
            "bytes_received": self.bytes_received,
            "bytes_total": self.bytes_total,
            "processed_ms": self.processed_ms,
            "duration_ms": self.duration_ms,
            "current_item": self.current_item,
            "total_items": self.total_items,
            "total_chars": self.total_chars,
            "preview_limit": self.preview_limit,
            "unit_label": self.unit_label,
            "failed_cues": self.failed_cues,
            "failed_line_numbers": list(self.failed_line_numbers),
            "truncated_cues": self.truncated_cues,
            "client_request_id": self.client_request_id,
            "elapsed_ms": elapsed_ms,
            "error": self.error,
            "output_dir": self.output_dir,
            "outputs": self.outputs,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.to_summary()
        data.update(
            {
                "encoding": self.encoding,
                "detected_encoding": self.detected_encoding,
                "preview": self.preview,
                "errors": self.errors,
            }
        )
        return data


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
        self._active_job_id: str | None = None
        self._active_task: asyncio.Task | None = None
        self._worker_task: asyncio.Task | None = None
        self._session_token: str | None = None
        self._uploading_ids: set[str] = set()
        self._queue: deque[tuple[JobRecord, Path]] = deque()
        self._shutting_down = False
        self._media_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-job")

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
        if len(self._jobs) <= MAX_JOBS_MEMORY:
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
            if rec is not None and rec.status not in TERMINAL_STATUSES:
                return rec.to_summary()
        for jid in self._uploading_ids:
            rec = self._jobs.get(jid)
            if rec is not None and rec.status not in TERMINAL_STATUSES:
                return rec.to_summary()
        for rec, _path in self._queue:
            if rec.status not in TERMINAL_STATUSES:
                return rec.to_summary()
        return None

    def get_queue_stats(self) -> dict[str, int]:
        active_count = 0
        if self._active_job_id is not None:
            rec = self._jobs.get(self._active_job_id)
            if rec is not None and rec.status not in TERMINAL_STATUSES:
                active_count = 1
        return {
            "active_count": active_count,
            "queued_count": len(self._queue),
            "uploading_count": len(self._uploading_ids),
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        recs = sorted(self._jobs.values(), key=lambda r: r.created_at, reverse=True)[:MAX_JOBS_MEMORY]
        return [r.to_summary() for r in recs]

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        rec = self._jobs.get(job_id)
        return rec.to_dict() if rec is not None else None

    def get_output_dir(self, job_id: str) -> Path | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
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
        self._safe_unlink(input_path)
        self._safe_rmdir_if_empty(Path(rec.output_dir))
        rec.status = "cancelled"
        rec.error = None
        rec.finished_at = time.monotonic()

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        rec = self._jobs.get(job_id)
        if rec is None:
            return None
        if rec.status in TERMINAL_STATUSES:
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
                rec.status = "cancelled"
                rec.error = None
                rec.finished_at = time.monotonic()
            self._maybe_release_session()
            return rec.to_dict()
        self._signal_cancel(rec)
        rec.status = "cancelling"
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
            if rec is not None and rec.status not in TERMINAL_STATUSES:
                self._signal_cancel(rec)
                rec.status = "cancelling"
                cancelled_ids.append(jid)
        if self._active_job_id is not None:
            rec = self._jobs.get(self._active_job_id)
            if rec is not None and rec.status not in TERMINAL_STATUSES:
                self._signal_cancel(rec)
                rec.status = "cancelling"
                if rec.id not in cancelled_ids:
                    cancelled_ids.append(rec.id)
        self._maybe_release_session()
        return {"cancelled_ids": cancelled_ids, "jobs": self.list_jobs(), **self.get_queue_stats()}

    def get_download_file(self, job_id: str, key: str) -> tuple[Path, str] | None:
        rec = self._jobs.get(job_id)
        if rec is None or rec.status not in ("completed", "completed_with_errors"):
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

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            if path.is_file():
                path.unlink()
        except OSError as exc:
            logger.debug("Cleanup unlink warning for %s: %r", path, exc)

    @staticmethod
    def _safe_rmdir_if_empty(directory: Path) -> None:
        try:
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass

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
        req_id = client_request_id.strip()[:64] if isinstance(client_request_id, str) and client_request_id.strip() else None

        if content_length is not None and content_length > max_bytes:
            limit_mb = max_bytes // (1024 * 1024)
            raise PayloadTooLargeError(f"檔案大小超過上限（{limit_mb} MiB）")

        running_slots = 1 if self._active_job_id is not None else 0
        if running_slots + len(self._queue) + len(self._uploading_ids) >= MAX_QUEUED_JOBS + 1:
            raise ValueError(f"排隊任務已達上限（最多 {MAX_QUEUED_JOBS} 筆），請等部分完成後再加入")

        self.output_root.mkdir(parents=True, exist_ok=True)
        required_free = max(MIN_FREE_DISK_BYTES, (content_length or 0) + 32 * 1024 * 1024)
        free_bytes = shutil.disk_usage(self.output_root).free
        if free_bytes < required_free:
            raise InsufficientStorageError("磁碟剩餘空間不足，無法儲存上傳檔案與輸出成品")

        # Synchronously claim (or reuse active batch) global session token BEFORE accepting upload bytes.
        self._ensure_job_session()
        if expected_endpoint_sig is not None:
            actual_sig = self.translator.get_profile_for_mode(mode).endpoint_signature()
            if actual_sig != expected_endpoint_sig:
                self._maybe_release_session()
                raise EndpointMismatchError("檔案翻譯模型端點已在其他視窗變更，請重新整理後再上傳")

        job_id = uuid.uuid4().hex[:12]
        self._uploading_ids.add(job_id)
        job_dir = self.output_root / job_id
        input_path = job_dir / f"_input{ext}"
        job: JobRecord | None = None
        fh = None
        handed_off = False
        try:
            job_dir.mkdir(parents=True, exist_ok=True)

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
                started_at=now,
                bytes_total=content_length,
                client_request_id=req_id,
                expected_endpoint_sig=expected_endpoint_sig,
                unit_label=unit_label,
            )
            self._jobs[job_id] = job
            self._trim_history()

            loop = asyncio.get_running_loop()
            cancel_evt = asyncio.Event()
            job._loop = loop
            job._cancel_async_event = cancel_evt

            fh = open(input_path, "wb")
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
                await asyncio.to_thread(self._write_chunk, fh, chunk)
                job.bytes_received = total
                if job.bytes_total and job.bytes_total > 0:
                    job.progress = min(1.0, total / job.bytes_total)

            await asyncio.to_thread(fh.flush)
            fh.close()
            fh = None

            if self._shutting_down or job._cancel_event.is_set() or cancel_evt.is_set():
                raise asyncio.CancelledError("上傳已取消")

            if total == 0:
                raise ValueError("上傳檔案不可為空")

            self._uploading_ids.discard(job_id)
            if self._active_job_id is None and not self._queue and (self._worker_task is None or self._worker_task.done()):
                job.status = "running"
                job.started_at = time.monotonic()
                job.stage = "transcribe" if is_media else "parse"
                job.progress = None if is_media else 0.0
                self._active_job_id = job_id
                task = asyncio.create_task(self._run_worker(job, input_path))
                self._worker_task = task
                self._active_task = task
            else:
                if len(self._queue) >= MAX_QUEUED_JOBS:
                    raise ValueError(f"排隊任務已達上限（最多 {MAX_QUEUED_JOBS} 筆），請等部分完成後再加入")
                job.status = "queued"
                job.stage = "queued"
                job.progress = 0.0
                job.started_at = None
                self._queue.append((job, input_path))
                if self._worker_task is None or self._worker_task.done():
                    next_job, next_input = self._queue.popleft()
                    next_job.status = "running"
                    next_job.started_at = time.monotonic()
                    next_job.stage = "transcribe" if next_job.kind == "media" else "parse"
                    next_job.progress = None if next_job.kind == "media" else 0.0
                    self._active_job_id = next_job.id
                    task = asyncio.create_task(self._run_worker(next_job, next_input))
                    self._worker_task = task
                    self._active_task = task
            handed_off = True
            return job.to_dict()
        except asyncio.CancelledError:
            if job is not None:
                job.status = "cancelled"
                job.error = "上傳已取消"
            raise
        except Exception as exc:
            if job is not None:
                job.status = "failed"
                job.error = str(exc) or repr(exc)
            raise
        finally:
            self._uploading_ids.discard(job_id)
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            if not handed_off:
                if job is not None:
                    job.finished_at = time.monotonic()
                self._safe_unlink(input_path)
                self._safe_rmdir_if_empty(job_dir)
                if self._active_job_id == job_id:
                    self._active_job_id = None
                self._maybe_release_session()

    def _build_export_specs(self, doc: SubtitleDocument, stem: str) -> list[tuple[str, str, str, str, str]]:
        # (key, label, download_filename, format, mode)
        if doc.source_format == "txt":
            return [
                ("txt_zh", "繁中 TXT", f"{stem}.zh_tw.txt", "txt", "translation"),
                ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
            ]
        return [
            ("srt_zh", "繁中 SRT", f"{stem}.zh_tw.srt", "srt", "translation"),
            ("srt_bilingual", "雙語 SRT", f"{stem}.bilingual.srt", "srt", "bilingual"),
            ("txt_zh", "繁中 TXT", f"{stem}.zh_tw.txt", "txt", "translation"),
            ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
            ("lrc_zh", "繁中 LRC", f"{stem}.zh_tw.lrc", "lrc", "translation"),
            ("lrc_bilingual", "雙語 LRC", f"{stem}.bilingual.lrc", "lrc", "bilingual"),
        ]

    @staticmethod
    def _write_bytes_sync(path: Path, data: bytes) -> None:
        path.write_bytes(data)

    @staticmethod
    def _commit_tmp_files(pairs: list[tuple[Path, Path]]) -> None:
        moved: list[Path] = []
        try:
            for tmp_path, final_path in pairs:
                os.replace(tmp_path, final_path)
                moved.append(final_path)
        except BaseException:
            for path in moved:
                try:
                    if path.is_file():
                        path.unlink()
                except OSError:
                    pass
            raise

    async def _run_worker(self, first_job: JobRecord, first_input: Path) -> None:
        current_pair: tuple[JobRecord, Path] | None = (first_job, first_input)
        try:
            while current_pair is not None:
                job, input_path = current_pair
                current_pair = None
                if job._cancel_event.is_set() or job.status in TERMINAL_STATUSES:
                    self._cleanup_queued_record(job, input_path)
                else:
                    self._active_job_id = job.id
                    if job.status != "running":
                        job.status = "running"
                        job.started_at = time.monotonic()
                        job.stage = "transcribe" if job.kind == "media" else "parse"
                        job.progress = None if job.kind == "media" else 0.0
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
        job_dir = Path(job.output_dir)
        tmp_paths: list[Path] = []
        committed = False
        loop = asyncio.get_running_loop()

        try:
            # --- Stage 1: Parse or Streaming Transcribe ---
            if job._cancel_event.is_set():
                raise MediaCancelledError("任務已取消")

            if job.kind == "media":
                job.stage = "transcribe"
                job.progress = 0.0
                language = str(self.cfg.get("asr", {}).get("language", "ja"))

                def _on_media_progress(proc_ms: int, dur_ms: int | None, cue_count: int) -> None:
                    job.processed_ms = proc_ms
                    job.duration_ms = dur_ms
                    job.current_item = cue_count
                    job.progress = min(0.99, proc_ms / dur_ms) if (dur_ms and dur_ms > 0) else None

                cues, dur_ms = await loop.run_in_executor(
                    self._media_executor,
                    extract_and_transcribe_media,
                    input_path,
                    self.cfg,
                    self.asr,
                    job.asr_mode,
                    language,
                    job._cancel_event,
                    _on_media_progress,
                )
                job.duration_ms = dur_ms
                if not cues:
                    raise RuntimeError("音軌中未偵測到可辨識的語音內容")
                doc = SubtitleDocument(
                    source_format="media",
                    detected_encoding="audio",
                    cues=cues,
                )
            else:
                job.stage = "parse"
                job.progress = None
                raw_bytes = await asyncio.to_thread(input_path.read_bytes)
                doc = await asyncio.to_thread(parse_document, raw_bytes, job.source_format, job.encoding)
                job.detected_encoding = doc.detected_encoding

            if job._cancel_event.is_set():
                raise MediaCancelledError("任務已取消")

            # --- Stage 2: Cue-by-Cue Translation (shared Translator core) ---
            job.stage = "translate"
            job.current_item = 0
            job.total_items = len(doc.cues)
            job.total_chars = sum(len(c.text.replace("\r", "").replace("\n", "")) for c in doc.cues)
            job.progress = 0.0
            cue_line_no: dict[int, int] = {}
            if doc.source_format == "txt" and doc.txt_lines:
                cue_line_no = {cid: i for i, (_raw, cid) in enumerate(doc.txt_lines, start=1) if cid is not None}

            glossary_snapshot = dict(load_glossary()) if job.use_glossary else {}
            tr_cfg = self.cfg.get("translator", {})
            turns = int(tr_cfg.get("quality_history_turns", 6)) if job.mode == "quality" else int(
                tr_cfg.get("live_history_turns", 2)
            )
            history: deque[tuple[str, str]] = deque(maxlen=max(0, turns))

            active_prof = self.translator.get_profile_for_mode(job.mode)
            if job.expected_endpoint_sig is not None and active_prof.endpoint_signature() != job.expected_endpoint_sig:
                raise EndpointMismatchError("模型端點已在排隊期間變更，已中止此任務以防資料送往非預期端點")
            await self.translator.prepare_mode(job.mode)
            if job.kind == "media":
                job_source_lang = str(self.cfg.get("asr", {}).get("language", "ja")).strip().lower() or "ja"
            else:
                job_source_lang = "auto" if active_prof.prompt_style == "general" else "ja"

            for idx, cue in enumerate(doc.cues, start=1):
                if job._cancel_event.is_set():
                    raise MediaCancelledError("任務已取消")

                sub_lines = cue.text.split("\n")
                translated_parts: list[str] = []
                cue_errors: list[str] = []
                cue_truncated = False

                for sub in sub_lines:
                    if job._cancel_event.is_set():
                        raise MediaCancelledError("任務已取消")
                    stripped = sub.strip()
                    if not stripped:
                        translated_parts.append("")
                        continue
                    res = await self.translator.translate_line(
                        src=stripped,
                        mode=job.mode,
                        history=history,
                        glossary_snapshot=glossary_snapshot,
                        use_glossary=job.use_glossary,
                        source_lang=job_source_lang,
                    )
                    if res.truncated:
                        cue_truncated = True
                    if res.ok:
                        translated_parts.append(res.zh_tw)
                    else:
                        # Single-cue recoverable error: preserve original text and keep translating remaining cues.
                        translated_parts.append(sub)
                        if res.error:
                            cue_errors.append(res.error)

                cue.translation = "\n".join(translated_parts)
                cue.truncated = cue_truncated
                if cue_truncated:
                    job.truncated_cues += 1
                    if not cue_errors:
                        cue_errors.append("譯文遭長度截斷")
                if cue_errors:
                    cue.error = "; ".join(cue_errors)[:200]
                    job.failed_cues += 1
                    line_no = cue_line_no.get(cue.id, cue.id) if cue_line_no else cue.id
                    if len(job.failed_line_numbers) < 100:
                        job.failed_line_numbers.append(line_no)
                    if len(job.errors) < ERROR_LOG_LIMIT:
                        job.errors.append({"cue_id": cue.id, "line_number": line_no, "error": cue.error})

                job.current_item = idx
                job.progress = idx / max(1, job.total_items)

            if job._cancel_event.is_set():
                raise MediaCancelledError("任務已取消")

            # --- Stage 3: Atomic Export ---
            job.stage = "export"
            specs = self._build_export_specs(doc, job.safe_stem)
            commit_pairs: list[tuple[Path, Path]] = []
            outputs_meta: list[dict[str, Any]] = []
            file_map: dict[str, tuple[Path, str]] = {}

            for i, (key, label, dl_name, out_fmt, out_mode) in enumerate(specs, start=1):
                if job._cancel_event.is_set():
                    raise MediaCancelledError("任務已取消")
                rendered = await asyncio.to_thread(render_document, doc, out_fmt, out_mode)
                tmp_path = job_dir / f".{key}.tmp"
                final_path = job_dir / dl_name
                tmp_paths.append(tmp_path)
                await asyncio.to_thread(self._write_bytes_sync, tmp_path, rendered)
                commit_pairs.append((tmp_path, final_path))
                file_map[key] = (final_path, dl_name)
                outputs_meta.append(
                    {
                        "key": key,
                        "label": label,
                        "filename": dl_name,
                        "format": out_fmt,
                        "mode": out_mode,
                        "bytes": len(rendered),
                        "url": f"/v1/jobs/{job.id}/download/{key}",
                    }
                )
                job.progress = i / max(1, len(specs))

            if job._cancel_event.is_set():
                raise MediaCancelledError("任務已取消")

            await asyncio.to_thread(self._commit_tmp_files, commit_pairs)
            committed = True

            job._file_map = file_map
            job.outputs = outputs_meta
            all_items = [
                {
                    "id": c.id,
                    "line_number": cue_line_no.get(c.id, c.id) if cue_line_no else c.id,
                    "start_ms": c.start_ms,
                    "end_ms": c.end_ms,
                    "ja": c.text,
                    "zh_tw": c.translation or c.text,
                    "truncated": c.truncated,
                    "error": c.error,
                }
                for c in doc.cues
            ]
            job._items = all_items
            job.preview = all_items[:PREVIEW_LIMIT]
            job.progress = 1.0
            job.status = (
                "completed_with_errors"
                if (job.failed_cues > 0 or job.truncated_cues > 0)
                else "completed"
            )
            logger.info(
                "Job %s %s (%d cues, %d failed, %d truncated)",
                job.id,
                job.status,
                len(doc.cues),
                job.failed_cues,
                job.truncated_cues,
            )
        except (MediaCancelledError, asyncio.CancelledError):
            job.status = "cancelled"
            job.error = None
            logger.info("Job %s cancelled cleanly", job.id)
        except (TranslatorFatalError, ModelSwitchError) as exc:
            job.status = "failed"
            job.error = str(exc) or repr(exc)
            logger.error("Job %s aborted due to fatal translator error: %s", job.id, job.error)
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc) or repr(exc)
            logger.exception("Job %s failed: %r", job.id, exc)
        finally:
            # Always clean temporary input and uncommitted .tmp artifacts AFTER native calls return.
            self._safe_unlink(input_path)
            if not committed:
                for tp in tmp_paths:
                    self._safe_unlink(tp)
                self._safe_rmdir_if_empty(job_dir)
            job.finished_at = time.monotonic()
            if self._active_job_id == job.id:
                self._active_job_id = None

    async def shutdown(self) -> None:
        self._shutting_down = True
        while self._queue:
            q_rec, q_path = self._queue.popleft()
            self._cleanup_queued_record(q_rec, q_path)
        for jid in list(self._uploading_ids):
            rec = self._jobs.get(jid)
            if rec is not None:
                self._signal_cancel(rec)
                if rec.status in ACTIVE_STATUSES:
                    rec.status = "cancelling"
        task = self._worker_task or self._active_task
        job_id = self._active_job_id
        if job_id is not None:
            rec = self._jobs.get(job_id)
            if rec is not None:
                self._signal_cancel(rec)
                if rec.status in ACTIVE_STATUSES:
                    rec.status = "cancelling"
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=15.0)
            except TimeoutError:
                task.cancel()
                try:
                    await asyncio.wait_for(task, timeout=2.0)
                except (asyncio.CancelledError, TimeoutError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        self._maybe_release_session()
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._media_executor.shutdown, wait=True, cancel_futures=True),
                timeout=10.0,
            )
        except TimeoutError:
            logger.warning("Job media executor did not exit within 10s during shutdown")
