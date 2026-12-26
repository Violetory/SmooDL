"""Douyin photo and video posts from first-party page data and the web detail endpoint."""

import asyncio
import json
import re
from html.parser import HTMLParser
from http.cookiejar import LoadError, MozillaCookieJar
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urljoin, urlparse

import httpx

from smoodl.config import Settings
from smoodl.domain import (
    MAX_VIDEO_RESOLUTION,
    DownloadStrategy,
    MediaAsset,
    MediaKind,
    MediaPost,
    MediaVariant,
)
from smoodl.errors import SmooDLError
from smoodl.extractors.base import host_matches
from smoodl.services.network import validate_public_url

_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1"
)
_HEADERS = {"User-Agent": _USER_AGENT, "Referer": "https://www.douyin.com/"}
_PLAY_HOST = "aweme.snssdk.com"
_MAX_METADATA_BYTES = 4 * 1024 * 1024


class DouyinExtractor:
    name = "douyin"
    priority = 200
    platforms: tuple[str, ...] = ("douyin",)
    domains: tuple[str, ...] = ("douyin.com", "iesdouyin.com")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def supports(self, url: str) -> bool:
        return urlparse(url).scheme in {"http", "https"} and host_matches(url, self.domains)

    def _client(self) -> httpx.AsyncClient:
        cookies = httpx.Cookies()
        if path := self._settings.douyin_cookies_file:
            jar = MozillaCookieJar(str(path))
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except (OSError, LoadError) as error:
                raise SmooDLError(
                    "DOUYIN_COOKIE_CONFIG", "服务器无法读取抖音 Cookie 文件，请检查配置。", 503
                ) from error
            for cookie in jar:
                # Netscape exporters commonly use zero for session-cookie expiry.
                if cookie.expires == 0:
                    cookie.expires = None
                if cookie.is_expired():
                    continue
                # Only first-party session cookies belong in metadata requests.
                if cookie.domain.lstrip(".") in self.domains or any(
                    cookie.domain.endswith(f".{domain}") for domain in self.domains
                ):
                    cookies.jar.set_cookie(cookie)
        return httpx.AsyncClient(
            cookies=cookies,
            headers=_HEADERS,
            timeout=self._settings.extractor_socket_timeout_seconds,
            follow_redirects=False,
        )

    async def normalize_url(self, url: str) -> str:
        url = url.strip()
        if not self.supports(url):
            raise SmooDLError("UNSUPPORTED_URL", "请提供有效的抖音作品链接。", 422)
        if source_id := _source_id(url):
            return f"https://www.douyin.com/note/{source_id}"
        async with self._client() as client:
            resolved, _ = await self._fetch(client, url, stop_at_post=True)
        if source_id := _source_id(resolved):
            return f"https://www.douyin.com/note/{source_id}"
        raise SmooDLError("DOUYIN_INVALID_LINK", "未找到抖音作品 ID，请使用作品分享链接。", 422)

    async def inspect(self, url: str) -> MediaPost:
        source_id = _source_id(url) if self.supports(url) else None
        if not source_id:
            raise SmooDLError("DOUYIN_INVALID_LINK", "未找到抖音作品 ID。", 422)
        endpoints = (
            # Only this source includes the clips of Live Photos. It has no videos
            # and not every photo post; the share page below has the rest.
            "https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/"
            f"?reflow_source=reflow_page&aweme_ids=%5B{source_id}%5D&request_source=200",
            f"https://www.iesdouyin.com/share/note/{source_id}/",
            # Without the web client's version fields, photo posts may be filtered
            # as `images_base` even when the same session can view them normally.
            "https://www.douyin.com/aweme/v1/web/aweme/detail/"
            "?device_platform=webapp&aid=6383&channel=channel_pc_web"
            f"&version_code=170400&update_version_code=170400&aweme_id={source_id}",
        )
        last_error: SmooDLError | None = None
        async with self._client() as client:
            for endpoint in endpoints:
                try:
                    _, body = await self._fetch(client, endpoint)
                except SmooDLError as error:
                    if error.code not in {"DOUYIN_ACCESS_RESTRICTED", "UPSTREAM_UNREACHABLE"}:
                        raise
                    last_error = error
                    continue
                for data in _page_data(body):
                    if item := _find_post(data, source_id):
                        try:
                            post = _media_post(item, source_id)
                        except SmooDLError as error:
                            if error.code != "DOUYIN_ACCESS_RESTRICTED":
                                raise
                            continue
                        if post.kind == MediaKind.VIDEO:
                            await self._measure(post.assets[0].variants)
                        return post
        if last_error and last_error.code == "UPSTREAM_UNREACHABLE":
            raise last_error
        raise _restricted()

    async def _measure(self, variants: list[MediaVariant]) -> None:
        """Record each rendition's size, which decides between them.

        A quality the post does not have is answered with a smaller video
        instead of an error, so the requested one cannot be taken at its word.
        """

        async def measure(client: httpx.AsyncClient, variant: MediaVariant) -> None:
            url = variant.url
            try:
                for _ in range(4):
                    await validate_public_url(url)
                    async with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as reply:
                        if reply.is_redirect:
                            url = urljoin(url, reply.headers.get("location", ""))
                            continue
                        total = reply.headers.get("content-range", "").rpartition("/")[2]
                        size = int(total) if total.isdigit() else 0
                        if 0 < size <= self._settings.max_download_bytes:
                            variant.file_size = size
                        return
            except (httpx.HTTPError, SmooDLError):
                return

        async with httpx.AsyncClient(
            headers=_HEADERS, timeout=self._settings.extractor_socket_timeout_seconds
        ) as client:
            await asyncio.gather(*(measure(client, variant) for variant in variants))

    async def _fetch(
        self, client: httpx.AsyncClient, url: str, *, stop_at_post: bool = False
    ) -> tuple[str, str]:
        try:
            for _ in range(6):
                if not self.supports(url) or urlparse(url).username is not None:
                    raise SmooDLError("UNSAFE_MEDIA_URL", "抖音链接重定向到了不允许的地址。", 422)
                await validate_public_url(url)
                if stop_at_post and _source_id(url):
                    return url, ""
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise SmooDLError("DOUYIN_INVALID_LINK", "抖音跳转地址为空。", 422)
                        url = urljoin(url, location)
                        continue
                    if response.status_code in {401, 403, 429}:
                        raise _restricted()
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > _MAX_METADATA_BYTES:
                            raise SmooDLError(
                                "DOUYIN_INVALID_RESPONSE", "抖音页面数据超过解析限制。", 502
                            )
                    return url, body.decode("utf-8", errors="replace")
            raise SmooDLError("DOUYIN_INVALID_LINK", "抖音链接跳转次数过多。", 422)
        except httpx.HTTPError as error:
            raise SmooDLError(
                "UPSTREAM_UNREACHABLE", "服务器无法访问抖音，请稍后重试或检查出站网络。", 502, True
            ) from error


def _restricted() -> SmooDLError:
    return SmooDLError(
        "DOUYIN_ACCESS_RESTRICTED",
        "抖音未返回作品数据，可能需要完成平台验证或在服务器配置有效的抖音 Cookie；"
        "也请确认作品仍可公开访问。",
        422,
    )


def _source_id(url: str) -> str | None:
    parsed = urlparse(url)
    match = re.search(r"/(?:share/)?(?:note|video|slides)/(\d{10,25})(?:/|$)", parsed.path)
    if match:
        return match.group(1)
    for key in ("modal_id", "aweme_id"):
        value = parse_qs(parsed.query).get(key, [""])[0]
        if re.fullmatch(r"\d{10,25}", value):
            return value
    return None


class _Scripts(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[str] = []
        self._parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script":
            self._parts = []

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._parts is not None:
            self.scripts.append("".join(self._parts))
            self._parts = None


def _page_data(body: str) -> list[Any]:
    parser = _Scripts()
    parser.feed(body)
    values = []
    for text in [body, *parser.scripts]:
        match = re.search(r"(?:window\.)?_ROUTER_DATA\s*=\s*", text)
        text = text[match.end() :] if match else text.strip()
        # RENDER_DATA encodes its entire JSON document. Ordinary JSON may
        # contain signed URLs: decoding those would corrupt query signatures.
        if text.lower().startswith(("%7b", "%5b", "%22")):
            text = unquote(text)
        try:
            value, _ = json.JSONDecoder().raw_decode(text)
            if isinstance(value, str):
                value = json.loads(value)
            values.append(value)
        except (ValueError, RecursionError):
            continue
    return values


def _find_post(data: Any, source_id: str) -> dict[str, Any] | None:
    pending = [data]
    candidate = None
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if str(value.get("aweme_id", value.get("awemeId", ""))) == source_id:
                if isinstance(value.get("images"), list) and value["images"]:
                    return value
                # filter_detail also contains aweme_id but is not post metadata.
                if "video" in value or "images" in value:
                    candidate = value
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return candidate


def _image_urls(image: dict[str, Any]) -> list[str]:
    """Return the addresses of an image, which Douyin keeps on several hosts."""
    for variant in (image, image.get("display_image"), image.get("origin_image")):
        if not isinstance(variant, dict):
            continue
        urls = variant.get("url_list", variant.get("urlList", []))
        usable = [
            url
            for url in (urls if isinstance(urls, list) else [])
            if isinstance(url, str) and urlparse(url).scheme in {"http", "https"}
        ]
        if usable:
            # The first URL is often a reduced copy of the full-size ones after it.
            full_size = [url for url in usable if "-shrink:" not in url]
            return list(dict.fromkeys(full_size or usable))
    return []


def _jpeg_url(image: dict[str, Any]) -> str | None:
    urls = image.get("url_list")
    for url in urls if isinstance(urls, list) else []:
        if isinstance(url, str) and "-shrink:" not in url:
            parsed = urlparse(url)
            if parsed.scheme == "https" and parsed.path.endswith((".jpeg", ".jpg")):
                return url
    return None


def _dimension(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _video_urls(video: dict[str, Any], *ratios: str) -> list[str]:
    """Return a video in the quality the post links and in the given ones."""
    play = video.get("play_addr")
    urls = play.get("url_list") if isinstance(play, dict) else None
    for url in urls if isinstance(urls, list) else []:
        if not isinstance(url, str) or urlparse(url).scheme not in {"http", "https"}:
            continue
        parsed = urlparse(url)
        # The share page links the player's watermarked rendition; the same
        # endpoint also serves the clean one.
        parsed = parsed._replace(scheme="https", path=parsed.path.replace("/playwm/", "/play/"))
        query = dict(parse_qsl(parsed.query))
        if "ratio" not in query:
            return [parsed.geturl()]
        return [
            parsed._replace(query=urlencode({**query, "ratio": ratio})).geturl()
            for ratio in dict.fromkeys((query["ratio"], *ratios))
        ]
    return []


def _media_post(item: dict[str, Any], source_id: str) -> MediaPost:
    images = item.get("images")
    if isinstance(images, list) and images:
        return _post(item, source_id, MediaKind.IMAGE, _photo_assets(images, source_id))
    video = item.get("video")
    # A photo post whose images were withheld still carries its background music
    # as a "video" without a duration. Let the next endpoint supply the images.
    if (
        isinstance(video, dict)
        and not item.get("images_base")
        and _dimension(video.get("duration"))
        and (urls := _video_urls(video, f"{MAX_VIDEO_RESOLUTION}p"))
    ):
        return _post(item, source_id, MediaKind.VIDEO, [_video_asset(video, urls, source_id)])
    raise _restricted()


def _video_asset(video: dict[str, Any], urls: list[str], source_id: str) -> MediaAsset:
    cover = video.get("cover")
    covers = _image_urls(cover) if isinstance(cover, dict) else []
    return MediaAsset(
        index=1,
        kind=MediaKind.VIDEO,
        title="视频",
        thumbnail_url=covers[0] if covers else None,
        thumbnail_headers=dict(_HEADERS),
        thumbnail_mirrors=covers[1:],
        width=_dimension(video.get("width")),
        height=_dimension(video.get("height")),
        variants=[
            MediaVariant(
                url=url,
                container="mp4",
                mime_type="video/mp4",
                strategy=DownloadStrategy.DIRECT,
                filename_hint=f"douyin-{source_id}.mp4",
                headers=dict(_HEADERS),
            )
            for url in urls
        ],
    )


def _photo_assets(images: list[Any], source_id: str) -> list[MediaAsset]:
    assets = []
    for index, image in enumerate(images, start=1):
        urls = _image_urls(image) if isinstance(image, dict) else []
        if not urls:
            raise SmooDLError(
                "DOUYIN_INCOMPLETE_POST", "抖音返回的图片数据不完整，请稍后重试。", 502, True
            )
        url, *mirrors = urls
        # The post states the size of the reduced copy, not of the full-size image.
        reduced = "-shrink:" in url
        width = _dimension(image.get("width")) if reduced else None
        height = _dimension(image.get("height")) if reduced else None
        match = re.search(r"\.(jpe?g|png|webp|avif)(?:$|[:~])", urlparse(url).path, re.I)
        extension = match.group(1).lower() if match else "jpg"
        variant = MediaVariant(
            url=url,
            container=extension,
            mime_type=f"image/{'jpeg' if extension in {'jpg', 'jpeg'} else extension}",
            width=width,
            height=height,
            strategy=DownloadStrategy.DIRECT,
            filename_hint=f"douyin-{source_id}-{index:02d}.{extension}",
            headers=dict(_HEADERS),
            tool_metadata={"jpeg_url": _jpeg_url(image), "mirror_urls": mirrors},
        )
        assets.append(
            MediaAsset(
                index=index,
                kind=MediaKind.IMAGE,
                title=f"图片 {index}",
                thumbnail_url=url,
                thumbnail_headers=dict(_HEADERS),
                thumbnail_mirrors=mirrors,
                width=width,
                height=height,
                variants=[variant],
                motion=_motion(image.get("video")),
            )
        )
    return assets


def _motion(video: Any) -> MediaVariant | None:
    """Return the clip of a Live Photo, which Douyin attaches to its image."""
    # "default" is the uploaded file itself where Douyin still has it.
    urls = _video_urls(video, "1080p", "default")[::-1] if isinstance(video, dict) else []
    if not urls:
        return None
    key = video["play_addr"].get("uri")
    if len(urls) == 1 and isinstance(key, str) and re.fullmatch(r"\w+", key):
        # The post links one compressed copy; its key also leads to the uploaded clip.
        urls.insert(0, f"https://{_PLAY_HOST}/aweme/v1/play/?video_id={key}&ratio=default")
    return MediaVariant(
        url=urls[0],
        container="mp4",
        mime_type="video/mp4",
        headers=dict(_HEADERS),
        tool_metadata={"fallback_urls": urls[1:]},
    )


def _post(
    item: dict[str, Any], source_id: str, kind: MediaKind, assets: list[MediaAsset]
) -> MediaPost:
    author = item.get("author")
    return MediaPost(
        platform="douyin",
        source_id=source_id,
        kind=kind,
        title=item.get("desc") if isinstance(item.get("desc"), str) else None,
        author=(
            author["nickname"]
            if isinstance(author, dict) and isinstance(author.get("nickname"), str)
            else None
        ),
        assets=assets,
    )
