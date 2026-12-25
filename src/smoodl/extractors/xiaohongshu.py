"""Photo notes from Xiaohongshu's first-party page metadata."""

import json
import re
from http.cookiejar import LoadError, MozillaCookieJar
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from smoodl.config import Settings
from smoodl.domain import DownloadStrategy, MediaAsset, MediaKind, MediaPost, MediaVariant
from smoodl.errors import SmooDLError
from smoodl.extractors.base import ExtractorRejectedError, host_matches
from smoodl.services.network import validate_public_url

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36",
    "Referer": "https://www.xiaohongshu.com/",
}
_MAX_METADATA_BYTES = 4 * 1024 * 1024


class XiaohongshuExtractor:
    name = "xiaohongshu-photo"
    priority = 250
    platforms = ("xiaohongshu",)
    domains = ("xiaohongshu.com", "xhslink.cn", "xhslink.com")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def supports(self, url: str) -> bool:
        return urlparse(url).scheme in {"http", "https"} and host_matches(url, self.domains)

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
                if not cookie.is_expired() and (
                    cookie.domain.lstrip(".") == "xiaohongshu.com"
                    or cookie.domain.endswith(".xiaohongshu.com")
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
        async with self._client() as client:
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
        if note.get("type") == "video":
            raise ExtractorRejectedError("Video notes use the video extractor")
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
            variant = MediaVariant(
                url=media_url,
                container="jpg",
                mime_type="image/jpeg",
                width=width,
                height=height,
                strategy=DownloadStrategy.DIRECT,
                headers=dict(_HEADERS),
                filename_hint=f"xiaohongshu-{source_id}-{index:02d}.jpg",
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
                )
            )
        user = note.get("user")
        return MediaPost(
            platform="xiaohongshu",
            source_id=source_id,
            kind=MediaKind.IMAGE,
            title=note.get("title") or note.get("desc"),
            author=user.get("nickname") if isinstance(user, dict) else None,
            assets=assets,
        )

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
    match = re.search(r'"noteDetailMap"\s*:\s*', script[1])
    if not match:
        return None
    # Other state fields can contain JavaScript such as new Map(). Decode only
    # the note map; never execute page JavaScript. Preserve quoted string values.
    raw = re.sub(
        r'"(?:\\.|[^"\\])*"|\bundefined\b',
        lambda token: "null" if token[0] == "undefined" else token[0],
        script[1][match.end() :],
    )
    try:
        notes, _ = json.JSONDecoder().raw_decode(raw)
        entry = notes.get(source_id) if isinstance(notes, dict) else None
        note = entry.get("note") if isinstance(entry, dict) else None
        if isinstance(note, dict) and note.get("noteId") == source_id:
            return note
    except (ValueError, RecursionError):
        pass
    return None


def _image_url(image: dict[str, Any]) -> str | None:
    variants = image.get("infoList")
    candidates = [image.get("urlDefault")]
    if isinstance(variants, list):
        candidates = [
            v.get("url")
            for v in variants
            if isinstance(v, dict) and v.get("imageScene") == "WB_DFT"
        ] + candidates
    candidates.extend((image.get("url"), image.get("urlPre")))
    for url in candidates:
        if isinstance(url, str) and urlparse(url).scheme in {"https", "http"}:
            # The official SSR still advertises HTTP CDN URLs. Use encrypted
            # transport without rewriting signed paths or image transformations.
            return "https:" + url[5:] if url.startswith("http:") else url
    return None


def _dimension(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
