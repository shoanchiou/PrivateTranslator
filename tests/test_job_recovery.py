"""Exercise real durable admission with an in-process translator and temporary files."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

import api
from core import DEFAULT_CONFIG, config
from core.job_models import JobError
from core.jobs import JobManager
from core.providers import default_profiles
from core.subtitles import Cue
from core.translator import LineTranslation


def translated(src, **kwargs):
    return LineTranslation(src, "TW-" + src, "raw-" + src, True, False)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.glossary = self.root / "glossary.json"
        self.glossary.write_bytes(b"{}")
        self.enterContext(patch.object(config, "GLOSSARY_PATH", self.glossary))
        self.tr = Mock()
        self.profile = default_profiles()[1]
        self.tr.get_profile_for_mode.return_value = self.profile
        self.tr.prepare_mode = AsyncMock()
        self.tr.translate_line = AsyncMock(side_effect=translated)
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.app = api.create_app()
        self.app.state.instance_id = "instance"
        self.app.state.admin_token = "local"
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url="http://127.0.0.1:18765")
        self.addAsyncCleanup(self.client.aclose)
        await self.start()

    async def start(self):
        self.manager = JobManager(self.cfg, None, self.tr, self.root / "outputs")
        self.app.state.jobs = self.manager
        await self.manager.initialize()
        self.addAsyncCleanup(self.close_manager, self.manager)

    async def close_manager(self, manager):
        if manager.store.ready:
            await manager.shutdown()

    async def wait(self):
        if self.manager._worker_task:
            await asyncio.wait_for(self.manager._worker_task, 10)

    async def upload(self, data=b"a\nb", filename="a.txt", **opts):
        async def chunks():
            yield data

        created = await self.manager.create_and_start_from_stream(
            filename, chunks(), len(data), encoding="utf-8", **opts)
        return self.manager._jobs[created["id"]]

    async def test_persistent_api_reconcile_and_restart(self):
        path = "/v1/jobs?filename=a.txt&encoding=utf-8&client_request_id=once"
        first = await self.client.post(path, content=b"a")
        self.assertEqual(first.status_code, 202, first.text)
        await self.wait()
        jid = first.json()["id"]
        self.assertEqual(self.manager.get_job(jid)["status"], "completed")
        await self.manager.shutdown()
        await self.start()
        self.assertIsNone(self.manager._worker_task)
        self.assertEqual(self.manager.store.input_path(self.manager.by_request("once")).read_bytes(), b"a")
        self.assertEqual((await self.client.post(path, content=b"a")).json()["id"], jid)
        self.tr.translate_line.assert_awaited_once()
        self.assertEqual((await self.client.get(f"/v1/jobs/{jid}/download/txt_zh")).status_code, 200)
        exact = (await self.client.get("/v1/jobs/by-request/once")).json()
        self.assertEqual((exact["id"], exact["published_version"], exact["instance_id"]), (jid, 1, "instance"))
        page = (await self.client.get(f"/v1/jobs/{jid}/items")).json()
        self.assertEqual(page["items"][0]["zh_tw"], "TW-a")
        self.assertEqual(page["result_revision"], exact["result_revision"])

    async def test_exact_lookup_and_pagination_beyond_recent_fifty(self):
        job = await self.upload(b"a\nb", client_request_id="first")
        await self.wait()
        self.assertFalse(job._items)
        page = (await self.client.get(f"/v1/jobs/{job.id}/items?offset=1&limit=1")).json()
        self.assertEqual(page["items"][0]["zh_tw"], "TW-b")
        self.assertEqual(page["result_revision"], job.result_revision)
        for n in range(51):
            other = copy.copy(job)
            other.id = f"{n:012x}"
            other.client_request_id = f"new-{n}"
            other.created_at_ms += n + 1
            other.outputs, other.published_version = [], None
            other.status = "cancelled"
            await self.manager.store.save(other)
        await self.manager.shutdown()
        await self.start()
        first = (await self.client.get("/v1/jobs")).json()
        self.assertEqual(len(first["jobs"]), 50)
        self.assertNotIn(job.id, {j["id"] for j in first["jobs"]})
        second = (await self.client.get("/v1/jobs?cursor=" + first["next_cursor"])).json()
        self.assertEqual(len(second["jobs"]), 2)
        self.assertEqual((await self.client.get("/v1/jobs/by-request/first")).json()["id"], job.id)

    async def test_revision_archive_and_explicit_delete_preserves_unregistered_files(self):
        job = await self.upload(b"x", client_request_id="control-id")
        await self.wait()
        path = "/v1/jobs/" + job.id
        local = self.manager.store.output_path(job.id, 1, "user_notes.txt")
        local.write_bytes(b"notes")
        body = {"expected_instance_id": "previous", "expected_revision": job.revision}
        self.assertEqual((await self.client.post(path + "/archive", json=body)).json()["code"], "STALE_INSTANCE")
        body["expected_instance_id"] = "instance"
        self.assertTrue((await self.client.post(path + "/archive", json=body)).json()["archived"])
        self.assertEqual((await self.client.get("/v1/jobs")).json()["jobs"], [])
        self.assertEqual((await self.client.get("/v1/jobs?archived=true")).json()["jobs"][0]["id"], job.id)
        self.assertEqual((await self.client.post(path + "/restore", json=body)).json()["code"], "REVISION_CONFLICT")
        body["expected_revision"] = job.revision
        self.assertFalse((await self.client.post(path + "/restore", json=body)).json()["archived"])
        body.update(expected_revision=job.revision, confirm_delete=True)
        self.assertEqual((await self.client.request("DELETE", path, json=body)).status_code, 403)
        headers = {"X-PT-Admin-Token": "local"}
        self.manager.leases[job.id] = 1
        denied = await self.client.request("DELETE", path, headers=headers, json=body)
        self.assertEqual(denied.json()["code"], "OUTPUT_IN_USE")
        self.manager.leases.clear()
        done = await self.client.request("DELETE", path, headers=headers, json=body)
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(local.read_bytes(), b"notes")
        self.assertFalse(self.manager.store.input_path(job).exists())
        self.assertEqual((await self.client.get("/v1/jobs/by-request/control-id")).status_code, 410)

    async def test_legacy_outputs_are_read_only(self):
        await self.manager.shutdown()
        folder = self.manager.output_root / "aabbccddeeff"
        folder.mkdir()
        old = folder / "old.zh_tw.txt"
        old.write_bytes(b"legacy")
        await self.start()
        path = "/v1/jobs/" + folder.name
        detail = (await self.client.get(path)).json()
        self.assertTrue(detail["legacy"])
        self.assertFalse(detail["can_resume"])
        self.assertEqual((await self.client.get(path + "/download/txt_zh")).content, b"legacy")
        with self.assertRaises(JobError):
            await self.manager.change(folder.name, "delete")
        self.assertEqual(old.read_bytes(), b"legacy")

    async def test_api_pause_and_resume_with_revision(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def block(_):
            entered.set()
            await release.wait()
        self.tr.prepare_mode.side_effect = block
        job = await self.upload()
        await asyncio.wait_for(entered.wait(), 4)
        path = "/v1/jobs/" + job.id
        body = {"expected_instance_id": "instance", "expected_revision": job.revision}
        try:
            paused = await self.client.post(path + "/pause", json=body)
            self.assertEqual(paused.status_code, 202, paused.text)
            self.assertEqual(paused.json()["status"], "pausing")
        finally:
            release.set()
        await self.wait()
        detail = (await self.client.get(path)).json()
        self.assertTrue(detail["can_resume"])
        self.assertEqual(detail["checkpoint"]["event_seq"], 0)
        body["expected_revision"] = detail["revision"]
        self.assertTrue((await self.client.get(path + "/compatibility")).json()["compatible"])
        resumed = await self.client.post(path + "/resume", json=body)
        self.assertEqual(resumed.status_code, 202)
        await self.wait()
        self.assertEqual(self.tr.translate_line.await_count, 2)

    async def test_shutdown_preserves_queue_and_requires_manual_resume(self):
        entered, resume = asyncio.Event(), asyncio.Event()

        async def hold(_):
            entered.set()
            await resume.wait()

        self.tr.prepare_mode.side_effect = hold
        a = await self.upload()
        await asyncio.wait_for(entered.wait(), 3)
        b = await self.upload()
        self.assertEqual(b.status, "queued")
        shutdown = asyncio.create_task(self.manager.shutdown())
        await asyncio.wait_for(asyncio.to_thread(a._shutdown_event.wait, 3), 4)
        resume.set()
        await shutdown
        await self.start()
        self.tr.translate_line.assert_not_awaited()
        self.assertEqual([self.manager.get_job(j.id)["status"] for j in (a, b)], ["interrupted"] * 2)
        self.assertEqual(sum(self.manager.get_queue_stats().values()), 0)
        await self.manager.change(b.id, "resume")
        await self.wait()
        self.assertEqual(self.manager.get_job(b.id)["status"], "completed")
        self.assertEqual(self.manager.get_job(a.id)["status"], "interrupted")

    async def test_pause_blocks_settings_changes_and_altered_inputs(self):
        job = await self.upload()
        await self.manager.change(job.id, "pause")
        await self.wait()
        self.assertEqual(job.status, "paused")
        self.profile.model = "different"
        with self.assertRaisesRegex(JobError, "CONFIG_MISMATCH"):
            await self.manager.change(job.id, "resume")
        self.profile.model = default_profiles()[1].model
        self.glossary.write_bytes(b'{"new":"term"}')
        with self.assertRaisesRegex(JobError, "GLOSSARY_CONFIRM_REQUIRED"):
            await self.manager.change(job.id, "resume")
        self.manager.store.input_path(job).write_bytes(b"x\nb")
        with self.assertRaisesRegex(JobError, "INPUT_DAMAGED"):
            await self.manager.change(job.id, "resume", use_original_glossary=True)
        self.tr.translate_line.assert_not_awaited()

    async def test_remote_requires_signature_and_reconfirmation(self):
        self.profile.kind = "openai_compat"
        self.profile.base_url = "https://example.invalid/v1"
        with self.assertRaisesRegex(JobError, "REMOTE_CONFIRM_REQUIRED"):
            await self.upload()
        job = await self.upload(expected_endpoint_sig=self.profile.endpoint_signature())
        await self.manager.change(job.id, "pause")
        await self.wait()
        with self.assertRaisesRegex(JobError, "REMOTE_CONFIRM_REQUIRED"):
            await self.manager.change(job.id, "resume")
        self.tr.translate_line.assert_not_awaited()

    async def test_midcue_restart_restores_only_committed_raw_history(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(src, **kwargs):
            if src == "b":
                entered.set()
                await release.wait()
            return translated(src)

        self.tr.translate_line.side_effect = hold
        job = await self.upload(b"1\n00:00:01,000 --> 00:00:02,000\na\nb\nc\n", filename="a.srt")
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await self.manager.change(job.id, "pause")
        finally:
            release.set()
        await self.wait()
        self.assertEqual((job.status, job.checkpoint_seq), ("paused", 2))
        await self.manager.shutdown()
        await self.start()
        await self.manager.change(job.id, "resume")
        await self.wait()
        self.assertEqual([c.kwargs["src"] for c in self.tr.translate_line.await_args_list], ["a", "b", "c"])
        self.assertEqual(list(self.tr.translate_line.await_args.kwargs["history"]), [("a", "raw-a"), ("b", "raw-b")])
        self.assertEqual(self.manager.get_job(job.id)["preview"][0]["zh_tw"], "TW-a\nTW-b\nTW-c")

    async def test_65_cues_repair_corrupt_jsonl_from_sqlite(self):
        job = await self.upload(b"\n".join(str(i).encode() for i in range(65)))
        await self.wait()
        self.assertEqual(job.checkpoint_seq, 65)
        path = self.manager.store.job_path(job.id, "checkpoints", "part-000001.jsonl")
        expected = path.read_bytes()
        self.assertEqual(len(expected.splitlines()), 64)
        await self.manager.shutdown()
        path.write_bytes(expected[:-10])
        await self.start()
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(self.tr.translate_line.await_count, 65)

    async def test_failed_checkpoint_cannot_advance_history(self):
        with patch("core.job_checkpoints.commit", side_effect=OSError("disk full")):
            job = await self.upload()
            await self.wait()
        self.assertEqual((job.status, job.checkpoint_seq, job.current_item), ("failed", 0, 0))
        await self.manager.change(job.id, "resume")
        await self.wait()
        self.assertEqual([c.kwargs["src"] for c in self.tr.translate_line.await_args_list], ["a", "a", "b"])
        self.assertEqual(list(self.tr.translate_line.await_args_list[1].kwargs["history"]), [])

    async def test_retry_only_failed_subline_keeps_old_download(self):
        def fail(src, **kwargs):
            if src == "b":
                return LineTranslation(src, "", "", False, False, error="Bearer private")
            return translated(src)
        self.tr.translate_line.side_effect = fail
        job = await self.upload(b"1\n00:00:01,000 --> 00:00:02,000\na\nb\nc\n", filename="a.srt")
        await self.wait()
        self.assertEqual((job.status, job.published_version), ("completed_with_errors", 1))
        old_url = job.outputs[0]["url"]
        old = (await self.client.get(old_url)).content
        self.assertIn(b"\nb", old)
        self.assertNotIn("private", str(job.to_store_dict()))
        self.tr.translate_line.side_effect = translated
        self.tr.translate_line.reset_mock()
        await self.manager.change(job.id, "retry-failed")
        await self.wait()
        self.tr.translate_line.assert_awaited_once()
        self.assertEqual(self.tr.translate_line.await_args.kwargs["src"], "b")
        self.assertEqual((job.status, job.published_version, job.failed_cues), ("completed", 2, 0))
        self.assertEqual((await self.client.get(old_url)).content, old)
        self.assertIn(b"TW-b", (await self.client.get(job.outputs[0]["url"])).content)
        self.assertEqual([o["key"] for o in job.outputs], ["srt_bilingual"])
        detail = (await self.client.get(f"/v1/jobs/{job.id}")).json()
        self.assertEqual(detail["available_formats"][0]["key"], "srt_bilingual")
        self.assertFalse(detail["available_formats"][0]["on_demand"])
        self.assertTrue(all(f["on_demand"] for f in detail["available_formats"][1:]))
        on_demand = await self.client.get(f"/v1/jobs/{job.id}/download/srt_zh?version=2")
        self.assertEqual(on_demand.status_code, 200)
        self.assertIn(b"TW-b", on_demand.content)
        self.assertNotIn(b"\nb", on_demand.content)
        # Non-primary format is not fabricated for stale historical versions.
        self.assertEqual((await self.client.get(f"/v1/jobs/{job.id}/download/srt_zh?version=1")).status_code, 404)
        # Tampering the primary on-disk file must fail cleanly without regenerating it.
        path, _ = await self.manager.download(job.id, "srt_bilingual")
        path.write_bytes(b"x" * path.stat().st_size)
        self.assertIsNone(await self.manager.download(job.id, "srt_bilingual"))
        self.assertIsNone(await self.manager.render_output(job.id, "srt_bilingual"))

    async def test_failed_republish_keeps_prior_version_and_resume_only_exports(self):
        self.tr.translate_line.side_effect = [LineTranslation("a", "", "", False, False, "fail")]
        job = await self.upload(b"a")
        await self.wait()
        self.tr.translate_line.side_effect = translated
        with patch("core.job_exports.durable_write", side_effect=PermissionError):
            await self.manager.change(job.id, "retry-failed")
            await self.wait()
        self.assertEqual((job.status, job.published_version), ("failed", 1))
        self.assertIsNotNone(await self.manager.download(job.id, "txt_bilingual"))
        await self.manager.shutdown()
        await self.start()
        await self.manager.change(job.id, "resume")
        await self.wait()
        self.assertEqual(self.tr.translate_line.await_count, 2)
        self.assertEqual(self.manager._jobs[job.id].published_version, 2)

    async def test_history_search_filters_by_filename(self):
        await self.upload(b"a", filename="Episode_Alpha.srt")
        await self.wait()
        await self.upload(b"b", filename="Movie_Beta.txt")
        await self.wait()
        res = (await self.client.get("/v1/jobs?q=alpha")).json()
        self.assertEqual([j["filename"] for j in res["jobs"]], ["Episode_Alpha.srt"])

    async def test_shutdown_waits_for_upload_failure_cleanup(self):
        entered, release = asyncio.Event(), asyncio.Event()
        save = self.manager._save

        async def blocked(job, *args):
            if job.status == "failed":
                entered.set()
                await release.wait()
            await save(job, *args)

        with patch.object(self.manager, "_save", side_effect=blocked):
            task = asyncio.create_task(self.upload(b""))
            await asyncio.wait_for(entered.wait(), 5)
            shutdown = asyncio.create_task(self.manager.shutdown())
            await asyncio.sleep(0)
            self.assertFalse(shutdown.done())
            release.set()
            with self.assertRaises(ValueError):
                await task
            await asyncio.wait_for(shutdown, timeout=5)
        await self.start()
        self.assertEqual(self.manager.list_jobs()[0]["status"], "failed")

    async def test_media_replay_checks_pcm_including_empty_results_then_reuses_document(self):
        calls = []
        pcm = [b"one", b"two", b"three"]

        def decode(*args):
            replay = args[-1]
            cues = []
            for i, samples in enumerate(pcm):
                seg = SimpleNamespace(start_ms=i * 100, end_ms=i * 100 + 100,
                                      pcm_16k=memoryview(samples))

                def recognize():
                    calls.append(i)
                    if len(calls) == 2:
                        replay.job._pause_event.set()
                    return str(i) if i else ""

                text = replay(seg, recognize)
                if text:
                    cues.append(Cue(len(cues) + 1, seg.start_ms, seg.end_ms, text))
            return cues, 300

        with patch("core.job_executor.extract_and_transcribe_media", side_effect=decode) as decoder:
            job = await self.upload(b"fake", "sample.mp3")
            await self.wait()
            self.assertEqual((job.status, calls), ("paused", [0, 1]))
            pcm[0] = b"altered"
            await self.manager.change(job.id, "resume")
            await self.wait()
            self.assertEqual(job.error_code, "ASR_SEGMENT_MISMATCH")
            self.assertEqual(calls, [0, 1])
            pcm[0] = b"one"
            self.tr.prepare_mode.side_effect = RuntimeError("stopped after ASR")
            await self.manager.change(job.id, "resume")
            await self.wait()
            self.assertIsNotNone(job.document_sha256)
            self.assertEqual(calls, [0, 1, 2])
            await self.manager.shutdown()
            await self.start()
            self.cfg["vad"]["threshold"] = 0.8
            self.tr.prepare_mode.side_effect = None
            await self.manager.change(job.id, "resume")
            await self.wait()
            self.assertEqual(decoder.call_count, 3)
            self.assertEqual([c.kwargs["src"] for c in self.tr.translate_line.await_args_list], ["1", "2"])
