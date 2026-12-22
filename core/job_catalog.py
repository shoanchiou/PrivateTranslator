"""Read-only legacy discovery, version-aware job projections and catalog maintenance."""
from __future__ import annotations

import json
import re
from pathlib import Path

from core.job_exports import FORMAT_LABELS, build_format_specs_for_source, sort_primary_first
from core.languages import DEFAULT_TARGET_LANG
from core.offline_asr import ASR_NAMES
from core.job_files import JOB_ID, file_hash
from core.job_models import ACTIVE_STATUSES, JobError, JobRecord

_LEGACY = re.compile(r"(.+)\.(zh_tw|bilingual)\.(txt|srt|lrc)$")


def legacy_outputs(store, known):
    for folder in store.root.iterdir():
        jid = folder.name
        if not JOB_ID.fullmatch(jid) or jid in known or jid in store.quarantined:
            continue
        try:
            folder = store.output_path(jid)
            if not folder.is_dir() or store.job_path(jid).exists():
                continue
            stamp = folder.stat().st_mtime
            job = JobRecord(jid, jid, jid, "legacy", "legacy", "", "", False, "", str(folder),
                            stamp, status="legacy", stage="done", created_at_ms=int(stamp * 1000),
                            updated_at_ms=int(stamp * 1000))
            for entry in sorted(folder.iterdir()):
                match = _LEGACY.fullmatch(entry.name)
                if not match or not store.output_path(jid, None, entry.name).is_file():
                    continue
                stem, mode, fmt = match.groups()
                key = f"{fmt}_{'zh' if mode == 'zh_tw' else 'bilingual'}"
                if key in job._file_map:
                    continue
                job.filename = stem
                job.outputs.append({"key": key, "label": FORMAT_LABELS.get(key, entry.name), "filename": entry.name,
                                    "format": fmt, "mode": "translation" if mode == "zh_tw" else mode,
                                    "bytes": entry.stat().st_size, "url": f"/v1/jobs/{jid}/download/{key}"})
                job._file_map[key] = (entry, entry.name)
            if job.outputs:
                job.outputs = sort_primary_first(job.outputs)
                yield job
        except (JobError, OSError):
            continue


def capabilities(job):
    legacy = job.status == "legacy"
    writable = not (legacy or job.delete_pending or job._publishing)
    idle = writable and job.status not in ACTIVE_STATUSES
    resumable = job.status == "paused" or (job.status in ("failed", "interrupted") and job.recoverable)
    return {
        "legacy": legacy, "can_pause": writable and job.status in ("running", "queued"),
        "can_resume": idle and resumable and not job.archived,
        "can_retry_failed": idle and job.status == "completed_with_errors" and not job.archived,
        "can_cancel": writable and job.status in ACTIVE_STATUSES | {"paused", "interrupted"},
        "can_archive": idle and not job.archived, "can_restore": idle and job.archived,
        "can_delete": idle or job.delete_pending,
        "can_download": not job.delete_pending and bool(job._file_map),
        "can_open_folder": not job.delete_pending and bool(job._file_map),
    }


def _available_formats(job):
    if job.delete_pending:
        return []
    if job.status == "legacy":
        return [
            {
                "key": o["key"],
                "label": o["label"],
                "filename": o["filename"],
                "format": o["format"],
                "mode": o["mode"],
                "url": o["url"],
                "on_demand": False,
            }
            for o in sort_primary_first(list(job.outputs))
        ]
    if not job.published_version or not job.document_sha256:
        return [
            {
                "key": o["key"],
                "label": o["label"],
                "filename": o["filename"],
                "format": o["format"],
                "mode": o["mode"],
                "url": o["url"],
                "on_demand": False,
            }
            for o in sort_primary_first(list(job.outputs))
        ]
    disk_by_key = {o["key"]: o for o in job.outputs}
    out = []
    target_lang = job.policy.get("target_lang", DEFAULT_TARGET_LANG)
    for key, label, dl_name, out_fmt, out_mode in build_format_specs_for_source(job.source_format, job.safe_stem, target_lang):
        disk = disk_by_key.get(key)
        if disk:
            out.append({
                "key": key,
                "label": label,
                "filename": disk["filename"],
                "format": out_fmt,
                "mode": out_mode,
                "url": disk["url"],
                "on_demand": False,
            })
        else:
            out.append({
                "key": key,
                "label": label,
                "filename": dl_name,
                "format": out_fmt,
                "mode": out_mode,
                "url": f"/v1/jobs/{job.id}/download/{key}?version={job.published_version}",
                "on_demand": True,
            })
    return out


def project(job, instance, *, detail=False):
    data = job.to_dict() if detail else job.to_summary()
    if job.policy.get("version") == 2:
        data.update(
            detected_source_lang=job.detected_source_lang,
            asr_engine=job.asr_engine,
            asr_name=ASR_NAMES.get(job.asr_engine),
            translation_model=job.policy["profile"]["model"],
        )
    return {
        **data, **capabilities(job), "instance_id": instance, "schema_version": 1,
        "revision": job.revision, "result_revision": job.result_revision,
        "source_lang": job.policy.get("source_lang"), "target_lang": job.policy.get("target_lang", DEFAULT_TARGET_LANG),
        "run_kind": job.run_kind, "published_version": job.published_version,
        "available_formats": _available_formats(job),
        "checkpoint": {"event_seq": job.checkpoint_seq, "last_cue_id": job.last_cue_id,
                       "saved_at_ms": job.checkpoint_ms},
        "created_at_ms": job.created_at_ms, "updated_at_ms": job.updated_at_ms,
        "archived": job.archived, "delete_pending": job.delete_pending, "error_code": job.error_code,
        "requires_remote_confirmation": job.policy.get("profile", {}).get("kind") == "openai_compat",
        "expected_endpoint_sig": job.expected_endpoint_sig,
    }


def listing(jobs, instance, limit, cursor, archived, q: str | None = None):
    needle = (q or "").strip().lower()
    eligible = [
        job for job in jobs._jobs.values()
        if job.archived == archived and (not needle or needle in (job.filename or "").lower())
    ]
    active = [job for job in eligible if job.status in ACTIVE_STATUSES]
    past = sorted((job for job in eligible if job.status not in ACTIVE_STATUSES),
                  key=lambda j: (j.created_at_ms, j.id), reverse=True)
    if cursor:
        if not re.fullmatch(r"[0-9]{1,19}-[0-9a-f]{12}", cursor):
            raise JobError("INVALID_ARGUMENT", status=400)
        stamp, jid = cursor.split("-")
        past = [j for j in past if (j.created_at_ms, j.id) < (int(stamp), jid)]
    pinned = [] if cursor else active
    page = past[:max(1, limit - len(pinned))]
    more = len(page) < len(past)
    stats = jobs.get_queue_stats()
    return {
        "instance_id": instance, "jobs": [project(j, instance) for j in pinned + page],
        **stats, "occupied_slots": sum(stats.values()), "max_in_flight_jobs": jobs.capacity,
        "paused_count": sum(j.status == "paused" for j in eligible),
        "interrupted_count": sum(j.status == "interrupted" for j in eligible),
        "next_cursor": f"{page[-1].created_at_ms}-{page[-1].id}" if more else None, "has_more": more,
    }


def delete_registered(store, job):
    """Remove only exact registered files. Never recurse through an output directory."""
    jid = job.id
    paths = [store.input_path(job)]
    paths.extend(store.job_path(jid, name) for name in ("glossary.json", "document.json", "manifest.json", "cues.jsonl"))
    for row in store.db.execute("SELECT part FROM checkpoint_parts WHERE job_id=?", (jid,)):
        paths.append(store.job_path(jid, "checkpoints", f"part-{row[0]:06d}.jsonl"))
    for version, files in store.db.execute("SELECT version,files FROM job_outputs WHERE job_id=?", (jid,)):
        for output in json.loads(files):
            path = store.output_path(jid, version, output["filename"])
            if path.is_file() and file_hash(path) == output["sha256"]:
                paths.append(path)
    for path in paths:
        path.unlink(missing_ok=True)
    directories = {path.parent for path in paths} | {store.job_path(jid), store.output_path(jid),
                                                     store.output_path(jid, None, "exports")}
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass  # user files and unknown artifacts are left in place
    with store.transaction() as db:
        if job.client_request_id:
            db.execute("INSERT INTO request_tombstones VALUES (?)", (job.client_request_id,))
        db.execute("DELETE FROM jobs WHERE job_id=?", (jid,))
