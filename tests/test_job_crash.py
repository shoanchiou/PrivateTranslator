"""Kill only a dedicated test child after the first SQLite checkpoint COMMIT."""
import asyncio
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from core import make_default_config
from core.jobs import JobManager
from core.providers import default_profiles
from core.translator import LineTranslation

CHILD = """
import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import Mock, AsyncMock

from core import job_checkpoints, make_default_config
from core.jobs import JobManager
from core.providers import default_profiles
from core.translator import LineTranslation

commit = job_checkpoints.checkpoint

async def crash_after_commit(store, job, event, completed):
    await commit(store, job, event, completed)
    if job.checkpoint_seq == 1:
        os._exit(73)

async def chunks():
    yield b'a\\nb\\nc'

async def main():
    job_checkpoints.checkpoint = crash_after_commit
    tr = Mock()
    tr.get_profile_for_mode.return_value = default_profiles()[1]
    tr.prepare_mode = AsyncMock()
    tr.translate_line = AsyncMock(return_value=LineTranslation('a', 'A', 'raw-a', True, False))
    jobs = JobManager(make_default_config(), None, tr, Path(sys.argv[1]))
    await jobs.initialize()
    await jobs.create_and_start_from_stream('crash.txt', chunks(), 5, encoding='utf-8',
                                            client_request_id='crash', use_glossary=False)
    await jobs._worker_task

asyncio.run(main())
"""


class CrashTests(unittest.IsolatedAsyncioTestCase):
    async def test_commit_survives_abrupt_process_exit(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "output"
        child = await asyncio.to_thread(
            subprocess.run, [sys.executable, "-c", CHILD, str(root)],
            cwd=Path(__file__).resolve().parents[1], timeout=25, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(child.returncode, 73, child.stderr)
        self.assertTrue((root / ".jobstate" / "jobs.sqlite3-wal").is_file())
        tr = Mock()
        tr.get_profile_for_mode.return_value = default_profiles()[1]
        tr.prepare_mode = AsyncMock()
        tr.translate_line = AsyncMock(side_effect=lambda src, **kw: LineTranslation(
            src, src.upper(), "raw-" + src, True, False))
        manager = JobManager(make_default_config(), None, tr, root)
        await manager.initialize()
        self.addAsyncCleanup(manager.shutdown)
        job = manager.by_request("crash")
        self.assertEqual((job.status, job.checkpoint_seq), ("interrupted", 1))
        self.assertIsNone(manager._worker_task)
        tr.acquire_session.assert_not_called()
        tr.prepare_mode.assert_not_awaited()
        tr.translate_line.assert_not_awaited()
        await manager.change(job.id, "resume")
        await asyncio.wait_for(manager._worker_task, timeout=10)
        self.assertEqual([c.kwargs["src"] for c in tr.translate_line.await_args_list], ["b", "c"])
        self.assertEqual(list(tr.translate_line.await_args_list[0].kwargs["history"]), [("a", "raw-a")])
        self.assertEqual((job.status, job.checkpoint_seq), ("completed", 3))
        self.assertEqual([row["zh_tw"] for row in job.preview], ["A", "B", "C"])
