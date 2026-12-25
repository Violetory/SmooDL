import asyncio
import os
import sys
from pathlib import Path

import pytest

from smoodl.domain import MediaPost
from smoodl.errors import SmooDLError
from smoodl.extractors.registry import ExtractorRegistry
from smoodl.services.process import CommandRunner


class UnreachableExtractor:
    name = "unreachable"
    priority = 10
    platforms = ("instagram",)

    def supports(self, _url: str) -> bool:
        return True

    async def normalize_url(self, url: str) -> str:
        return url

    async def inspect(self, _url: str) -> MediaPost:
        raise SmooDLError("UPSTREAM_UNREACHABLE", "network unavailable", 502, True)


@pytest.mark.asyncio
async def test_network_failure_survives_unhelpful_fallback() -> None:
    class RejectedFallback(UnreachableExtractor):
        priority = 1

        async def inspect(self, _url: str) -> MediaPost:
            raise SmooDLError("EXTRACTOR_FAILED", "no media", 422)

    registry = ExtractorRegistry([UnreachableExtractor(), RejectedFallback()])
    with pytest.raises(SmooDLError) as caught:
        await registry.inspect("https://www.instagram.com/reel/example/")
    assert caught.value.code == "UPSTREAM_UNREACHABLE"


@pytest.mark.asyncio
async def test_inspection_deadline_cancels_stalled_extractor() -> None:
    cancelled = asyncio.Event()

    class StalledExtractor(UnreachableExtractor):
        async def inspect(self, _url: str) -> MediaPost:
            try:
                await asyncio.sleep(60)
                raise AssertionError("deadline failed")
            finally:
                cancelled.set()

    registry = ExtractorRegistry([StalledExtractor()], inspection_timeout_seconds=0.03)
    with pytest.raises(SmooDLError) as caught:
        await registry.inspect("https://www.instagram.com/reel/example/")
    assert caught.value.code == "EXTRACTOR_TIMEOUT"
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_cancelled_command_does_not_leave_a_running_process(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    task = asyncio.create_task(
        CommandRunner().run(
            sys.executable,
            "-c",
            "import os,sys,time; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)",
            str(pid_file),
            timeout_seconds=30,
        )
    )
    try:
        async with asyncio.timeout(5):
            while not pid_file.exists():
                await asyncio.sleep(0.01)
        pid = int(pid_file.read_text())
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_connection_error_returns_actionable_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("smoodl.services.process.shutil.which", lambda _name: sys.executable)
    with pytest.raises(SmooDLError) as caught:
        await CommandRunner().run(
            "gallery-dl",
            "-c",
            'import sys; sys.stderr.write("[instagram] Network is unreachable"); sys.exit(1)',
            timeout_seconds=5,
        )
    assert caught.value.code == "UPSTREAM_UNREACHABLE"
    assert caught.value.retryable
    assert "服务器" in caught.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("HttpError: 429 Too Many Requests at /accounts/login/", "UPSTREAM_RATE_LIMITED"),
        ("Login required. Use cookies.", "PLATFORM_AUTH_REQUIRED"),
        ("challenge_required", "PLATFORM_VERIFICATION_REQUIRED"),
    ],
)
async def test_platform_access_errors_are_actionable(monkeypatch, failure, expected):
    monkeypatch.setattr("smoodl.services.process.shutil.which", lambda _name: sys.executable)
    with pytest.raises(SmooDLError) as caught:
        await CommandRunner().run(
            "gallery-dl",
            "-c",
            "import sys;sys.stderr.write(sys.argv[1]);sys.exit(1)",
            failure,
            timeout_seconds=5,
        )
    assert caught.value.code == expected
    assert "accounts/login" not in caught.value.message
