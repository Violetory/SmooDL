import asyncio
import shutil
from dataclasses import dataclass

from smoodl.errors import DependencyMissingError, SmooDLError


@dataclass(frozen=True, slots=True)
class CommandResult:
    stdout: str
    stderr: str


_EXTRACTOR_TOOLS = {"yt-dlp", "gallery-dl"}
_VERIFICATION_MARKERS = (
    "challenge_required",
    "checkpoint_required",
    "redirect to challenge page",
    "captcha",
)
_AUTH_MARKERS = (
    "login_required",
    "login required",
    "log in to",
    "login to",
    "redirect to login page",
    "authentication required",
    "authrequired",
    "401 unauthorized",
    "cookies are needed",
)
_NETWORK_MARKERS = (
    "timed out",
    "network is unreachable",
    "connection refused",
    "failed to establish a new connection",
    "name resolution",
    "name or service not known",
    "unable to connect",
)


def command_error(executable: str, output: str) -> SmooDLError:
    """Turn a tool's failure output into an error the client can act on."""
    failure = output.lower()
    if executable in _EXTRACTOR_TOOLS:
        if "429" in failure or "too many requests" in failure:
            return SmooDLError(
                "UPSTREAM_RATE_LIMITED",
                "媒体平台暂时限制了服务器请求。请稍后重试，避免连续点击；"
                "若持续发生，需要更新该平台登录 Cookie 或检查服务器访问限制。",
                429,
                True,
            )
        if any(marker in failure for marker in _VERIFICATION_MARKERS):
            return SmooDLError(
                "PLATFORM_VERIFICATION_REQUIRED",
                "媒体平台要求账号验证，请在该平台网页完成验证后更新服务器 Cookie。",
                422,
            )
        if any(marker in failure for marker in _AUTH_MARKERS):
            return SmooDLError(
                "PLATFORM_AUTH_REQUIRED",
                "该媒体需要平台登录状态，请配置或更新该平台的服务器 Cookie。",
                422,
            )
        if any(marker in failure for marker in _NETWORK_MARKERS):
            return SmooDLError(
                "UPSTREAM_UNREACHABLE",
                "服务器无法连接媒体网站，请检查服务器网络或配置可用的出站代理后重试。",
                502,
                True,
            )
    message = output.strip().splitlines()[-1:] or [f"{executable} failed"]
    return SmooDLError(
        code="EXTRACTOR_FAILED",
        message=message[0][:500],
        status_code=422,
        retryable=True,
    )


class CommandRunner:
    async def run(
        self,
        executable: str,
        *arguments: str,
        timeout_seconds: int,
    ) -> CommandResult:
        path = shutil.which(executable)
        if path is None:
            raise DependencyMissingError(executable)

        process = await asyncio.create_subprocess_exec(
            path,
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout_seconds,
            )
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                process.kill()
            await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise SmooDLError(
                code="EXTRACTOR_TIMEOUT",
                message=f"{executable} exceeded the execution timeout",
                status_code=504,
                retryable=True,
            ) from error

        decoded_stdout = stdout.decode(errors="replace")
        decoded_stderr = stderr.decode(errors="replace")
        if process.returncode != 0:
            raise command_error(executable, decoded_stderr)
        return CommandResult(stdout=decoded_stdout, stderr=decoded_stderr)
