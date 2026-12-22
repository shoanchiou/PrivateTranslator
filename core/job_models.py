"""Job states, errors and public response data shared by the scheduler and API."""
from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

PREVIEW_LIMIT = 20
ERROR_LOG_LIMIT = 20

ACTIVE_STATUSES = frozenset({"uploading", "queued", "running", "pausing", "cancelling"})
TERMINAL_STATUSES = frozenset({"completed", "completed_with_errors", "cancelled", "failed"})


class PayloadTooLargeError(ValueError):
    """Raised when uploaded file exceeds the format's byte limit (HTTP 413)."""


class InsufficientStorageError(RuntimeError):
    """Raised when free disk space is insufficient for upload/output (HTTP 507)."""


class ServiceShuttingDownError(RuntimeError):
    """Raised when a new job is rejected because the service is shutting down (HTTP 503)."""


class JobError(RuntimeError):
    def __init__(self, code: str, detail: str = "", status: int = 409):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.detail = detail or code
        self.code = code
        self.status = status


def now_ms() -> int:
    return time.time_ns() // 1_000_000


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
    error_code: str | None = None
    revision: int = 1
    run_epoch: int = 0
    run_kind: str = "initial"
    request_sha256: str | None = None
    input_sha256: str | None = None
    document_sha256: str | None = None
    contract_sha256: str | None = None
    policy: dict[str, Any] = field(default_factory=dict)
    checkpoint_seq: int = 0
    last_cue_id: int | None = None
    checkpoint_ms: int | None = None
    result_revision: int = 0
    published_version: int | None = None
    created_at_ms: int = field(default_factory=now_ms)
    updated_at_ms: int = field(default_factory=now_ms)
    saved_elapsed_ms: float = 0
    archived: bool = False
    delete_pending: bool = False
    recoverable: bool = False
    detected_source_lang: str | None = None
    asr_engine: str | None = None
    _pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _shutdown_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _publishing: bool = False
    _items: list[dict[str, Any]] = field(default_factory=list, repr=False)
    _file_map: dict[str, tuple[Path, str]] = field(default_factory=dict, repr=False)
    _cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _cancel_async_event: asyncio.Event | None = field(default=None, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)

    def transition(self, status: str) -> None:
        if status != self.status:
            self.status = status
            self.revision += 1
            self.updated_at_ms = now_ms()

    def elapsed_ms(self) -> float:
        elapsed_ms = self.saved_elapsed_ms
        if self.started_at is not None:
            end = self.finished_at if self.finished_at is not None else time.monotonic()
            elapsed_ms += (end - self.started_at) * 1000.0
        return round(elapsed_ms, 1)

    def to_store_dict(self) -> dict[str, Any]:
        runtime = {"output_dir", "created_at", "started_at", "finished_at"}
        data = {f.name: getattr(self, f.name) for f in fields(self)
                if not f.name.startswith("_") and f.name not in runtime}
        data["saved_elapsed_ms"] = self.elapsed_ms()
        return data

    @classmethod
    def from_store_dict(cls, data: dict[str, Any], root: Path) -> JobRecord:
        return cls(**data, output_dir=str(root / data["id"]), created_at=data["created_at_ms"] / 1000)

    def to_summary(self) -> dict[str, Any]:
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
            "elapsed_ms": self.elapsed_ms(),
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
