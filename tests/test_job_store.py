"""Durability and crash boundaries with small files and isolated SQLite databases."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.job_files import atomic_write, digest
from core.job_models import JobError, JobRecord
from core.job_store import JobStore


def sample(root, n=1):
    jid = f"{n:012x}"
    return JobRecord(jid, "a.txt", "a", "txt", "text", "quality", "quality", False, "utf-8",
                     str(root / jid), 1.0, client_request_id=f"request-{n}")


class StoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = JobStore(self.root)

    async def test_restart_normalizes_states_and_keeps_input(self):
        await self.store.initialize()
        for n, status in enumerate(["running", "queued", "paused", "pausing", "cancelling", "uploading"]):
            job = sample(self.root, n)
            job.status = status
            job.input_sha256 = digest(b"source")
            atomic_write(self.store.input_path(job), b"source")
            await self.store.save(job)
        await self.store.close()
        store = JobStore(self.root)
        restored = await store.initialize()
        self.addAsyncCleanup(store.close)
        self.assertEqual([restored[f"{n:012x}"].status for n in range(6)],
                         ["interrupted", "interrupted", "paused", "interrupted", "cancelled", "failed"])
        self.assertEqual(restored[job.id].error_code, "UPLOAD_INCOMPLETE")
        self.assertEqual(store.verify_input(job).read_bytes(), b"source")
        self.assertFalse(any(k.startswith("_") for k in job.to_store_dict()))
        self.assertNotIn("output_dir", job.to_store_dict())

    async def test_enforces_writer_lock_and_epoch(self):
        await self.store.initialize()
        self.addAsyncCleanup(self.store.close)
        with self.assertRaisesRegex(JobError, "STORE_IN_USE"):
            await JobStore(self.root).initialize()
        job = sample(self.root)
        job.run_epoch = 2
        await self.store.save(job)
        job.run_epoch = 1
        with self.assertRaisesRegex(JobError, "STALE_WORKER"):
            await self.store.save(job)

    async def test_corrupt_database_is_not_replaced(self):
        path = self.store.private("jobs.sqlite3")
        atomic_write(path, b"invalid database")
        with self.assertRaises(sqlite3.DatabaseError):
            await self.store.initialize()
        self.assertEqual(path.read_bytes(), b"invalid database")

    async def test_future_version_is_not_downgraded(self):
        path = self.store.private("jobs.sqlite3")
        path.parent.mkdir()
        db = sqlite3.connect(path)
        db.execute("PRAGMA user_version=5")
        db.close()
        before = path.read_bytes()
        with self.assertRaisesRegex(JobError, "UNSUPPORTED_SCHEMA"):
            await self.store.initialize()
        self.assertEqual(path.read_bytes(), before)

    async def test_bad_record_isolated_and_paths_confined(self):
        await self.store.initialize()
        await self.store.save(sample(self.root, 1))
        await self.store.save(sample(self.root, 2))
        await self.store.call(lambda: self.store.db.execute(
            "UPDATE jobs SET record='{' WHERE client_request_id='request-2'"))
        await self.store.close()
        store = JobStore(self.root)
        records = await store.initialize()
        self.addAsyncCleanup(store.close)
        self.assertEqual(list(records), [sample(self.root).id])
        self.assertIn(sample(self.root, 2).id, store.quarantined)
        for unsafe in ["../x", "..", "NUL.txt", "x.", "x:abc", r"c:\x", ""]:
            with self.subTest(unsafe=unsafe), self.assertRaises(JobError):
                store.job_path(sample(self.root).id, unsafe)

    async def test_atomic_publish_retries_transient_windows_lock(self):
        path = self.root / "data"
        replace = os.replace
        tries = 0

        def flaky(src, dst):
            nonlocal tries
            tries += 1
            if tries < 3:
                raise PermissionError
            replace(src, dst)

        with patch.object(os, "replace", side_effect=flaky), patch("core.job_files.time.sleep"):
            atomic_write(path, b"content")
        self.assertEqual(tries, 3)
        self.assertEqual(path.read_bytes(), b"content")
