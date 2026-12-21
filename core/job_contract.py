"""Stable local document and sub-line checkpoint format."""
from __future__ import annotations

import json
from dataclasses import asdict, fields

from core.job_files import atomic_write, canonical, digest
from core.job_models import JobError, now_ms
from core.subtitles import Cue, LrcEvent, SubtitleDocument


def seal_document(store, job, doc):
    metadata = {f.name: getattr(doc, f.name) for f in fields(doc) if f.name not in {"cues", "lrc_events"}}
    metadata["lrc_events"] = None if doc.lrc_events is None else [asdict(e) for e in doc.lrc_events]
    cues = b"".join(canonical(asdict(cue)) + b"\n" for cue in doc.cues)
    document = canonical({"schema_version": 1, "job_id": job.id, "metadata": metadata,
                          "cues_sha256": digest(cues), "input_sha256": job.input_sha256})
    atomic_write(store.job_path(job.id, "cues.jsonl"), cues)
    atomic_write(store.job_path(job.id, "document.json"), document)
    atomic_write(store.job_path(job.id, "manifest.json"), canonical({
        "schema_version": 1, "job_id": job.id, "document_sha256": digest(document),
        "contract_sha256": job.contract_sha256, "input_sha256": job.input_sha256,
        "config": job.policy,
    }))
    return digest(document)


def load_document(store, job):
    try:
        data = store.job_path(job.id, "document.json").read_bytes()
        if digest(data) != job.document_sha256:
            raise ValueError
        header = json.loads(data)
        raw = store.job_path(job.id, "cues.jsonl").read_bytes()
        if (header["schema_version"] != 1 or header["job_id"] != job.id or
                header["input_sha256"] != job.input_sha256 or header["cues_sha256"] != digest(raw)):
            raise ValueError
        metadata = header["metadata"]
        if metadata["lrc_events"] is not None:
            metadata["lrc_events"] = [LrcEvent(**e) for e in metadata["lrc_events"]]
        return SubtitleDocument(cues=[Cue(**json.loads(line)) for line in raw.splitlines()], **metadata)
    except (KeyError, TypeError, OSError, ValueError) as exc:
        raise JobError("CHECKPOINT_INVALID") from exc


def make_event(job, cue_id, index, sub, result, attempt, cue_end):
    outcome = ("blank" if result is None else "truncated" if result.truncated
               else "ok" if result.ok else "failed")
    return {
        "schema_version": 1, "job_id": job.id, "contract_sha256": job.contract_sha256,
        "event_seq": job.checkpoint_seq + 1, "cue_id": cue_id, "sub_index": index,
        "attempt": attempt, "source_sha256": digest(sub.encode()), "source_text": sub,
        "outcome": outcome, "cue_end": cue_end,
        "zh_tw": result.zh_tw if result and result.ok else sub,
        "zh_raw": result.zh_raw if result and result.ok else "",
        "truncated": bool(result and result.truncated),
        "error_code": outcome.upper() if outcome in ("failed", "truncated") else None,
        "provider_id": result.provider_id if result else None,
        "used_fallback": bool(result and result.used_fallback_provider),
        "created_at_ms": now_ms(),
    }


def merge_checkpoint_records(job, document, records):
    """Validate the full committed prefix before any call to a translation provider."""
    sources = {(c.id, i): sub for c in document.cues for i, sub in enumerate(c.text.split("\n"))}
    merged = {}
    seq = 0
    for row in records:
        key = (row["cue_id"], row["sub_index"])
        prev = merged.get(key)
        if prev == row:
            continue
        seq += 1
        if (key not in sources or row["schema_version"] != 1 or row["job_id"] != job.id
                or row["contract_sha256"] != job.contract_sha256 or row["event_seq"] != seq
                or row["source_text"] != sources[key] or row["source_sha256"] != digest(sources[key].encode())
                or row["outcome"] not in {"ok", "blank", "failed", "truncated"}
                or row["attempt"] != (prev["attempt"] + 1 if prev else 1)
                or (prev and prev["outcome"] not in {"failed", "truncated"})):
            raise JobError("CHECKPOINT_INVALID")
        merged[key] = row
    if seq != job.checkpoint_seq:
        raise JobError("CHECKPOINT_INVALID")
    return merged
