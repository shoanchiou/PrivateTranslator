"""Execute one file translation using the manager's shared translation session."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core import load_glossary
from core.asr import ASREngine
from core.job_exports import export_document, safe_rmdir_if_empty, safe_unlink
from core.job_models import ERROR_LOG_LIMIT, JobError, JobRecord
from core.job_policy import check_policy, read_snapshot
from core.media import MediaCancelledError, extract_and_transcribe_media
from core.subtitles import SubtitleDocument, parse_document
from core.translator import EndpointMismatchError, ModelSwitchError, Translator, TranslatorFatalError

logger = logging.getLogger(__name__)


class JobExecutor:
    def __init__(self, cfg: dict, asr: ASREngine, translator: Translator, media_executor: ThreadPoolExecutor):
        self.cfg = cfg
        self.asr = asr
        self.translator = translator
        self._media_executor = media_executor
        self.store = None

    async def execute(self, job: JobRecord, input_path: Path) -> None:
        job_dir = Path(job.output_dir)
        committed = False
        loop = asyncio.get_running_loop()

        try:
            # --- Stage 1: Parse or Streaming Transcribe ---
            if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                raise MediaCancelledError("任務已取消")

            if self.store:
                check_policy(self.cfg, self.translator, job)
                await asyncio.to_thread(self.store.verify_input, job)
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

            if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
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

            if self.store:
                glossary_snapshot = await asyncio.to_thread(read_snapshot, self.store, job)
                check_policy(self.cfg, self.translator, job)
            else:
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
                if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                    raise MediaCancelledError("任務已取消")

                sub_lines = cue.text.split("\n")
                translated_parts: list[str] = []
                cue_errors: list[str] = []
                cue_truncated = False

                for sub in sub_lines:
                    if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                        raise MediaCancelledError("任務已取消")
                    stripped = sub.strip()
                    if not stripped:
                        translated_parts.append("")
                        continue
                    if self.store:
                        check_policy(self.cfg, self.translator, job)
                        job_source_lang = job.policy["source_lang"]
                    res = await self.translator.translate_line(
                        src=stripped,
                        mode=job.mode,
                        history=history,
                        glossary_snapshot=glossary_snapshot,
                        use_glossary=job.use_glossary,
                        source_lang=job_source_lang,
                        **({"execution_policy": job.policy} if self.store else {}),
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

            if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                raise MediaCancelledError("任務已取消")

            # --- Stage 3: Atomic Export ---
            if self.store:
                self.store.output_path(job.id).mkdir(exist_ok=True)
            await export_document(job, doc, cue_line_no)
            committed = True
            job.transition(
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
            if job._cancel_event.is_set():
                job.transition("cancelled")
            elif job._pause_event.is_set() and not job._shutdown_event.is_set():
                job.transition("paused")
            else:
                job.transition("interrupted")
                job.recoverable = True
            job.error = None
        except Exception as exc:
            job.transition("failed")
            job.error_code = exc.code if isinstance(exc, JobError) else "EXECUTION_FAILED"
            job.error = job.error_code if self.store else (str(exc) or repr(exc))
            job.recoverable = bool(self.store and job.input_sha256)
            logger.error("Job %s failed (%s)", job.id, type(exc).__name__)
        finally:
            if not self.store:
                safe_unlink(input_path)
                if not committed:
                    safe_rmdir_if_empty(job_dir)
            job.finished_at = time.monotonic()
