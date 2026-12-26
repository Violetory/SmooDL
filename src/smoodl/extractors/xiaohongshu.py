"""Photo and video notes from Xiaohongshu's first-party page metadata."""

import json
import re
from http.cookiejar import LoadError, MozillaCookieJar
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from smoodl.config import Settings
from smoodl.domain import DownloadStrategy, MediaAsset, MediaKind, MediaPost, MediaVariant
from smoodl.errors import SmooDLError
from smoodl.extractors.base import host_matches
from smoodl.services.network import validate_public_url

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36",
    "Referer": "https://www.xiaohongshu.com/",
}
# Share links open for anyone in a phone browser, while the desktop site often asks
# for a login first. Only the share page names the uploaded file of a video.
_SHARE_HEADERS = {
    **_HEADERS,
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
}
_IMAGE_ORIGIN = "sns-img-hw.xhscdn.com"
_VIDEO_ORIGIN = "sns-video-bd.xhscdn.com"
_MAX_METADATA_BYTES = 4 * 1024 * 1024
# Requests from outside mainland China are redirected to rednote.com, which
# serves the same pages under its own domain and login session.
_SITES = ("xiaohongshu.com", "rednote.com")


class XiaohongshuExtractor:
    name = "xiaohongshu"
    priority = 250
    platforms: tuple[str, ...] = ("xiaohongshu",)
    domains: tuple[str, ...] = (*_SITES, "xhslink.cn", "xhslink.com")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def supports(self, url: str) -> bool:
        return urlparse(url).scheme in {"http", "https"} and host_matches(url, self.domains)

    def _share_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            headers=_SHARE_HEADERS,
            follow_redirects=False,
            timeout=self._settings.extractor_socket_timeout_seconds,
        )

    def _client(self) -> httpx.AsyncClient:
        cookies = httpx.Cookies()
        if path := self._settings.cookie_file_for("https://www.xiaohongshu.com/", "yt-dlp"):
            jar = MozillaCookieJar(str(path))
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except (OSError, LoadError) as error:
                raise SmooDLError(
                    "PLATFORM_COOKIE_CONFIG", "服务器无法读取小红书 Cookie 文件，请检查配置。", 503
                ) from error
            for cookie in jar:
                if cookie.expires == 0:
                    cookie.expires = None
                if not cookie.is_expired() and any(
                    cookie.domain.lstrip(".") == site or cookie.domain.endswith(f".{site}")
                    for site in _SITES
                ):
                    cookies.jar.set_cookie(cookie)
        return httpx.AsyncClient(
            cookies=cookies,
            headers=_HEADERS,
            follow_redirects=False,
            timeout=self._settings.extractor_socket_timeout_seconds,
        )

    async def normalize_url(self, url: str) -> str:
        # Keep xsec_token and other first-party query fields intact.
        return url.strip()

    async def inspect(self, url: str) -> MediaPost:
        try:
            async with self._share_client() as client:
                source_id, note = await self._note(client, url)
        except SmooDLError as error:
            if error.code not in {"PLATFORM_AUTH_REQUIRED", "POST_UNAVAILABLE"}:
                raise
            async with self._client() as client:
                source_id, note = await self._note(client, url)
        if note.get("type") == "video":
            return _video_post(note, source_id)
        return _photo_post(note, source_id)

    async def _note(self, client: httpx.AsyncClient, url: str) -> tuple[str, dict[str, Any]]:
        resolved, body = await self._fetch(client, url)
        match = re.search(
            r"/(?:explore|discovery/item)/([a-f0-9]{24})(?:/|$)", urlparse(resolved).path
        )
        if not match:
            raise _restricted()
        source_id = match[1]
        note = _note_data(body, source_id)
        if not note:
            raise _restricted()
        return source_id, note

    async def _fetch(self, client: httpx.AsyncClient, url: str) -> tuple[str, str]:
        try:
            for _ in range(6):
                if not self.supports(url) or urlparse(url).username is not None:
                    raise SmooDLError("UNSAFE_MEDIA_URL", "小红书链接跳转到了不允许的地址。", 422)
                await validate_public_url(url)
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise _restricted()
                        url = urljoin(url, location)
                        if self.supports(url):
                            _reject_gate(url)
                        continue
                    if response.status_code == 429:
                        raise SmooDLError(
                            "UPSTREAM_RATE_LIMITED",
                            "小红书暂时限制了服务器请求，请稍后重试。",
                            429,
                            True,
                        )
                    if response.status_code in {401, 403, 461, 471}:
                        raise _restricted()
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > _MAX_METADATA_BYTES:
                            raise SmooDLError(
                                "XIAOHONGSHU_INVALID_RESPONSE", "小红书页面数据超过解析限制。", 502
                            )
                    return url, body.decode("utf-8", errors="replace")
            raise SmooDLError("XIAOHONGSHU_INVALID_LINK", "小红书链接跳转次数过多。", 422)
        except httpx.HTTPError as error:
            raise SmooDLError(
                "UPSTREAM_UNREACHABLE", "服务器无法访问小红书，请稍后重试。", 502, True
            ) from error


def _reject_gate(url: str) -> None:
    """Report the login and not-found pages a note request can be redirected to."""
    parsed = urlparse(url)
    site = "rednote.com" if host_matches(url, ("rednote.com",)) else "xiaohongshu.com"
    if re.match(r"/login(?:/|$)", parsed.path):
        raise SmooDLError(
            "PLATFORM_AUTH_REQUIRED",
            f"小红书要求登录后才能查看，请在服务器配置有效的 {site} 登录 Cookie；"
            "也请确认分享链接未过期。",
            422,
        )
    if re.match(r"/404(?:/|$)", parsed.path):
        raise SmooDLError(
            "POST_UNAVAILABLE",
            f"{site} 提示笔记无法访问：可能已删除、链接已过期，或不对服务器所在地区开放。"
            "请重新复制分享链接后再试。",
            422,
        )


def _restricted() -> SmooDLError:
    return SmooDLError(
        "PLATFORM_AUTH_REQUIRED",
        "小红书未返回笔记数据，请确认笔记可访问，并更新服务器的小红书登录 Cookie。",
        422,
    )


def _note_data(body: str, source_id: str) -> dict[str, Any] | None:
    script = re.search(r"window\.__INITIAL_STATE__\s*=\s*(.*?)</script>", body, re.S)
    if not script:
        return None
    # Other state fields can contain JavaScript such as new Map(). Decode only
    # the note itself; never execute page JavaScript. Preserve quoted string values.
    raw = re.sub(
        r'"(?:\\.|[^"\\])*"|\bundefined\b',
        lambda token: "null" if token[0] == "undefined" else token[0],
        script[1],
    )
    # The desktop page maps note IDs to entries. The share page nests the note in
    # an outer object that is also called noteData.
    for match in re.finditer(r'"(noteDetailMap|noteData)"\s*:\s*', raw):
        try:
            value, _ = json.JSONDecoder().raw_decode(raw, match.end())
        except (ValueError, RecursionError):
            continue
        if match[1] == "noteDetailMap" and isinstance(value, dict):
            entry = value.get(source_id)
            value = entry.get("note") if isinstance(entry, dict) else None
        if isinstance(value, dict) and value.get("noteId") == source_id:
            return value
    return None


def _post(
    note: dict[str, Any], source_id: str, kind: MediaKind, assets: list[MediaAsset]
) -> MediaPost:
    user = note.get("user")
    return MediaPost(
        platform="xiaohongshu",
        source_id=source_id,
        kind=kind,
        title=note.get("title") or note.get("desc"),
        author=user.get("nickname") if isinstance(user, dict) else None,
        assets=assets,
    )


def _photo_post(note: dict[str, Any], source_id: str) -> MediaPost:
    images = note.get("imageList")
    if not isinstance(images, list) or not images:
        raise _restricted()
    assets = []
    for index, image in enumerate(images, 1):
        if not isinstance(image, dict) or not (media_url := _image_url(image)):
            raise SmooDLError(
                "XIAOHONGSHU_INCOMPLETE_POST",
                "小红书返回的图片数据不完整，请稍后重试。",
                502,
                True,
            )
        width, height = _dimension(image.get("width")), _dimension(image.get("height"))
        original = _original_image_url(media_url)
        variant = MediaVariant(
            url=original or media_url,
            container="jpg",
            mime_type="image/jpeg",
            width=width,
            height=height,
            strategy=DownloadStrategy.DIRECT,
            headers=dict(_HEADERS),
            filename_hint=f"xiaohongshu-{source_id}-{index:02d}.jpg",
            tool_metadata={
                "fallback_urls": [media_url] if original else [],
                "jpeg_url": f"{original}?imageView2/format/jpeg" if original else None,
            },
        )
        assets.append(
            MediaAsset(
                index=index,
                kind=MediaKind.IMAGE,
                title=f"图片 {index}",
                thumbnail_url=media_url,
                thumbnail_headers=dict(_HEADERS),
                width=width,
                height=height,
                variants=[variant],
                motion=_motion(image.get("stream")),
            )
        )
    return _post(note, source_id, MediaKind.IMAGE, assets)


def _motion(streams: Any) -> MediaVariant | None:
    """Return the clip of a Live Photo in a codec that iOS can play."""
    candidates = []
    for codec in ("h265", "h264"):
        renditions = streams.get(codec) if isinstance(streams, dict) else None
        for item in renditions if isinstance(renditions, list) else []:
            if not isinstance(item, dict):
                continue
            backups = item.get("backupUrls")
            urls = [item.get("masterUrl"), *(backups if isinstance(backups, list) else [])]
            usable = [url for value in urls if (url := _https_url(value))]
            if usable:
                candidates.append(
                    MediaVariant(
                        url=usable[0],
                        container="mp4",
                        mime_type="video/mp4",
                        width=_dimension(item.get("width")),
                        height=_dimension(item.get("height")),
                        video_codec=codec,
                        headers=dict(_HEADERS),
                        tool_metadata={"fallback_urls": usable[1:]},
                    )
                )
    return max(candidates, key=lambda v: (v.width or 0) * (v.height or 0), default=None)


def _video_post(note: dict[str, Any], source_id: str) -> MediaPost:
    video = note.get("video")
    media = video.get("media") if isinstance(video, dict) else None
    streams = media.get("stream") if isinstance(media, dict) else None
    variants = []
    # iOS Photos cannot import the AV1 and H.266 copies some notes also offer.
    for codec in ("h264", "h265"):
        for stream in (streams.get(codec) if isinstance(streams, dict) else None) or []:
            if not isinstance(stream, dict) or not (url := _https_url(stream.get("masterUrl"))):
                continue
            variants.append(
                MediaVariant(
                    url=url,
                    container="mp4",
                    mime_type="video/mp4",
                    width=_dimension(stream.get("width")),
                    height=_dimension(stream.get("height")),
                    fps=_dimension(stream.get("fps")),
                    bitrate=_dimension(stream.get("avgBitrate")),
                    file_size=_dimension(stream.get("size")),
                    video_codec=codec,
                    strategy=DownloadStrategy.DIRECT,
                    headers=dict(_HEADERS),
                    filename_hint=f"xiaohongshu-{source_id}.mp4",
                )
            )
    if not variants:
        raise SmooDLError(
            "XIAOHONGSHU_INCOMPLETE_POST", "小红书未返回可下载的视频地址，请稍后重试。", 502, True
        )
    consumer = video.get("consumer") if isinstance(video, dict) else None
    key = consumer.get("originVideoKey") if isinstance(consumer, dict) else None
    if isinstance(key, str) and re.fullmatch(r"[\w./-]+", key):
        # The uploaded file. It is often the only one in 1080p, and is passed over
        # when it is larger than that or its size is not stated.
        variants.sort(key=lambda v: ((v.width or 0) * (v.height or 0), v.bitrate or 0))
        width, height = _original_size(video)
        variants.append(
            MediaVariant(
                url=f"https://{_VIDEO_ORIGIN}/{key}",
                container="mp4",
                mime_type="video/mp4",
                width=width,
                height=height,
                strategy=DownloadStrategy.DIRECT,
                headers=dict(_HEADERS),
                filename_hint=f"xiaohongshu-{source_id}.mp4",
                tool_metadata={"fallback_urls": [v.url for v in reversed(variants)]},
            )
        )
    covers = note.get("imageList")
    cover = covers[0] if isinstance(covers, list) and covers else None
    asset = MediaAsset(
        index=1,
        kind=MediaKind.VIDEO,
        title=note.get("title") or None,
        thumbnail_url=_image_url(cover) if isinstance(cover, dict) else None,
        thumbnail_headers=dict(_HEADERS),
        variants=variants,
    )
    return _post(note, source_id, MediaKind.VIDEO, [asset])


def _original_size(video: Any) -> tuple[int | None, int | None]:
    """Read the size of the uploaded file from the JSON text nested in the note."""
    try:
        size = json.loads(video["mediaV2"])["video"]
        return _dimension(size.get("width")), _dimension(size.get("height"))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None, None


def _image_url(image: dict[str, Any]) -> str | None:
    variants = image.get("infoList")
    candidates = [image.get("urlDefault")]
    if isinstance(variants, list):
        candidates = [
            v.get("url")
            for v in variants
            if isinstance(v, dict) and v.get("imageScene") in {"WB_DFT", "H5_DTL"}
        ] + candidates
    candidates.extend((image.get("url"), image.get("urlPre")))
    return next((url for item in candidates if (url := _https_url(item))), None)


def _original_image_url(url: str) -> str | None:
    """Address the uploaded photo that a signed, scaled-down copy was made from."""
    match = re.fullmatch(r"/\d+/[0-9a-f]{32}/([\w/-]+)(?:!.*)?", urlparse(url).path)
    return f"https://{_IMAGE_ORIGIN}/{match[1]}" if match else None


def _https_url(url: Any) -> str | None:
    if not isinstance(url, str) or urlparse(url).scheme not in {"https", "http"}:
        return None
    # The official SSR still advertises HTTP CDN URLs. Use encrypted transport
    # without rewriting signed paths or media transformations.
    return "https:" + url[5:] if url.startswith("http:") else url


def _dimension(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
