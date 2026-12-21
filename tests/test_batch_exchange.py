"""Round trips through a real temporary store with no media engine, network or credentials."""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from core import make_default_config
from core.batch_exchange import export_bundle, merge_bundle_results, snapshot_job, validate_bundle
from core.job_exports import build_export_specs
from core.job_files import canonical, digest
from core.job_models import JobError
from core.jobs import JobManager
from core.providers import default_profiles
from core.subtitles import render_document
from core.translator import LineTranslation


class BundleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bundle = self.root / "bundle"
        self.tr = Mock()
        self.tr.get_profile_for_mode.return_value = default_profiles()[1]
        self.tr.prepare_mode = AsyncMock()
        self.tr.translate_line = AsyncMock(side_effect=[
            LineTranslation("a", "A", "A", True, False),
            LineTranslation("b", "", "", False, False, "Bearer EXAMPLE-NEVER-EXPORT"),
            LineTranslation("c", "C", "C", True, False),
            LineTranslation("b", "B", "B", True, False),
        ])
        cfg = make_default_config()
        cfg["private"] = {"api_key": "EXAMPLE-NEVER-EXPORT", "path": str(self.root)}
        self.manager = JobManager(cfg, None, self.tr, self.root / "output")
        await self.manager.initialize()
        self.addAsyncCleanup(self.manager.shutdown)
        raw = b"1\n00:00:01,000 --> 00:00:02,000\na\nb\n\n2\n00:00:02,000 --> 00:00:03,000\nc\n"

        async def chunks():
            yield raw

        job = await self.manager.create_and_start_from_stream("sample.srt", chunks(), len(raw), use_glossary=False)
        self.jid = job["id"]
        await self.manager._worker_task
        self.initial = await snapshot_job(self.manager.store, self.jid)

    async def test_tail_retry_merge_and_same_rendered_bytes(self):
        await self.manager.change(self.jid, "retry-failed")
        await self.manager._worker_task
        latest = await snapshot_job(self.manager.store, self.jid)
        manifest = export_bundle(latest, self.bundle)
        self.assertEqual(manifest["checkpoints"][0]["record_count"], 4)
        self.assertEqual(manifest["result"]["record_count"], 3)
        for file in self.bundle.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"EXAMPLE-NEVER-EXPORT", file.read_bytes())
                self.assertNotIn(str(self.root).encode(), file.read_bytes())
        validated = validate_bundle(self.bundle)
        plan = merge_bundle_results(self.initial, validated)
        self.assertEqual(plan.missing, ())
        self.assertEqual(len(plan.new_events), 1)
        self.assertEqual(plan.document.cues[0].translation, "A\nB")
        self.assertEqual(merge_bundle_results(latest, validated).new_events, ())
        for key, _, _, fmt, mode in build_export_specs(plan.document, "sample"):
            expected = render_document(plan.document, fmt, mode)
            if key == "srt_bilingual":
                path, _ = await self.manager.download(self.jid, key)
                self.assertEqual(expected, path.read_bytes())
            else:
                self.assertIsNone(await self.manager.download(self.jid, key))
                rendered, _ = await self.manager.render_output(self.jid, key)
                self.assertEqual(expected, rendered)
        self.assertEqual(self.tr.translate_line.await_count, 4)

    async def test_partial_and_non_overwrite(self):
        prefix = replace(self.initial, events=self.initial.events[:1])
        export_bundle(prefix, self.bundle)
        with self.assertRaises(FileExistsError):
            export_bundle(self.initial, self.bundle)
        plan = merge_bundle_results(prefix, validate_bundle(self.bundle))
        self.assertEqual(plan.missing, ((1, 1), (2, 0)))
        self.assertEqual(plan.document.cues[0].translation, "")

    async def test_untrusted_path_and_link_rejected(self):
        export_bundle(self.initial, self.bundle)
        manifest = self.bundle / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["checkpoints"][0]["path"] = "../other"
        manifest.write_bytes(canonical(data))
        with self.assertRaises(JobError):
            validate_bundle(self.bundle)
        data["checkpoints"][0]["path"] = "checkpoints/part-000001.jsonl"
        manifest.write_bytes(canonical(data))
        os.link(self.bundle / "cues.jsonl", self.root / "elsewhere")
        with self.assertRaises(JobError):
            validate_bundle(self.bundle)

    async def test_reject_mismatched_input_policy_events_and_conflicts(self):
        export_bundle(self.initial, self.bundle)
        valid = validate_bundle(self.bundle)
        for key in ("input", "config"):
            other = json.loads(self.initial.metadata)
            other[key]["modified"] = True
            with self.assertRaises(JobError):
                merge_bundle_results(replace(self.initial, metadata=canonical(other)), valid)
        first, *tail = self.initial.events
        changed = dict(json.loads(first), zh_tw="conflict")
        with self.assertRaises(JobError):
            merge_bundle_results(replace(self.initial, events=(canonical(changed), *tail)), valid)
        changed = dict(json.loads(first), source_text="forged", source_sha256=digest(b"forged"))
        with self.assertRaises(JobError):
            export_bundle(replace(self.initial, events=(canonical(changed), *tail)), self.root / "forged")
        with self.assertRaises(JobError):
            export_bundle(replace(self.initial, events=(first, first, *tail)), self.root / "duplicate")
        results = self.bundle / "results" / "result.jsonl"
        results.write_bytes(results.read_bytes().replace(b'"zh_tw":"A"', b'"zh_tw":"X"'))
        with self.assertRaises(JobError):
            validate_bundle(self.bundle)
