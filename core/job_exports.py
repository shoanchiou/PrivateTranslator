"""Render job outputs, commit files with rollback and publish the download index."""
from __future__ import annotations

import asyncio
import copy
import time
import uuid
import logging
import os
from pathlib import Path
from typing import Any

from core.job_files import digest, durable_write, safe_path
from core.job_models import PREVIEW_LIMIT, JobRecord
from core.languages import DEFAULT_TARGET_LANG, language_name, normalize_target_language
from core.media import MediaCancelledError
from core.subtitles import SubtitleDocument, render_document

logger = logging.getLogger(__name__)


def safe_unlink(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError as exc:
        logger.debug("Cleanup unlink warning for %s: %r", path, exc)


def safe_rmdir_if_empty(directory: Path) -> None:
    try:
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
    except OSError:
        pass


FORMAT_LABELS: dict[str, str] = {
    "srt_bilingual": "雙語 SRT",
    "srt_zh": "繁中 SRT",
    "txt_bilingual": "雙語 TXT",
    "txt_zh": "繁中 TXT",
    "lrc_bilingual": "雙語 LRC",
    "lrc_zh": "繁中 LRC",
}


def build_export_specs(
    doc: SubtitleDocument,
    stem: str,
    *,
    primary_only: bool = False,
    target_lang: str = DEFAULT_TARGET_LANG,
) -> list[tuple[str, str, str, str, str]]:
    # (key, label, download_filename, format, mode)
    if doc.source_format == "txt":
        if primary_only:
            return [("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual")]
        return [
            _translation_spec(stem, "txt", target_lang),
            ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
        ]
    if primary_only:
        return [("srt_bilingual", "雙語 SRT", f"{stem}.bilingual.srt", "srt", "bilingual")]
    return [
        _translation_spec(stem, "srt", target_lang),
        ("srt_bilingual", "雙語 SRT", f"{stem}.bilingual.srt", "srt", "bilingual"),
        _translation_spec(stem, "txt", target_lang),
        ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
        _translation_spec(stem, "lrc", target_lang),
        ("lrc_bilingual", "雙語 LRC", f"{stem}.bilingual.lrc", "lrc", "bilingual"),
    ]


def _translation_spec(stem: str, fmt: str, target_lang: str) -> tuple[str, str, str, str, str]:
    lang = normalize_target_language(target_lang)
    label = "繁中" if lang == DEFAULT_TARGET_LANG else language_name(lang, locale="zh")
    suffix = lang.lower().replace("-", "_")
    return f"{fmt}_zh", f"{label} {fmt.upper()}", f"{stem}.{suffix}.{fmt}", fmt, "translation"


def build_format_specs_for_source(
    source_format: str,
    stem: str,
    target_lang: str = DEFAULT_TARGET_LANG,
) -> list[tuple[str, str, str, str, str]]:
    """All downloadable formats ordered with the user's preferred bilingual primary format first."""
    if source_format == "txt":
        return [
            ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
            _translation_spec(stem, "txt", target_lang),
        ]
    return [
        ("srt_bilingual", "雙語 SRT", f"{stem}.bilingual.srt", "srt", "bilingual"),
        _translation_spec(stem, "srt", target_lang),
        ("txt_bilingual", "雙語 TXT", f"{stem}.bilingual.txt", "txt", "bilingual"),
        _translation_spec(stem, "txt", target_lang),
        ("lrc_bilingual", "雙語 LRC", f"{stem}.bilingual.lrc", "lrc", "bilingual"),
        _translation_spec(stem, "lrc", target_lang),
    ]


_FORMAT_ORDER = {
    "srt_bilingual": 0,
    "srt_zh": 1,
    "txt_bilingual": 2,
    "txt_zh": 3,
    "lrc_bilingual": 4,
    "lrc_zh": 5,
}


def sort_primary_first(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda item: (_FORMAT_ORDER.get(item.get("key", ""), 99), item.get("key", "")))


def write_bytes(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def commit_tmp_files(pairs: list[tuple[Path, Path]]) -> None:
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


async def export_document(job: JobRecord, doc: SubtitleDocument, cue_line_no: dict[int, int], store=None) -> None:
    job_dir = Path(job.output_dir)
    tmp_paths: list[Path] = []
    if store:
        version = (job.published_version or 0) + 1
        while store.output_path(job.id, version).exists():
            version += 1
        final_dir = store.output_path(job.id, version)
        job_dir = store.output_path(job.id, None, "exports", f".{uuid.uuid4().hex}.tmp")
        job_dir.mkdir(parents=True)

    try:
        job.stage = "export"
        specs = build_export_specs(doc, job.safe_stem, primary_only=bool(store),
                                   target_lang=job.policy.get("target_lang", DEFAULT_TARGET_LANG))
        commit_pairs: list[tuple[Path, Path]] = []
        outputs_meta: list[dict[str, Any]] = []
        file_map: dict[str, tuple[Path, str]] = {}

        for i, (key, label, dl_name, out_fmt, out_mode) in enumerate(specs, start=1):
            if job._cancel_event.is_set() or job._pause_event.is_set() or job._shutdown_event.is_set():
                raise MediaCancelledError("任務已取消")
            rendered = await asyncio.to_thread(render_document, doc, out_fmt, out_mode)
            tmp_path = safe_path(job_dir, dl_name if store else f".{key}.tmp")
            final_path = (final_dir if store else job_dir) / dl_name
            tmp_paths.append(tmp_path)
            await asyncio.to_thread(durable_write if store else write_bytes, tmp_path, rendered)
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
            if store:
                outputs_meta[-1].update(sha256=digest(rendered), version=version)
                outputs_meta[-1]["url"] += f"?version={version}"
            job.progress = i / max(1, len(specs))

        if job._cancel_event.is_set() or job._pause_event.is_set() or job._shutdown_event.is_set():
            raise MediaCancelledError("任務已取消")

        if store:
            job._publishing = True
            store.output_path(job.id, version)
            await asyncio.to_thread(os.rename, job_dir, final_dir)
        else:
            await asyncio.to_thread(commit_tmp_files, commit_pairs)
    except BaseException:
        for path in tmp_paths:
            safe_unlink(path)
        if store:
            safe_rmdir_if_empty(job_dir)
        raise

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
    # Publish the database pointer, items and terminal state together. While the
    # transaction is pending all downloads and API projections still use the old version.
    draft = copy.copy(job)
    draft._file_map = file_map
    draft.outputs = outputs_meta
    draft._items = all_items
    draft.preview = all_items[:PREVIEW_LIMIT]
    draft.progress = 1.0
    draft.finished_at = time.monotonic()
    draft.transition("completed_with_errors" if job.failed_cues or job.truncated_cues else "completed")
    if store:
        draft.published_version = version
        draft.recoverable = False
        draft.result_revision += 1
        await store.save(draft, publish=True)
        draft._items = []  # full results are paged from SQLite
    job.__dict__.update(vars(draft))
