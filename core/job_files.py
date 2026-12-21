"""Path boundaries and durable writes for locally owned job artifacts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from core.job_models import JobError

JOB_ID = re.compile(r"[a-f0-9]{12}")
RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_hash(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def safe_path(root: Path, *components: str) -> Path:
    """Accept single path components only. Refuse links, junctions and device paths."""
    path = root
    for part in (None, *components):
        if part is not None:
            if (not part or part != part.rstrip(" .") or RESERVED.match(part)
                    or re.search(r'[<>:"/\\|?*\x00-\x1f]', part)):
                raise JobError("UNSAFE_PATH")
            path /= part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise JobError("UNSAFE_PATH")
    return path


def durable_write(path: Path, content: bytes) -> None:
    with path.open("xb") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())


def replace(src: Path, dst: Path) -> None:
    for wait in (0.05, 0.1, 0.2, None):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if wait is None:
                raise
            time.sleep(wait)


def atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pt-", suffix=".tmp", delete=False)
    try:
        with tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        replace(Path(tmp.name), path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
