"""Exercise real durable admission with an in-process translator and temporary files."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

import api
from core import DEFAULT_CONFIG, config
from core.job_models import JobError
from core.jobs import JobManager
from core.providers import default_profiles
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
