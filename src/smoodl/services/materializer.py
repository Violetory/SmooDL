import asyncio
import json
import logging
import mimetypes
import shutil
import tempfile
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urljoin, urlparse
from uuid import uuid4

import httpx

from smoodl.config import Settings
from smoodl.domain import (
    MAX_VIDEO_RESOLUTION,
    Artifact,
    DownloadStrategy,
    Job,
    MediaAsset,
    MediaVariant,
    QualityPolicy,
    Transformation,
)
from smoodl.domain.models import new_id
from smoodl.errors import DependencyMissingError, SmooDLError
from smoodl.services import live_photo
from smoodl.services.network import download_timeout, validate_public_url
from smoodl.services.process import CommandRunner
from smoodl.storage.base import ArtifactStorage
from smoodl.storage.local import safe_filename

logger = logging.getLogger(__name__)

# Names a file by what the server sent, not by what its URL suggested.
_MEDIA_SUFFIXES = {
    "image/jpeg": (".jpg", ".jpeg"),
    "image/png": (".png",),
    "image/webp": (".webp",),
    "image/heic": (".heic",),
    "video/mp4": (".mp4", ".m4v"),
    "video/quicktime": (".mov",),
}


class Materializer(Protocol):
    async def materialize(
        self,
        job: Job,
        asset: MediaAsset,
        variant: MediaVariant,
    ) -> Artifact: ...


class DefaultMaterializer:
    def __init__(
        self,
        settings: Settings,
        runner: CommandRunner,
        storage: ArtifactStorage,
    ) -> None:
        self._settings = settings
        self._runner = runner
        self._storage = storage
        # Many downloads can finish together; their ffmpeg and ffprobe runs take turns.
        self._media_tools = asyncio.Semaphore(2)
        self._settings.work_dir.mkdir(parents=True, exist_ok=True)

    async def materialize(
        self,
        job: Job,
        asset: MediaAsset,
        variant: MediaVariant,
    ) -> Artifact:
        if variant.strategy == DownloadStrategy.YT_DLP:
            return await self._materialize_with_yt_dlp(job, asset, variant)
        return await self._materialize_direct(job, asset, variant)

    async def _materialize_with_yt_dlp(
        self,
        job: Job,
        asset: MediaAsset,
        variant: MediaVariant,
    ) -> Artifact:
        if shutil.which("yt-dlp") is None:
            raise DependencyMissingError("yt-dlp")
        if job.post and job.post.platform == "youtube" and shutil.which("deno") is None:
            raise DependencyMissingError("deno")

        with tempfile.TemporaryDirectory(dir=self._settings.work_dir) as temporary:
            directory = Path(temporary)
            output = directory / "%(title).180B [%(id)s].%(ext)s"
            arguments = [
                "--no-playlist",
                "--no-progress",
                "--no-warnings",
                # The largest video up to this size, counted on its shorter side.
                "--format-sort",
                f"res:{MAX_VIDEO_RESOLUTION}",
                # HLS videos arrive as many small files; fetching them one by one is slow.
                "--concurrent-fragments",
                "4",
                "--merge-output-format",
                "mkv",
                "--output",
                str(output),
            ]
            if shutil.which("deno") is not None:
                arguments.extend(("--js-runtimes", "deno"))
            if job.options.quality == QualityPolicy.IOS_COMPATIBLE:
                arguments.extend(
                    (
                        "--format",
                        # HLS sources label their separate audio track as mp4.
                        "bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]/b[ext=mp4]"
                        "/bv*[ext=mp4][vcodec^=avc1]+ba[ext=mp4]",
                        "--merge-output-format",
                        "mp4",
                    )
                )
            if cookie_file := self._settings.cookie_file_for(job.source_url, "yt-dlp"):
                arguments.extend(("--cookies", str(cookie_file)))
            # Reuse inspection metadata instead of requesting the post again.
            # A second extraction can trigger platform rate limits and, for a
            # multi-video post, download unrelated assets a second time.
            info = variant.tool_metadata.get("info_json")
            if isinstance(info, dict):
                info_path = directory / "source.info.json"
                info_path.write_text(json.dumps(info), encoding="utf-8")
                info_path.chmod(0o600)
                arguments.extend(("--load-info-json", str(info_path)))
            else:
                arguments.append(variant.url)
            await self._runner.run(
                "yt-dlp",
                *arguments,
                timeout_seconds=self._settings.job_timeout_seconds,
            )
            media_files = [
                path
                for path in directory.iterdir()
                if path.is_file() and path.suffix not in {".part", ".ytdl", ".json"}
            ]
            if not media_files:
                raise SmooDLError("DOWNLOAD_FAILED", "yt-dlp produced no media file", 502, True)
            source = max(media_files, key=lambda path: path.stat().st_size)
            if source.stat().st_size > self._settings.max_download_bytes:
                raise SmooDLError("FILE_TOO_LARGE", "The downloaded file exceeds the limit", 413)
            return await self._store_artifact(
                job=job,
                asset=asset,
                source=source,
                filename=source.name,
                mime_type=mimetypes.guess_type(source.name)[0] or "application/octet-stream",
                transformation=(
                    Transformation.REMUX
                    if bool(variant.tool_metadata.get("requires_merge"))
                    else Transformation.NONE
                ),
            )

    async def _materialize_direct(
        self,
        job: Job,
        asset: MediaAsset,
        variant: MediaVariant,
    ) -> Artifact:
        with tempfile.TemporaryDirectory(dir=self._settings.work_dir) as temporary:
            directory = Path(temporary)
            filename = safe_filename(variant.filename_hint or f"media-{asset.index}")
            source = directory / filename
            mime_type = await self._download_variant(variant, source)
            suffix = _MEDIA_SUFFIXES.get(mime_type)
            if suffix and Path(filename).suffix.lower() not in suffix:
                filename = f"{Path(filename).stem}{suffix[0]}"
            if job.options.live_photos and asset.motion:
                try:
                    package = await self._live_photo(
                        asset.motion, variant, source, filename, mime_type
                    )
                except (SmooDLError, OSError, ValueError) as error:
                    # The photo itself is fine, so it is delivered without its motion.
                    logger.warning("Live Photo of %s failed: %s", asset.id, error)
                else:
                    artifact = await self._store_artifact(
                        job=job,
                        asset=asset,
                        source=package,
                        filename=package.name,
                        mime_type="application/zip",
                        transformation=Transformation.REMUX,
                    )
                    size = {"width": variant.width, "height": variant.height}
                    if not variant.width:
                        size = await self._probe(source)
                    artifact.width, artifact.height = size.get("width"), size.get("height")
                    artifact.save_target = "live_photo"
                    return artifact
            artifact = await self._store_artifact(
                job=job,
                asset=asset,
                source=source,
                filename=filename,
                mime_type=mime_type,
                transformation=Transformation.NONE,
            )
            if mime_type == "image/heic":
                # ffprobe measures a single tile of the grid a HEIC photo is made of.
                artifact.width, artifact.height = variant.width, variant.height
            return artifact

    async def _download_variant(self, variant: MediaVariant, destination: Path) -> str:
        # An original can be missing, too large, or of another file type than
        # expected. Its alternatives are tried in the order they are listed. They can
        # be smaller, so a host that does not answer only leads to its mirrors.
        mirrors = variant.tool_metadata.get("mirror_urls", [])
        urls = [variant.url, *mirrors, *variant.tool_metadata.get("fallback_urls", [])]
        for position, url in enumerate(urls, start=1):
            has_mirror = position <= len(mirrors)
            try:
                mime_type = await self._download_direct(
                    url, variant.headers, destination, has_mirror=has_mirror
                )
                break
            except SmooDLError as error:
                if error.code != "FILE_TOO_LARGE" or position == len(urls):
                    raise
            except httpx.HTTPError as error:
                if has_mirror or (
                    isinstance(error, httpx.HTTPStatusError) and position < len(urls)
                ):
                    logger.warning(
                        "%s failed (%s), trying the next address",
                        urlparse(url).hostname,
                        type(error).__name__,
                    )
                    continue
                raise SmooDLError(
                    "DOWNLOAD_FAILED", "媒体文件下载失败，请重新解析后再试。", 502, True
                ) from error
        if mime_type == "application/octet-stream":
            # Some CDN regions do not name the type of an original.
            mime_type = _image_type(destination) or variant.mime_type or mime_type
        return mime_type

    async def _live_photo(
        self, motion: MediaVariant, still: MediaVariant, photo: Path, filename: str, mime_type: str
    ) -> Path:
        """Package a photo and its clip as the Live Photo bundle that iOS imports."""
        if shutil.which("ffmpeg") is None:
            raise DependencyMissingError("ffmpeg")
        bundle = photo.parent / f"{Path(filename).stem}.pvt"
        bundle.mkdir()
        image = bundle / filename
        identifier = await asyncio.to_thread(live_photo.read_identifier, photo)
        if identifier or mime_type == "image/jpeg":
            shutil.copyfile(photo, image)
        else:
            # Only a JPEG can be given an identifier, so other formats are converted.
            image = image.with_suffix(".jpg")
            jpeg_url = still.tool_metadata.get("jpeg_url")
            if jpeg_url:
                await self._download_direct(jpeg_url, still.headers, image)
            else:
                await self._ffmpeg("-i", photo, "-frames:v", "1", "-q:v", "1", "-qmin", "1", image)
            identifier = await asyncio.to_thread(live_photo.read_identifier, image)
        if not identifier:
            identifier = str(uuid4()).upper()
            await asyncio.to_thread(live_photo.tag_jpeg, image, identifier)

        clip = photo.parent / "motion"
        await self._download_variant(motion, clip)
        movie = image.with_suffix(".mov")
        # iOS plays HEVC only under this name; other files may call it "hev1".
        codec = (await self._probe(clip)).get("video_codec")
        tag = ("-tag:v", "hvc1") if codec == "hevc" else ()
        await self._ffmpeg(
            *("-i", clip, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", *tag),
            *("-map_metadata", "-1", "-f", "mov", movie),
        )
        await asyncio.to_thread(live_photo.tag_movie, movie, identifier)
        return await asyncio.to_thread(live_photo.pack, bundle)

    async def _ffmpeg(self, *arguments: str | Path) -> None:
        async with self._media_tools:
            await self._runner.run(
                "ffmpeg",
                *("-nostdin", "-v", "error", "-y", *map(str, arguments)),
                timeout_seconds=self._settings.job_timeout_seconds,
            )

    async def _download_direct(
        self,
        current_url: str,
        headers: dict[str, str],
        destination: Path,
        *,
        has_mirror: bool = False,
    ) -> str:
        timeout = download_timeout(self._settings.http_timeout_seconds, has_mirror=has_mirror)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for _ in range(6):
                await validate_public_url(current_url)
                async with client.stream(
                    "GET",
                    current_url,
                    headers=headers,
                    follow_redirects=False,
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise SmooDLError(
                                "DOWNLOAD_FAILED",
                                "Media redirect has no location",
                                502,
                            )
                        current_url = urljoin(current_url, location)
                        continue
                    response.raise_for_status()
                    expected = int(response.headers.get("content-length", "0") or 0)
                    if expected > self._settings.max_download_bytes:
                        raise SmooDLError("FILE_TOO_LARGE", "The media file exceeds the limit", 413)
                    size = 0
                    with destination.open("wb") as handle:
                        async for chunk in response.aiter_bytes():
                            size += len(chunk)
                            if size > self._settings.max_download_bytes:
                                raise SmooDLError(
                                    "FILE_TOO_LARGE",
                                    "The media file exceeds the limit",
                                    413,
                                )
                            handle.write(chunk)
                    return str(
                        response.headers.get(
                            "content-type",
                            "application/octet-stream",
                        ).split(";", 1)[0]
                    )
        raise SmooDLError("DOWNLOAD_FAILED", "Too many media redirects", 502, True)

    async def _store_artifact(
        self,
        *,
        job: Job,
        asset: MediaAsset,
        source: Path,
        filename: str,
        mime_type: str,
        transformation: Transformation,
    ) -> Artifact:
        artifact_id = new_id("file")
        stored = await self._storage.put_file(
            job_id=job.id,
            artifact_id=artifact_id,
            source=source,
            filename=filename,
        )
        metadata = await self._probe(source)
        return Artifact(
            id=artifact_id,
            asset_id=asset.id,
            storage_key=stored.key,
            filename=filename,
            mime_type=mime_type,
            bytes=stored.bytes,
            sha256=stored.sha256,
            width=metadata.get("width"),
            height=metadata.get("height"),
            video_codec=metadata.get("video_codec"),
            audio_codec=metadata.get("audio_codec"),
            transformation=transformation,
            save_target=_save_target(mime_type, metadata),
        )

    async def _probe(self, source: Path) -> dict[str, Any]:
        if shutil.which("ffprobe") is None:
            return {}
        try:
            async with self._media_tools:
                result = await self._runner.run(
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_streams",
                    "-of",
                    "json",
                    str(source),
                    timeout_seconds=30,
                )
            data = json.loads(result.stdout)
        except (SmooDLError, json.JSONDecodeError):
            return {}
        metadata: dict[str, Any] = {}
        for stream in data.get("streams", []):
            if stream.get("codec_type") == "video":
                metadata["width"] = stream.get("width")
                metadata["height"] = stream.get("height")
                metadata["video_codec"] = stream.get("codec_name")
            elif stream.get("codec_type") == "audio":
                metadata["audio_codec"] = stream.get("codec_name")
        return metadata


def _image_type(path: Path) -> str | None:
    with path.open("rb") as handle:
        head = handle.read(12)
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:4] == b"RIFF" and head[8:] == b"WEBP":
        return "image/webp"
    if head[4:] in {b"ftypheic", b"ftypheix", b"ftypmif1"}:
        return "image/heic"
    return None


def _save_target(mime_type: str, metadata: dict[str, Any]) -> str:
    if mime_type.startswith("image/"):
        return "photos"
    if mime_type in {"video/mp4", "video/quicktime"} and metadata.get("video_codec") in {
        None,
        "h264",
        "hevc",
    }:
        return "photos"
    return "files"
