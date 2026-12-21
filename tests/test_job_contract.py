"""Real ASGI routes and tiny TXT jobs with no sockets, model, audio or desktop."""
import asyncio
import os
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
        self.app = app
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

    async def test_upload_guards_and_endpoint_mismatch(self):
        path = "/v1/jobs?filename=a.txt"
        for query in ("&mode=bad", "&use_glossary=bad", "&asr_mode=bad"):
            response = await self.client.post(path + query, content=b"a")
            self.assertEqual(response.status_code, 400)
        mismatch = await self.client.post(path + "&expected_endpoint_sig=stale", content=b"a")
        self.assertEqual(mismatch.status_code, 409)
        self.jobs.translator.release_session.assert_called_once()
        self.app.state.shutting_down = True
        self.assertEqual((await self.client.post(path, content=b"a")).status_code, 503)
        self.assertEqual(self.jobs.list_jobs(), [])

    async def test_cancel_all_drops_queue_and_releases_session_after_worker(self):
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause(_mode):
            entered.set()
            await resume.wait()

        self.jobs.translator.prepare_mode.side_effect = pause
        url = "/v1/jobs?filename=a.txt&encoding=utf-8&use_glossary=false"
        first = (await self.client.post(url, content=b"a")).json()
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            worker = self.jobs._worker_task
            second = (await self.client.post(url, content=b"b")).json()
            self.assertEqual(second["status"], "queued")
            data = (await self.client.post("/v1/jobs/cancel-all")).json()
            self.assertEqual(data["cancelled_ids"], [second["id"], first["id"]])
            self.assertEqual((data["active_count"], data["queued_count"]), (1, 0))
            self.assertEqual(self.jobs.get_job(first["id"])["status"], "cancelling")
            self.assertEqual(self.jobs.get_job(second["id"])["status"], "cancelled")
            self.jobs.translator.release_session.assert_not_called()
        finally:
            resume.set()
        await asyncio.wait_for(worker, timeout=5)
        self.jobs.translator.release_session.assert_called_once()
        self.assertIsNone(self.jobs._active_job_id)
        self.assertEqual(self.jobs.get_job(first["id"])["status"], "cancelled")
        self.assertEqual(list(self.jobs.output_root.iterdir()), [])

    async def test_second_commit_failure_rolls_back_first_output(self):
        replace = os.replace

        def fail_second(src, dst):
            if dst.name.endswith(".bilingual.txt"):
                raise OSError("simulated commit failure")
            replace(src, dst)

        with patch.object(os, "replace", side_effect=fail_second) as publish, self.assertLogs(level="ERROR"):
            response = await self.client.post("/v1/jobs?filename=a.txt&encoding=utf-8&use_glossary=false", content=b"a")
            job_id = response.json()["id"]
            worker = self.jobs._worker_task
            if worker:
                await asyncio.wait_for(worker, timeout=5)
        self.assertEqual(publish.call_count, 2)
        detail = self.jobs.get_job(job_id)
        self.assertEqual((detail["status"], detail["error"]), ("failed", "simulated commit failure"))
        self.assertEqual(detail["outputs"], [])
        self.assertIsNone(self.jobs.get_download_file(job_id, "txt_zh"))
        self.assertEqual(list(self.jobs.output_root.iterdir()), [])

    async def test_subtitle_recoverable_failure_and_download_headers(self):
        self.jobs.translator.translate_line.side_effect = [
            LineTranslation("a", "", "", False, False, "line failed")
        ]
        response = await self.client.post(
            "/v1/jobs?filename=demo.srt&encoding=utf-8&use_glossary=false",
            content=b"1\n00:00:01,000 --> 00:00:02,000\na\n",
        )
        path = "/v1/jobs/" + response.json()["id"]
        worker = self.jobs._worker_task
        if worker:
            await asyncio.wait_for(worker, timeout=5)
        detail = (await self.client.get(path)).json()
        self.assertEqual((detail["status"], detail["failed_line_numbers"]), ("completed_with_errors", [1]))
        self.assertEqual(detail["preview"][0]["zh_tw"], "a")
        keys = [o["key"] for o in detail["outputs"]]
        self.assertEqual(keys, ["srt_zh", "srt_bilingual", "txt_zh", "txt_bilingual", "lrc_zh", "lrc_bilingual"])
        download = await self.client.get(path + "/download/srt_zh")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.headers["x-content-type-options"], "nosniff")
        self.assertEqual(download.headers["content-disposition"], "attachment; filename*=UTF-8''demo.zh_tw.srt")
        self.assertEqual((await self.client.post(path + "/cancel")).json(), detail)
