import json
import mimetypes
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from smoodl.config import Settings
from smoodl.domain import (
    MAX_VIDEO_RESOLUTION,
    DownloadStrategy,
    MediaAsset,
    MediaKind,
    MediaPost,
    MediaVariant,
    WatermarkState,
)
from smoodl.errors import DependencyMissingError, SmooDLError
from smoodl.extractors.base import ExtractorRejectedError, host_matches
from smoodl.services.process import CommandRunner, command_error

_VIDEO_EXTENSIONS = {"mp4", "mov", "m4v", "webm", "mkv", "m3u8"}
_AUDIO_EXTENSIONS = {"mp3", "m4a", "aac", "ogg", "opus", "wav"}
# Message types in gallery-dl's JSON output.
_ERROR = -1
_MEDIA = 3


class GalleryDlExtractor:
    name = "gallery-dl"
    priority = 100
    platforms: tuple[str, ...] = ("tiktok", "instagram", "x", "pinterest")
    domains: tuple[str, ...] = (
        "tiktok.com",
        "instagram.com",
        "x.com",
        "twitter.com",
        "pinterest.com",
        "pin.it",
    )

    def __init__(self, settings: Settings, runner: CommandRunner) -> None:
        self._settings = settings
        self._runner = runner

    def supports(self, url: str) -> bool:
        return host_matches(url, self.domains)

    def is_available_for(self, _platform: str) -> bool:
        return shutil.which("gallery-dl") is not None

    def priority_for(self, url: str) -> int:
        # yt-dlp reads only the videos of a post, so it would silently drop the
        # photos of a mixed one. Ask gallery-dl first wherever photos can occur.
        path = urlparse(url).path
        if (
            host_matches(url, ("x.com", "twitter.com"))
            or (host_matches(url, ("instagram.com",)) and "/p/" in path)
            or (host_matches(url, ("tiktok.com",)) and "/photo/" in path)
        ):
            return 300
        return self.priority

    async def normalize_url(self, url: str) -> str:
        return url.strip()

    async def inspect(self, url: str) -> MediaPost:
        if shutil.which("gallery-dl") is None:
            raise DependencyMissingError("gallery-dl")
        platform = _platform_from_url(url)
        cookie_file = self._settings.cookie_file_for(url, self.name)
        if platform == "tiktok" and cookie_file:
            # TikTok answers public photo posts with 403 for some saved sessions,
            # so use the session only when anonymous access is not enough.
            try:
                assets = await self._extract(url, None)
            except (SmooDLError, ExtractorRejectedError):
                assets = await self._extract(url, cookie_file)
        else:
            assets = await self._extract(url, cookie_file)

        kinds = {asset.kind for asset in assets}
        if platform == "instagram" and "/p/" in urlparse(url).path and kinds == {MediaKind.VIDEO}:
            raise ExtractorRejectedError("Video-only posts use the video extractor")
        post_kind = next(iter(kinds)) if len(kinds) == 1 else MediaKind.MIXED
        return MediaPost(
            platform=platform,
            kind=post_kind,
            assets=assets,
        )

    async def _extract(self, url: str, cookie_file: Path | None) -> list[MediaAsset]:
        arguments = [
            # Resolve short links such as pin.it and include fallback URLs.
            "--resolve-json",
            "--option", "output.private=true",
            "--option", "extractor.twitter.previews=true",
            "--http-timeout", str(self._settings.extractor_socket_timeout_seconds),
            "--retries", "0",
        ]
        if cookie_file:
            arguments.extend(("--cookies", str(cookie_file)))
        arguments.append(url)
        result = await self._runner.run(
            "gallery-dl",
            *arguments,
            timeout_seconds=self._settings.job_timeout_seconds,
        )
        try:
            messages = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise ExtractorRejectedError("gallery-dl returned invalid metadata") from error

        assets: list[MediaAsset] = []
        for message in messages:
            # Failures are reported in the output, with a zero exit status. One
            # after some media means the post is incomplete, so report it as well.
            if message[0] == _ERROR:
                failure = message[1]
                raise command_error("gallery-dl", f"{failure['error']}: {failure['message']}")
            if message[0] == _MEDIA and message[2].get("type") == "preview" and assets:
                # X lists the preview image of a video right after it.
                assets[-1].thumbnail_url = _thumbnail_url(str(message[1]))
            elif message[0] == _MEDIA and (
                asset := _asset(len(assets) + 1, str(message[1]), message[2])
            ):
                assets.append(asset)
        if not assets:
            if "[error]" in result.stderr:
                raise command_error("gallery-dl", result.stderr)
            raise ExtractorRejectedError("gallery-dl did not find downloadable media")
        return assets


def _asset(index: int, url: str, metadata: dict[str, Any]) -> MediaAsset | None:
    extension = str(metadata.get("extension") or "").lower()
    strategy = DownloadStrategy.DIRECT
    fallbacks = [str(item) for item in metadata.get("_fallback") or []]
    if url.startswith("ytdl:"):
        # A stream manifest. Prefer the complete file offered alongside it.
        url = url.removeprefix("ytdl:")
        if fallbacks:
            url, *fallbacks = fallbacks
        elif urlparse(url).path.endswith(".m3u8"):
            strategy = DownloadStrategy.YT_DLP
        else:
            raise ExtractorRejectedError("gallery-dl returned an unsupported video manifest")
    # Skip text blocks and the background music of photo posts.
    if urlparse(url).scheme not in {"http", "https"} or extension in _AUDIO_EXTENSIONS:
        return None

    # X names only its largest copy here. yt-dlp can fetch the 1080p one instead.
    size = re.search(r"//video\.twimg\.com/.+/(\d+)x(\d+)/", url)
    if size and min(map(int, size.groups())) > MAX_VIDEO_RESOLUTION:
        url = f"https://x.com/i/web/status/{metadata['tweet_id']}/video/{index}"
        strategy = DownloadStrategy.YT_DLP

    kind = MediaKind.VIDEO if extension in _VIDEO_EXTENSIONS else MediaKind.IMAGE
    filename = str(metadata.get("filename") or f"media-{index}")
    if extension:
        filename = f"{filename}.{extension}"
    headers = metadata.get("_http_headers") or {}
    return MediaAsset(
        index=index,
        kind=kind,
        title=f"Media {index}",
        thumbnail_url=(
            _thumbnail_url(url) if kind == MediaKind.IMAGE else metadata.get("display_url")
        ),
        variants=[
            MediaVariant(
                url=url,
                mime_type=mimetypes.guess_type(filename)[0],
                container=extension or None,
                watermark=WatermarkState.UNKNOWN,
                strategy=strategy,
                filename_hint=filename,
                headers={
                    name: value
                    for name, value in headers.items()
                    if name.lower() in {"user-agent", "referer"} and isinstance(value, str)
                },
                tool_metadata={"fallback_urls": fallbacks},
            )
        ],
    )


def _thumbnail_url(url: str) -> str:
    """Address a small copy of a photo, as the client loads one for every choice."""
    host = urlparse(url).hostname
    if host == "pbs.twimg.com":
        return url.replace("name=orig", "name=small")
    if host == "i.pinimg.com":
        return url.replace("/originals/", "/474x/")
    return url


def _platform_from_url(url: str) -> str:
    if host_matches(url, ("pinterest.com", "pin.it")):
        return "pinterest"
    if host_matches(url, ("instagram.com",)):
        return "instagram"
    if host_matches(url, ("tiktok.com",)):
        return "tiktok"
    return "x"
