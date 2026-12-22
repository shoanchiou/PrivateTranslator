"""Execute one file translation using the manager's shared translation session."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

from core import job_checkpoints, load_glossary
from core.job_contract import load_document, make_event, seal_document
from core.job_files import digest
from core.job_media import SegmentReplay
from core.asr import ASREngine
from core.job_exports import export_document, safe_rmdir_if_empty, safe_unlink
from core.job_models import ERROR_LOG_LIMIT, JobError, JobRecord
from core.job_policy import check_policy, read_snapshot
from core.languages import DEFAULT_TARGET_LANG, detect_text_language
from core.media import MediaCancelledError, extract_and_transcribe_media
from core.subtitles import SubtitleDocument, parse_document
from core.translator import EndpointMismatchError, FileModelBudgetError, Translator

logger = logging.getLogger(__name__)


class JobExecutor:
    def __init__(self, cfg: dict, asr: ASREngine, translator: Translator, media_executor: ThreadPoolExecutor):
        self.cfg = cfg
        self.asr = asr
        self.translator = translator
        self._media_executor = media_executor
        self.store = None
        self.lock = asyncio.Lock()

    @staticmethod
    def _stop(job):
        if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
            raise MediaCancelledError("Job stopped")


    async def execute(self, job: JobRecord, input_path: Path) -> None:
        job_dir = Path(job.output_dir)
        committed = False
        loop = asyncio.get_running_loop()
        multilingual = job.policy.get("version") == 2

        try:
            # --- Stage 1: Parse or Streaming Transcribe ---
            if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                raise MediaCancelledError("任務已取消")

            if self.store:
                check_policy(self.cfg, self.translator, job)
                await asyncio.to_thread(self.store.verify_input, job)
            if self.store and job.document_sha256:
                doc = await asyncio.to_thread(load_document, self.store, job)
            elif job.kind == "media":
                job.stage = "transcribe"
                job.progress = 0.0
                language = (job.policy["source_lang"] if multilingual else
                            str(self.cfg.get("asr", {}).get("language", "ja")))

                replay = SegmentReplay(self.store, job) if self.store else None

                async def _save_asr_selection(detected: str, engine: str) -> None:
                    async with self.lock:
                        self._stop(job)
                        job.detected_source_lang = detected
                        job.asr_engine = engine
                        if self.store:
                            await self.store.save(job)

                def _on_asr_selection(detected: str, engine: str) -> None:
                    asyncio.run_coroutine_threadsafe(_save_asr_selection(detected, engine), loop).result()

                def _apply_progress(proc_ms: int, dur_ms: int | None, cue_count: int) -> None:
                    job.processed_ms = proc_ms
                    job.duration_ms = dur_ms
                    job.current_item = cue_count
                    job.progress = min(0.99, proc_ms / dur_ms) if (dur_ms and dur_ms > 0) else None

                audio_task = partial(
                    extract_and_transcribe_media,
                    input_path,
                    self.cfg,
                    self.asr,
                    job.asr_mode,
                    language,
                    replay or job._cancel_event,
                    lambda *args: loop.call_soon_threadsafe(_apply_progress, *args),
                    replay,
                )
                if multilingual:
                    frozen = (job.detected_source_lang or "auto", job.asr_engine) if job.asr_engine else None
                    audio_task = partial(audio_task, multilingual=True, asr_selection=frozen,
                                         on_asr_selection=_on_asr_selection)
                cues, dur_ms = await loop.run_in_executor(self._media_executor, audio_task)
                if replay:
                    await self.store.call(replay.finish)
                    await asyncio.to_thread(self.store.verify_input, job)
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
                if self.store and digest(raw_bytes) != job.input_sha256:
                    raise JobError("INPUT_DAMAGED")
                doc = await asyncio.to_thread(parse_document, raw_bytes, job.source_format, job.encoding)
                job.detected_encoding = doc.detected_encoding
                if multilingual and not job.detected_source_lang:
                    lang = job.policy["source_lang"]
                    sample = "\n".join(cue.text[:512] for cue in doc.cues[:16])
                    job.detected_source_lang = await asyncio.to_thread(detect_text_language, sample) if lang == "auto" else lang

            if job._cancel_event.is_set() or job._shutdown_event.is_set() or job._pause_event.is_set():
                raise MediaCancelledError("任務已取消")

            if self.store and not job.document_sha256:
                job.document_sha256 = await asyncio.to_thread(seal_document, self.store, job, doc)
                async with self.lock:
                    await self.store.save(job)
            cue_line_no = await self._translate(job, doc)
            self._stop(job)

            # --- Stage 3: Atomic Export ---
            if self.store:
                self.store.output_path(job.id).mkdir(exist_ok=True)
            await export_document(job, doc, cue_line_no, self.store)
            committed = True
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
            if isinstance(exc, JobError):
                job.error_code = exc.code
            elif isinstance(exc, FileModelBudgetError):
                job.error_code = "LOCAL_VRAM_LIMIT"
            else:
                job.error_code = "EXECUTION_FAILED"
            job.error = job.error_code if self.store else (str(exc) or repr(exc))
            job.recoverable = bool(self.store and job.input_sha256)
            logger.error("Job %s failed (%s)", job.id, type(exc).__name__)
        finally:
            if not self.store:
                safe_unlink(input_path)
                if not committed:
                    safe_rmdir_if_empty(job_dir)
            job._publishing = False
            if not committed:
                job.finished_at = time.monotonic()

    async def _translate(self, job, doc):
        cue_line_no = {cid: i for i, (_, cid) in enumerate(doc.txt_lines or [], 1) if cid is not None}
        job.stage = "retry" if job.run_kind == "retry_failed" else "translate"
        job.total_items = len(doc.cues)
        job.total_chars = sum(len(c.text.replace("\r", "").replace("\n", "")) for c in doc.cues)
        job.failed_cues = job.truncated_cues = 0
        job.failed_line_numbers = []
        job.errors = []
        multilingual = job.policy.get("version") == 2
        profile = None
        target_lang = DEFAULT_TARGET_LANG
        if self.store:
            terms = await asyncio.to_thread(read_snapshot, self.store, job)
            results, targets = await self.store.call(job_checkpoints.restore, self.store, job, doc)
            turns = job.policy["history_turns"]
            language = job.policy["source_lang"]
            check_policy(self.cfg, self.translator, job)
        else:
            terms = load_glossary() if job.use_glossary else {}
            results, targets = {}, set()
            turns = int(self.cfg.get("translator", {}).get(job.mode + "_history_turns", 6 if job.mode == "quality" else 2))
            profile = self.translator.get_profile_for_mode(job.mode)
            if job.expected_endpoint_sig and profile.endpoint_signature() != job.expected_endpoint_sig:
                raise EndpointMismatchError("Provider changed")
            language = (str(self.cfg.get("asr", {}).get("language", "ja")).strip().lower() or "ja"
                        if job.kind == "media" else "auto" if profile.prompt_style == "general" else "ja")
        if multilingual:
            profile = self.translator.get_profile(job.policy["profile"]["id"])
            if profile is None:
                raise JobError("CONFIG_MISMATCH")
            language = job.detected_source_lang or job.policy["source_lang"]
            target_lang = job.policy["target_lang"]
        history = deque(maxlen=max(0, turns))
        prepared = False
        for position, cue in enumerate(doc.cues, 1):
            parts, errors = [], []
            lines = cue.text.split("\n")
            for i, sub in enumerate(lines):
                self._stop(job)
                key = (cue.id, i)
                event = results.get(key)
                if event is None or key in targets:
                    if job.run_kind == "retry_failed" and (not event or event["outcome"] not in {"failed", "truncated"}):
                        raise JobError("CHECKPOINT_INVALID")
                    result = None
                    if sub.strip():
                        if not prepared:
                            if self.store:
                                check_policy(self.cfg, self.translator, job)
                            if multilingual:
                                await self.translator.prepare_mode(job.mode, profile=profile, for_file=True)
                            else:
                                await self.translator.prepare_mode(job.mode)
                            prepared = True
                        self._stop(job)
                        if self.store:
                            check_policy(self.cfg, self.translator, job)
                        result = await self.translator.translate_line(
                            src=sub.strip(), mode=job.mode, history=history.copy(), glossary_snapshot=terms,
                            use_glossary=job.use_glossary, source_lang=language,
                            **({"execution_policy": job.policy} if self.store or multilingual else {}),
                            **({"profile": profile, "target_lang": target_lang} if multilingual else {}),
                        )
                    event = make_event(job, cue.id, i, sub, result, event["attempt"] + 1 if event else 1,
                                       i == len(lines) - 1)
                    if self.store:
                        async with self.lock:
                            await job_checkpoints.checkpoint(self.store, job, event, position - int(not event["cue_end"]))
                if event["outcome"] == "ok" and event["zh_raw"]:
                    history.append((sub.strip(), event["zh_raw"]))
                parts.append(event["zh_tw"])
                if event["truncated"]:
                    cue.truncated = True
                if event["error_code"]:
                    errors.append(event["error_code"])
            cue.translation = "\n".join(parts)
            job.truncated_cues += int(cue.truncated)
            if errors:
                cue.error = "; ".join(errors)[:200]
                job.failed_cues += 1
                line_no = cue_line_no.get(cue.id, cue.id)
                if len(job.failed_line_numbers) < 100:
                    job.failed_line_numbers.append(line_no)
                if len(job.errors) < ERROR_LOG_LIMIT:
                    job.errors.append({"cue_id": cue.id, "line_number": line_no, "error": cue.error})
            job.current_item = position
            job.progress = position / max(1, job.total_items)
        return cue_line_no
