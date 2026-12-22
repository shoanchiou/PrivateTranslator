"""Checkpoint final VAD segments, never provisional merges or the decoder position."""
from __future__ import annotations

import json

from core.job_files import canonical, digest
from core.job_models import JobError
from core.media import MediaCancelledError


class SegmentReplay:
    """Used only on the media thread. The SQLite worker never waits on media."""

    def __init__(self, store, job):
        self.store = store
        self.job = job
        self.index = 0
        self.epoch = job.run_epoch

    def is_set(self):
        return any(e.is_set() for e in (self.job._cancel_event, self.job._shutdown_event, self.job._pause_event))

    def _read(self):
        row = self.store.db.execute("SELECT data FROM asr_segments WHERE job_id=? AND segment=?",
                                    (self.job.id, self.index)).fetchone()
        return json.loads(row[0]) if row else None

    def _append(self, data):
        with self.store.transaction() as db:
            row = db.execute("SELECT run_epoch FROM jobs WHERE job_id=?", (self.job.id,)).fetchone()
            if row is None or row[0] != self.epoch:
                raise JobError("STALE_WORKER")
            db.execute("INSERT INTO asr_segments VALUES (?,?,?)", (self.job.id, self.index, canonical(data)))

    def __call__(self, segment, recognize):
        if self.is_set():
            raise MediaCancelledError()
        signature = {
            "start_ms": segment.start_ms, "end_ms": segment.end_ms,
            "pcm_sha256": digest(segment.pcm_16k.tobytes()),
            "asr": self.job.policy["asr"], "input": self.job.input_sha256,
        }
        if self.job.policy.get("version") == 2:
            signature["language"] = self.job.detected_source_lang
            signature["engine"] = self.job.asr_engine
        old = self.store.pool.submit(self._read).result()
        if old is not None:
            if old["signature"] != signature or not isinstance(old["text"], str):
                raise JobError("ASR_SEGMENT_MISMATCH")
            text = old["text"]
        else:
            text = recognize()
            self.store.pool.submit(self._append, {"signature": signature, "text": text}).result()
        self.index += 1
        return text

    def finish(self):
        if self._read() is not None:
            raise JobError("ASR_SEGMENT_MISMATCH")
