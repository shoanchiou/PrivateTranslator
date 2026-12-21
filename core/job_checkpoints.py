"""Sub-line commits and regenerable JSONL snapshots. Runs on the SQLite worker."""
from __future__ import annotations

import json

from core.job_contract import merge_checkpoint_records
from core.job_files import atomic_write, canonical, digest
from core.job_models import JobError

PART_CUES = 64


def read_events(store, jid):
    return (json.loads(row[0]) for row in store.db.execute(
        "SELECT data FROM checkpoint_events WHERE job_id=? ORDER BY seq", (jid,)))


def restore(store, job, document):
    try:
        events = merge_checkpoint_records(job, document, read_events(store, job.id))
        targets = {tuple(row) for row in store.db.execute(
            "SELECT cue_id,sub_index FROM retry_targets WHERE job_id=?", (job.id,))}
        return events, targets
    except (KeyError, ValueError, TypeError) as exc:
        raise JobError("CHECKPOINT_INVALID") from exc


def commit(store, data, event):
    jid, seq = data["id"], event["event_seq"]
    key = jid, event["cue_id"], event["sub_index"]
    with store.transaction() as db:
        row = db.execute("SELECT run_epoch,status FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if not row or row["run_epoch"] != data["run_epoch"] or row["status"] not in ("running", "pausing", "cancelling"):
            raise JobError("STALE_WORKER")
        if data["run_kind"] == "retry_failed":
            changed = db.execute("DELETE FROM retry_targets WHERE job_id=? AND cue_id=? AND sub_index=?", key)
            if changed.rowcount != 1:
                raise JobError("CHECKPOINT_INVALID")
        db.execute("INSERT INTO checkpoint_events VALUES(?,?,?,?,?,?)",
                   (jid, seq, *key[1:], event["attempt"], canonical(event)))
        db.execute("INSERT OR REPLACE INTO cue_results VALUES(?,?,?,?)", (*key, seq))
        store.upsert(db, data)


def write_part(store, jid, number, rows):
    content = b"".join(canonical(row) + b"\n" for row in rows)
    path = store.job_path(jid, "checkpoints", f"part-{number:06d}.jsonl")
    if not path.is_file() or path.read_bytes() != content:
        atomic_write(path, content)
    with store.transaction() as db:
        db.execute("INSERT OR REPLACE INTO checkpoint_parts VALUES (?,?,?,?)",
                   (jid, number, rows[-1]["event_seq"], digest(content)))


def repair_parts(store, job):
    if not job.checkpoint_seq:
        return
    part = 1
    rows = []
    count = 0
    for row in read_events(store, job.id):
        rows.append(row)
        count += int(row["cue_end"])
        if count == PART_CUES:
            write_part(store, job.id, part, rows)
            rows = []
            count = 0
            part += 1


async def checkpoint(store, job, event, completed):
    data = job.to_store_dict()
    updates = {
        "checkpoint_seq": event["event_seq"], "last_cue_id": event["cue_id"],
        "checkpoint_ms": event["created_at_ms"], "result_revision": job.result_revision + 1,
        "current_item": completed, "updated_at_ms": event["created_at_ms"],
    }
    data.update(updates)
    await store.call(commit, store, data, event)
    for name, value in updates.items():
        setattr(job, name, value)
    if event["cue_end"] and completed % PART_CUES == 0:
        await store.call(seal_next, store, job.id)


def seal_next(store, jid):
    last = store.db.execute("SELECT count(*),coalesce(max(last_seq),0) FROM checkpoint_parts WHERE job_id=?",
                            (jid,)).fetchone()
    rows, count = [], 0
    for row in store.db.execute("SELECT data FROM checkpoint_events WHERE job_id=? AND seq>? ORDER BY seq",
                                (jid, last[1])):
        event = json.loads(row[0])
        rows.append(event)
        count += int(event["cue_end"])
        if count == PART_CUES:
            write_part(store, jid, last[0] + 1, rows)
            break
