"""Portable v1 jobs. Offline data exchange only, without provider or write-back operations."""
from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from core.job_checkpoints import PART_CUES, read_events
from core.job_contract import merge_checkpoint_records
from core.job_files import JOB_ID, canonical, digest, durable_write, safe_path
from core.job_models import ACTIVE_STATUSES, JobError, JobRecord
from core.job_policy import read_snapshot
from core.job_store import JobStore
from core.subtitles import Cue, LrcEvent, SubtitleDocument

MAX_BUNDLE_BYTES = 256 * 1024 * 1024
PRIVATE = re.compile(
    r"(?:\b[a-z]:[\\/]|\\\\[^\\]|(?:^|\s)/(?!/)\w[\w.-]*/|file://|"
    r"\b(?:authorization|api[_-]?key|session[_-]?token)\s*[:=]|\bbearer\s+\S+|\bsk-[\w-]{12,})", re.I
)


@dataclass(frozen=True)
class JobSnapshot:
    """Standalone, immutable bytes. No filesystem references or live database objects."""
    metadata: bytes
    cues: bytes
    events: tuple[bytes, ...]


@dataclass(frozen=True)
class ValidatedBundle:
    snapshot: JobSnapshot


@dataclass(frozen=True)
class MergePlan:
    new_events: tuple[bytes, ...]
    document: SubtitleDocument
    missing: tuple[tuple[int, int], ...]


def _require(condition):
    if not condition:
        raise JobError("BUNDLE_INVALID")


def _snapshot(store, jid):
    store.job_path(jid)
    row = store.db.execute("SELECT record FROM jobs WHERE job_id=?", (jid,)).fetchone()
    if not row or jid in store.quarantined:
        raise JobError("JOB_NOT_FOUND", status=404)
    job = JobRecord.from_store_dict(json.loads(row[0]), store.root)
    if job.id != jid or job.status in ACTIVE_STATUSES or job.delete_pending or not job.document_sha256:
        raise JobError("INVALID_JOB_STATE")
    path = store.verify_input(job)
    glossary = read_snapshot(store, job)
    events = tuple(canonical(event) for event in read_events(store, jid))
    _require(len(events) == job.checkpoint_seq)
    latest = {}
    for raw in events:
        event = json.loads(raw)
        latest[event["cue_id"], event["sub_index"]] = event["event_seq"]
    current = {(cue, sub): seq for cue, sub, seq in store.db.execute(
        "SELECT cue_id,sub_index,seq FROM cue_results WHERE job_id=?", (jid,))}
    _require(current == latest)
    meta = {
        "schema_version": 1, "bundle_version": 1, "job_id": jid, "created_at_ms": job.created_at_ms,
        "input": {"filename": job.filename, "size": path.stat().st_size, "sha256": job.input_sha256,
                  "source_format": job.source_format},
        "contract_sha256": job.contract_sha256, "config_sha256": digest(canonical(job.policy)),
        "glossary_sha256": job.policy["glossary"], "document_sha256": job.document_sha256,
        "config": job.policy, "glossary": glossary,
        "document": json.loads(store.job_path(jid, "document.json").read_bytes()),
    }
    return JobSnapshot(canonical(meta), store.job_path(jid, "cues.jsonl").read_bytes(), events)


async def snapshot_job(store: JobStore, job_id: str) -> JobSnapshot:
    """Take one serialized view of an inactive job, including its unsealed event tail."""
    return await store.call(_snapshot, store, job_id)


def _check_public(value):
    if isinstance(value, str):
        _require(not PRIVATE.search(value))
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_public(key)
            _check_public(item)
    elif isinstance(value, list):
        for item in value:
            _check_public(item)


def _validate_config(config):
    _require(set(config) == {"version", "source_lang", "target_lang", "mode", "asr_mode", "encoding",
                             "profile", "fallback", "history_turns", "opencc", "asr", "glossary"})
    styles = {"sakura", "general", "galtransl"}
    if config["version"] == 2:
        from core.languages import normalize_source_language, normalize_target_language

        try:
            _require(config["source_lang"] == normalize_source_language(config["source_lang"]))
            _require(config["target_lang"] == normalize_target_language(config["target_lang"]))
        except ValueError as exc:
            raise JobError("BUNDLE_INVALID") from exc
        styles.add("index_translate")
    else:
        _require(config["version"] == 1 and config["target_lang"] == "zh-TW")
    _require(isinstance(config["profile"], dict))
    for profile in (config["profile"], config["fallback"]):
        if profile is None:
            continue
        _require(set(profile) == {"id", "kind", "endpoint", "model", "style", "num_ctx", "system", "options"})
        _require(profile["kind"] in {"ollama", "openai_compat"} and profile["style"] in styles)
        _require(isinstance(profile["endpoint"], str) and not any(ch in profile["endpoint"] for ch in "?#@"))
        for opts in profile["options"]:
            _require(set(opts) <= {"temperature", "top_p", "repeat_penalty", "repeat_last_n", "num_predict"})
            _require(all(type(v) in (int, float) for v in opts.values()))


def _decode(snapshot):
    m = json.loads(snapshot.metadata)
    _require(set(m) == {"schema_version", "bundle_version", "job_id", "created_at_ms", "input",
                        "contract_sha256", "config_sha256", "glossary_sha256", "document_sha256",
                        "config", "glossary", "document"})
    _require(m["bundle_version"] == m["schema_version"] == 1 and JOB_ID.fullmatch(m["job_id"]))
    _check_public(m)
    _validate_config(m["config"])
    src = m["input"]
    _require(set(src) == {"filename", "size", "sha256", "source_format"})
    _require(re.fullmatch(r"[0-9a-f]{64}", src["sha256"]) and type(src["size"]) is int and src["size"] > 0)
    _require(PureWindowsPath(src["filename"]).name == src["filename"] and ":" not in src["filename"])
    _require(src["source_format"] in {"srt", "vtt", "lrc", "txt", "wav", "mp3", "mp4", "mkv"})
    _require(digest(canonical(m["config"])) == m["contract_sha256"] == m["config_sha256"])
    _require(digest(canonical(m["glossary"])) == m["glossary_sha256"] == m["config"]["glossary"])
    _require(all(isinstance(v, str) for v in m["glossary"].values()))
    header = m["document"]
    _require(set(header) == {"schema_version", "job_id", "input_sha256", "cues_sha256", "metadata"})
    _require(header["schema_version"] == 1 and header["job_id"] == m["job_id"])
    _require(digest(canonical(header)) == m["document_sha256"] and header["input_sha256"] == src["sha256"])
    _require(header["cues_sha256"] == digest(snapshot.cues))
    cues = [Cue(**json.loads(line)) for line in snapshot.cues.splitlines()]
    _require(cues and snapshot.cues.endswith(b"\n"))
    for i, cue in enumerate(cues, 1):
        _require(type(cue.id) is int and cue.id == i and isinstance(cue.text, str))
        _require(not cue.translation and not cue.error and not cue.truncated)
        _check_public(cue.text)
    meta = dict(header["metadata"])
    if meta["lrc_events"] is not None:
        meta["lrc_events"] = [LrcEvent(**e) for e in meta["lrc_events"]]
    doc = SubtitleDocument(cues=cues, **meta)
    events = [json.loads(raw) for raw in snapshot.events]
    end_indices = {cue.id: cue.text.count("\n") for cue in cues}
    order = iter((cid, sub) for cid, last in end_indices.items() for sub in range(last + 1))
    for i, event in enumerate(events, 1):
        _require(set(event) == {"schema_version", "job_id", "contract_sha256", "event_seq", "cue_id",
                                "sub_index", "attempt", "source_sha256", "source_text", "outcome",
                                "cue_end", "zh_tw", "zh_raw", "truncated", "error_code", "provider_id",
                                "used_fallback", "created_at_ms"})
        _check_public(event)
        _require(type(event["event_seq"]) is int and event["event_seq"] == i)
        _require(type(event["cue_id"]) is int and type(event["sub_index"]) is int)
        _require(1 <= event["cue_id"] <= len(cues) and type(event["attempt"]) is int)
        if event["attempt"] == 1:
            _require((event["cue_id"], event["sub_index"]) == next(order, None))
        _require(event["cue_end"] is (event["sub_index"] == end_indices[event["cue_id"]]))
        _require((event["outcome"] == "blank") == (not event["source_text"].strip()))
        _require(event["truncated"] is (event["outcome"] == "truncated"))
        _require(isinstance(event["zh_tw"], str) and isinstance(event["zh_raw"], str))
        _require(type(event["used_fallback"]) is bool)
        if event["outcome"] in ("failed", "blank"):
            _require(event["zh_tw"] == event["source_text"] and not event["zh_raw"])
        if event["outcome"] == "ok":
            _require(event["zh_tw"].strip() and event["zh_raw"].strip())
        provider = m["config"]["fallback" if event["used_fallback"] else "profile"]
        if event["provider_id"] is not None:
            _require(provider and event["provider_id"] == provider["id"])
    contract = SimpleNamespace(id=m["job_id"], contract_sha256=m["contract_sha256"], checkpoint_seq=len(events))
    merged = merge_checkpoint_records(contract, doc, events)
    return m, doc, events, merged


def _assemble(snapshot):
    """Derive all paths and file contents from validated records, never from supplied paths."""
    m, doc, events, merged = _decode(snapshot)
    files = {}

    def add(path, content, **extra):
        files[path] = content
        return {"path": path, "sha256": digest(content), **extra}

    m["cues"] = add("cues.jsonl", snapshot.cues, count=len(doc.cues))
    parts = m["checkpoints"] = []
    start, count = 0, 0
    for i, event in enumerate(events, 1):
        count += int(event["cue_end"])
        if count == PART_CUES or i == len(events):
            number = len(parts) + 1
            data = b"".join(raw + b"\n" for raw in snapshot.events[start:i])
            parts.append(add(f"checkpoints/part-{number:06d}.jsonl", data, part_no=number,
                             first_seq=start + 1, last_seq=i, record_count=i - start))
            start, count = i, 0
    result = b"".join(canonical(merged[key]) + b"\n" for key in sorted(merged))
    m["result"] = add("results/result.jsonl", result, record_count=len(merged)) if merged else None
    files["manifest.json"] = canonical(m) + b"\n"
    _require(sum(map(len, files.values())) <= MAX_BUNDLE_BYTES)
    return m, files


def _local_root(root):
    path = Path(root).absolute()
    _require(not str(path).startswith(("\\\\", "//")) and ".." not in path.parts)
    for ancestor in reversed(path.parents):
        safe_path(ancestor)
    return safe_path(path)


def export_bundle(snapshot: JobSnapshot, destination: Path) -> dict:
    """Write exclusively into a new local directory, publishing its manifest last."""
    manifest, files = _assemble(snapshot)
    root = _local_root(destination)
    root.mkdir()
    for name, content in files.items():
        path = safe_path(root, *name.split("/"))
        path.parent.mkdir(exist_ok=True)
        durable_write(path, content)
    return manifest


def validate_bundle(bundle_root: Path) -> ValidatedBundle:
    """Read a bounded set of regular files with fixed names. No links or external references."""
    root = _local_root(bundle_root)
    budget = MAX_BUNDLE_BYTES

    def read(name):
        nonlocal budget
        path = safe_path(root, *name.split("/"))
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= budget)
        with path.open("rb") as fh:
            raw = fh.read(info.st_size + 1)
        _require(len(raw) == info.st_size)
        budget -= len(raw)
        return raw

    try:
        manifest = json.loads(read("manifest.json"))
        meta = dict(manifest)
        entries = meta.pop("checkpoints")
        _require(isinstance(entries, list) and len(entries) <= 100_000)
        _require(meta.pop("cues")["path"] == "cues.jsonl")
        cues = read("cues.jsonl")
        events = []
        for i, entry in enumerate(entries, 1):
            name = f"checkpoints/part-{i:06d}.jsonl"
            _require(entry["path"] == name)
            part = read(name)
            _require(part.endswith(b"\n") and digest(part) == entry["sha256"])
            events.extend(part[:-1].split(b"\n"))
        result = meta.pop("result")
        snapshot = JobSnapshot(canonical(meta), cues, tuple(events))
        expected, files = _assemble(snapshot)
        _require(canonical(expected) == canonical(manifest))
        if result is not None:
            _require(files["results/result.jsonl"] == read("results/result.jsonl"))
        return ValidatedBundle(snapshot)
    except (OSError, AttributeError, KeyError, TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise JobError("BUNDLE_INVALID") from exc


def merge_bundle_results(local_contract: JobSnapshot, bundle: ValidatedBundle) -> MergePlan:
    """Plan only an append-only extension of the local contract, without modifying any job."""
    incoming = bundle.snapshot
    _require(local_contract.metadata == incoming.metadata and local_contract.cues == incoming.cues)
    n = len(local_contract.events)
    _require(local_contract.events[:len(incoming.events)] == incoming.events[:n])
    _, doc, _, effective = _decode(incoming if len(incoming.events) > n else local_contract)
    missing = []
    for cue in doc.cues:
        keys = [(cue.id, i) for i, _ in enumerate(cue.text.split("\n"))]
        absent = [key for key in keys if key not in effective]
        if absent:
            missing.extend(absent)
            continue
        rows = [effective[key] for key in keys]
        cue.translation = "\n".join(row["zh_tw"] for row in rows)
        cue.truncated = any(row["truncated"] for row in rows)
        cue.error = "; ".join(row["error_code"] for row in rows if row["error_code"]) or None
    return MergePlan(incoming.events[n:], doc, tuple(missing))
