"""One download for all the files of a job, which saves a phone a round trip per file."""

import shutil
import tempfile
import zipfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import BinaryIO, cast

from starlette.concurrency import run_in_threadpool

from smoodl.domain import Job, JobStatus

# A broken transfer has to start over, and a large file gains little from this.
_MAX_BUNDLE_BYTES = 200 * 1024 * 1024
_CHUNK_BYTES = 256 * 1024


def can_bundle(job: Job) -> bool:
    """Whether a client can save every file by unpacking it straight into Photos."""
    return (
        job.status == JobStatus.COMPLETED
        and len(job.artifacts) > 1
        and all(item.save_target in {"photos", "live_photo"} for item in job.artifacts)
        and sum(item.bytes for item in job.artifacts) <= _MAX_BUNDLE_BYTES
    )


def build_bundle(files: list[tuple[Path, str]], work_dir: Path) -> tuple[BinaryIO, int]:
    """Zip the files, numbered in order, into an unnamed file that vanishes when closed.

    Photos and videos are compressed already, so they are stored as they are.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    # The caller streams from it, so it has to outlive this function.
    target = cast(BinaryIO, tempfile.TemporaryFile(dir=work_dir))  # noqa: SIM115
    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:
            for number, (path, filename) in enumerate(files, 1):
                info = zipfile.ZipInfo(f"{number:03d} {filename}")
                info.external_attr = 0o644 << 16
                info.file_size = path.stat().st_size
                with path.open("rb") as source, archive.open(info, "w") as entry:
                    shutil.copyfileobj(source, entry, _CHUNK_BYTES)
        size = target.tell()
        target.seek(0)
    except BaseException:
        target.close()
        raise
    return target, size


async def read_bundle(source: BinaryIO) -> AsyncIterator[bytes]:
    try:
        while chunk := await run_in_threadpool(source.read, _CHUNK_BYTES):
            yield chunk
    finally:
        source.close()
