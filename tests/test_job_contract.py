"""Real ASGI routes and tiny TXT jobs with no sockets, model, audio or desktop."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

import api
from core import DEFAULT_CONFIG
from core.jobs import JobManager
from core.translator import LineTranslation


SUMMARY_FIELDS = set("""
    id filename source_format kind mode asr_mode use_glossary status stage progress
    bytes_received bytes_total processed_ms duration_ms current_item total_items
    total_chars preview_limit unit_label failed_cues failed_line_numbers truncated_cues
    client_request_id elapsed_ms error output_dir outputs
""".split())
DETAIL_FIELDS = SUMMARY_FIELDS | {"encoding", "detected_encoding", "preview", "errors"}


class JobsContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tr = Mock()
        tr.get_profile_for_mode.return_value.prompt_style = "general"
        tr.prepare_mode = AsyncMock()
        tr.translate_line = AsyncMock(side_effect=[
            LineTranslation("a", "甲", "甲", True, False),
            LineTranslation("b", "乙", "乙", True, False),
        ])
        with patch.object(api, "load_config", return_value=DEFAULT_CONFIG):
            app = api.create_app()
        self.jobs = app.state.jobs = JobManager(DEFAULT_CONFIG, None, tr, output_root=Path(tmp.name))
        self.addAsyncCleanup(self.jobs.shutdown)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                        base_url="http://127.0.0.1:18765")
        self.addAsyncCleanup(self.client.aclose)

    async def test_txt_job_lifecycle_and_pagination(self):
        response = await self.client.post(
            "/v1/jobs?filename=case.txt&encoding=utf-8&use_glossary=false&client_request_id=client1",
            content=b"a\n\nb",
        )
        self.assertEqual(response.status_code, 202, response.text)
        job = response.json()
        self.assertEqual(set(job), DETAIL_FIELDS)
        self.assertEqual((job["status"], job["stage"], job["client_request_id"]), ("running", "parse", "client1"))
        path = "/v1/jobs/" + job["id"]
        worker = self.jobs._worker_task
        if worker is not None:
            await asyncio.wait_for(worker, timeout=5)
        detail = (await self.client.get(path)).json()
        self.assertEqual(set(detail), DETAIL_FIELDS)
        self.assertEqual((detail["status"], detail["stage"], detail["progress"]), ("completed", "export", 1))
        listing = (await self.client.get("/v1/jobs")).json()
        self.assertEqual(listing, {"jobs": [{k: detail[k] for k in SUMMARY_FIELDS}],
                                   "active_count": 0, "queued_count": 0, "uploading_count": 0})

        first = (await self.client.get(path + "/items?limit=1")).json()
        self.assertEqual(first, {"job_id": job["id"], "total": 2, "offset": 0, "limit": 1,
                                 "has_more": True, "unit_label": "非空行", "items": detail["preview"][:1]})
        last = (await self.client.get(path + "/items?offset=1&limit=1")).json()
        self.assertFalse(last["has_more"])
        self.assertEqual(last["items"], detail["preview"][1:])
        item = last["items"][0]
        self.assertEqual((item["line_number"], item["ja"], item["zh_tw"]), (3, "b", "乙"))

        zh, bilingual = detail["outputs"]
        self.assertEqual((zh["key"], bilingual["key"]), ("txt_zh", "txt_bilingual"))
        download = await self.client.get(path + "/download/txt_zh")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.content.decode("utf-8-sig").splitlines(), ["甲", "", "乙"])
        self.assertEqual(zh, {"key": "txt_zh", "label": "繁中 TXT", "filename": "case.zh_tw.txt",
                              "format": "txt", "mode": "translation", "bytes": len(download.content),
                              "url": path + "/download/txt_zh"})

    async def test_missing_job_invalid_pagination_and_upload(self):
        for suffix in ("", "/items", "/download/txt_zh"):
            self.assertEqual((await self.client.get("/v1/jobs/missing" + suffix)).status_code, 404)
        for query in ("offset=-1", "limit=0", "limit=1001"):
            self.assertEqual((await self.client.get("/v1/jobs/missing/items?" + query)).status_code, 422)
        upload = await self.client.post("/v1/jobs?filename=a.txt", headers={"Content-Type": "multipart/form-data"})
        self.assertEqual(upload.status_code, 415)
