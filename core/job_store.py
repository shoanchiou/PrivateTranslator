"""Single-writer SQLite job catalog. Only the dedicated store thread touches SQLite."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from core.job_checkpoints import repair_parts
from core.job_catalog import legacy_outputs
from core.job_files import JOB_ID, canonical, file_hash, safe_path
from core.job_models import ACTIVE_STATUSES, TERMINAL_STATUSES, JobError, JobRecord

logger = logging.getLogger(__name__)

# Keep filter keys indexed. A bounded JSON record holds remaining display/config fields;
# large results, event history and the private input live outside that record.
SCHEMA = """
CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY, client_request_id TEXT UNIQUE, status TEXT NOT NULL,
    run_epoch INTEGER NOT NULL, revision INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
    record BLOB NOT NULL
);
CREATE INDEX job_listing ON jobs(created_at_ms DESC, job_id DESC);
CREATE TABLE job_outputs (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, version INTEGER, files BLOB NOT NULL,
    PRIMARY KEY(job_id, version)
);
CREATE TABLE job_items (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, ordinal INTEGER, data BLOB NOT NULL,
    PRIMARY KEY(job_id, ordinal)
);
CREATE TABLE checkpoint_events (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, seq INTEGER, cue_id INTEGER, sub_index INTEGER,
    attempt INTEGER NOT NULL, data BLOB NOT NULL, PRIMARY KEY(job_id,seq),
    UNIQUE(job_id,cue_id,sub_index,attempt)
);
CREATE TABLE cue_results (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, cue_id INTEGER, sub_index INTEGER,
    seq INTEGER, PRIMARY KEY(job_id,cue_id,sub_index),
    FOREIGN KEY(job_id,seq) REFERENCES checkpoint_events(job_id,seq)
);
CREATE TABLE checkpoint_parts (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, part INTEGER, last_seq INTEGER, sha256 TEXT,
    PRIMARY KEY(job_id,part)
);
CREATE TABLE retry_targets (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, cue_id INTEGER, sub_index INTEGER,
    PRIMARY KEY(job_id,cue_id,sub_index)
);
CREATE TABLE asr_segments (
    job_id TEXT REFERENCES jobs ON DELETE CASCADE, segment INTEGER, data BLOB NOT NULL,
    PRIMARY KEY(job_id,segment)
);
CREATE TABLE request_tombstones (request_id TEXT PRIMARY KEY);
PRAGMA user_version=1;
"""


class JobStore:
    def __init__(self, output_root: Path):
        self.root = output_root.absolute()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="job-store")
        self._lock_file = None
        self.db: sqlite3.Connection | None = None
        self.quarantined: set[str] = set()
        self.ready = False

    def private(self, *parts: str) -> Path:
        return safe_path(self.root, ".jobstate", *parts)

    def job_path(self, job_id: str, *parts: str) -> Path:
        if not JOB_ID.fullmatch(job_id):
            raise JobError("UNSAFE_PATH")
        return self.private("jobs", job_id, *parts)

    def input_path(self, job: JobRecord) -> Path:
        if job.source_format not in {"txt", "srt", "lrc", "vtt", "mp3", "wav", "mp4", "mkv"}:
            raise JobError("UNSAFE_PATH")
        return self.job_path(job.id, "input", "source." + job.source_format)

    def output_path(self, job_id: str, version: int | None = None, *parts: str) -> Path:
        if not JOB_ID.fullmatch(job_id):
            raise JobError("UNSAFE_PATH")
        base = ("exports", f"{version:06d}") if version is not None else ()
        return safe_path(self.root, job_id, *base, *parts)

    async def call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)

    def _acquire(self):
        self.private().mkdir(parents=True, exist_ok=True)
        handle = self.private("writer.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise JobError("STORE_IN_USE", status=503) from exc
        self._lock_file = handle

    def _open(self):
        self._acquire()
        path = self.private("jobs.sqlite3")
        for suffix in ("-shm", "-wal", "-journal"):
            self.private(path.name + suffix)
        exists = path.exists()
        if exists and not path.stat().st_size:
            raise JobError("STORE_CORRUPT", status=503)
        self.db = db = sqlite3.connect(path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if exists and version != 1:
            raise JobError("UNSUPPORTED_SCHEMA", status=503)
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise JobError("STORE_CORRUPT", status=503)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        if not exists:
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
        records = self._recover()
        self.deleted = {row[0] for row in db.execute("SELECT request_id FROM request_tombstones")}
        for job in legacy_outputs(self, records):
            records[job.id] = job
        self.ready = True
        return records

    async def initialize(self):
        try:
            return await self.call(self._open)
        except BaseException:
            await self.close()
            raise

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _close(self):
        was_ready = self.ready
        self.ready = False
        try:
            if self.db is not None:
                try:
                    if self.db.in_transaction:
                        self.db.rollback()
                    elif was_ready:
                        self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                finally:
                    self.db.close()
                    self.db = None
        finally:
            if self._lock_file is not None:
                self._lock_file.close()
                self._lock_file = None

    async def close(self):
        try:
            await self.call(self._close)
        finally:
            self.pool.shutdown(wait=True)

    def _save(self, data, items=None):
        with self.transaction() as db:
            self.upsert(db, data)
            if items is not None:
                db.execute("DELETE FROM job_items WHERE job_id=?", (data["id"],))
                db.executemany("INSERT INTO job_items VALUES (?,?,?)",
                               ((data["id"], i, canonical(item)) for i, item in enumerate(items)))
                db.execute("INSERT INTO job_outputs VALUES(?,?,?)",
                           (data["id"], data["published_version"] or 0, canonical(data["outputs"])))

    @staticmethod
    def upsert(db, data):
        changed = db.execute("""
            INSERT INTO jobs VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, run_epoch=excluded.run_epoch,
                revision=excluded.revision, record=excluded.record
            WHERE jobs.run_epoch<=excluded.run_epoch AND jobs.revision<=excluded.revision
        """, (data["id"], data["client_request_id"], data["status"], data["run_epoch"],
              data["revision"], data["created_at_ms"], canonical(data)))
        if not changed.rowcount:
            raise JobError("STALE_WORKER")

    async def save(self, job: JobRecord, publish: bool = False):
        await self.call(self._save, job.to_store_dict(), job._items if publish else None)

    def _recover(self):
        result = {}
        for row in self.db.execute("SELECT * FROM jobs").fetchall():
            jid = row["job_id"]
            try:
                data = json.loads(row["record"])
                if (not JOB_ID.fullmatch(jid) or data["id"] != jid or data["status"] != row["status"]
                        or data["status"] not in ACTIVE_STATUSES | TERMINAL_STATUSES | {"paused", "interrupted"}
                        or data["run_epoch"] != row["run_epoch"] or data["revision"] != row["revision"]
                        or data["client_request_id"] != row["client_request_id"]):
                    raise ValueError
                job = JobRecord.from_store_dict(data, self.root)
                for value in (job.created_at_ms, job.updated_at_ms, job.revision, job.run_epoch,
                              job.checkpoint_seq, job.current_item, job.total_items, job.bytes_received,
                              job.total_chars, job.failed_cues, job.truncated_cues, job.result_revision):
                    if type(value) is not int or not 0 <= value < 2**63:
                        raise ValueError
                if not isinstance(job.outputs, list) or not isinstance(job.policy, dict):
                    raise ValueError
                if not isinstance(job.policy.get("profile", {}), dict):
                    raise ValueError
                job.to_summary()
                self.input_path(job)
                self.output_path(jid, None, job.safe_stem)
                if job.status == "uploading":
                    job.transition("failed")
                    job.error_code = "UPLOAD_INCOMPLETE"
                    job.recoverable = False
                elif job.status == "cancelling":
                    job.transition("cancelled")
                elif job.status in ACTIVE_STATUSES:
                    job.transition("interrupted")
                    job.recoverable = True
                if (job.recoverable or job.status == "paused") and not self.input_path(job).is_file():
                    job.transition("failed")
                    job.error_code = "INPUT_MISSING"
                    job.recoverable = False
                for output in job.outputs:
                    if not isinstance(output, dict) or not isinstance(output.get("key"), str):
                        raise ValueError
                    path = self.output_path(jid, job.published_version, output["filename"])
                    if path.is_file() and path.stat().st_size == output["bytes"]:
                        job._file_map[output["key"]] = (path, output["filename"])
                    else:
                        job.error_code = "OUTPUT_DAMAGED"
                if data != job.to_store_dict():
                    self._save(job.to_store_dict())
                repair_parts(self, job)
                result[jid] = job
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError, JobError, OSError):
                self.quarantined.add(jid)
                logger.warning("Isolated an invalid job record")
        return result

    def items(self, jid: str, offset: int, limit: int):
        # Reads run together on the single database thread. A new publication
        # cannot interleave between the revision lookup and reading this page.
        rec = self.db.execute("SELECT record FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if rec is None:
            raise JobError("JOB_NOT_FOUND", status=404)
        data = json.loads(rec[0])
        rows = self.db.execute("SELECT data FROM job_items WHERE job_id=? ORDER BY ordinal LIMIT ? OFFSET ?",
                               (jid, limit, offset))
        page = [json.loads(row[0]) for row in rows]
        total = data["total_items"] if data["published_version"] else 0
        return dict(items=page, total=total, has_more=offset + len(page) < total,
                    result_revision=data["result_revision"], published_version=data["published_version"])

    def items_for_version(self, jid: str, expected_version: int):
        # Single-thread snapshot guarantees items belong to expected_version.
        rec = self.db.execute("SELECT record FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if rec is None:
            return None
        data = json.loads(rec[0])
        if data.get("delete_pending") or data.get("published_version") != expected_version:
            return None
        rows = self.db.execute(
            "SELECT data FROM job_items WHERE job_id=? ORDER BY ordinal",
            (jid,),
        )
        return [json.loads(row[0]) for row in rows]

    def start_retry(self, data):
        jid = data["id"]
        with self.transaction() as db:
            db.execute("DELETE FROM retry_targets WHERE job_id=?", (jid,))
            targets = db.execute("""
                INSERT INTO retry_targets
                SELECT job_id,cue_id,sub_index FROM cue_results JOIN checkpoint_events
                USING(job_id,seq,cue_id,sub_index)
                WHERE job_id=? AND json_extract(CAST(data AS TEXT),'$.outcome') IN ('failed','truncated')
            """, (jid,))
            if not targets.rowcount:
                raise JobError("NO_FAILED_CUES")
            self.upsert(db, data)

    def outputs(self, jid, version):
        row = self.db.execute("SELECT files FROM job_outputs WHERE job_id=? AND version=?", (jid, version)).fetchone()
        return json.loads(row[0]) if row else []

    def check_file(self, jid, version, key, files):
        for output in files:
            if output["key"] != key or output["version"] != version:
                continue
            path = self.output_path(jid, version, output["filename"])
            if (path.is_file() and path.stat().st_size == output["bytes"]
                    and file_hash(path) == output["sha256"]):
                return path, output["filename"]
        return None

    def verify_input(self, job: JobRecord):
        path = self.input_path(job)
        if not path.is_file() or not job.input_sha256 or file_hash(path) != job.input_sha256:
            raise JobError("INPUT_DAMAGED")
        return path
