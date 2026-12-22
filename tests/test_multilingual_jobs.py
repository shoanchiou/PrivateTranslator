"""Exercise file routing and Ollama memory checks without loading a GPU model."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from core import make_default_config
from core.batch_exchange import export_bundle, snapshot_job, validate_bundle
from core.defaults import INDEX_PROFILE_ID, STREAMREVISE_PROFILE_ID
from core.jobs import JobManager
from core.translator import FILE_VRAM_LIMIT, FileModelBudgetError, ModelSwitchError, Translator


class MultilingualFileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tr = Translator(quality_profile=INDEX_PROFILE_ID, live_profile=STREAMREVISE_PROFILE_ID,
                             secrets_path=self.root / "keys.json", glossary_path=self.root / "terms.json")
        self.addAsyncCleanup(self.tr.close)
        self.profile = self.tr.get_profile(INDEX_PROFILE_ID)
        self.model = {"name": self.profile.model, "size": 3_900_000_000, "size_vram": 2_100_000_000}
        self.loaded = False
        self.requests = []
        self.tr._ollama._clients[self.profile.base_url] = httpx.AsyncClient(
            base_url=self.profile.base_url, transport=httpx.MockTransport(self.respond))
        self.tr._ollama.stream_chat = AsyncMock(return_value=("你好", "stop", 1.0))

    def respond(self, request):
        path = request.url.path
        self.requests.append(path)
        if path == "/api/ps":
            return httpx.Response(200, json={"models": [self.model] if self.loaded else []})
        if path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": self.profile.model, "size": 3_500_000_000}]})
        if path == "/api/generate":
            self.loaded = json.loads(request.content)["keep_alive"] != 0
            return httpx.Response(200, json={"done": True})
        self.fail(f"Unexpected request {path}")

    async def test_omitted_languages_use_file_profile_and_exportable_policy(self):
        manager = JobManager(make_default_config(), None, self.tr, self.root / "output")
        await manager.initialize()
        self.addAsyncCleanup(manager.shutdown)

        async def chunks():
            yield b"Hello"

        for mode in ("quality", "live"):
            with self.subTest(mode=mode):
                self.requests.clear()
                result = await manager.create_and_start_from_stream(
                    "test.txt", chunks(), 5, mode=mode, use_glossary=False)
                await manager._worker_task
                job = manager._jobs[result["id"]]
                self.assertEqual(job.policy["version"], 2)
                self.assertEqual(job.policy["profile"]["id"], INDEX_PROFILE_ID)
                self.assertEqual((job.policy["source_lang"], job.policy["target_lang"]), ("auto", "zh-TW"))
                self.assertEqual(job.status, "completed")
                self.assertIn("/api/generate", self.requests)
                snapshot = await snapshot_job(manager.store, job.id)
                export_bundle(snapshot, self.root / mode)
                self.assertEqual(validate_bundle(self.root / mode).snapshot, snapshot)

    async def test_vram_allows_partial_offload_cpu_and_exact_limit(self):
        for used in (2_100_000_000, 0, FILE_VRAM_LIMIT):
            with self.subTest(used=used):
                self.model["size_vram"] = used
                await self.tr.prepare_mode("quality", for_file=True)
                self.assertTrue(self.loaded)

    async def test_vram_excess_unloads_before_translation(self):
        self.model["size_vram"] = FILE_VRAM_LIMIT + 1
        with self.assertRaises(FileModelBudgetError):
            await self.tr.prepare_mode("quality", for_file=True)
        self.assertEqual(self.requests.count("/api/generate"), 2)
        self.assertFalse(self.loaded)
        self.tr._ollama.stream_chat.assert_not_awaited()

    async def test_already_loaded_over_budget_is_not_preloaded_again(self):
        self.loaded = True
        self.model.update(context_length=self.profile.num_ctx, size_vram=FILE_VRAM_LIMIT + 1)
        async with self.tr.session("job"):
            with self.assertRaises(FileModelBudgetError):
                await self.tr.prepare_mode("quality")
        self.assertEqual(self.requests, ["/api/ps", "/api/generate", "/api/ps"])
        self.assertFalse(self.loaded)

    async def test_missing_vram_is_not_cpu_only(self):
        del self.model["size_vram"]
        with self.assertRaises(ModelSwitchError):
            await self.tr.prepare_mode("quality", for_file=True)
        self.assertFalse(self.loaded)
        self.assertIn("/api/generate", self.requests)
