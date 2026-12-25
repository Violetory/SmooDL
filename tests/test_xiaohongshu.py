import json

import httpx
import pytest

from smoodl.config import Settings
from smoodl.domain import MediaKind, WatermarkState
from smoodl.errors import SmooDLError
from smoodl.extractors.base import ExtractorRejectedError
from smoodl.extractors.xiaohongshu import XiaohongshuExtractor, _note_data

NOTE_ID = "6a993745000000001203fa6d"
URL = f"https://www.xiaohongshu.com/explore/{NOTE_ID}?xsec_token=public-share-token"


def page(kind="normal"):
    note = {
        "noteId": NOTE_ID,
        "title": "undefined in title",
        "type": kind,
        "user": {"nickname": "作者"},
        "imageList": [
            {
                "width": 1080,
                "height": 1440,
                "infoList": [
                    {"imageScene": "WB_PRV", "url": f"https://cdn.example/{i}-small.jpg"},
                    {"imageScene": "WB_DFT", "url": f"http://cdn.example/{i}.jpg?sign=a%2Fb%22c"},
                ],
            }
            for i in range(4)
        ],
    }
    notes = json.dumps({NOTE_ID: {"note": note, "other": None}}, ensure_ascii=False)
    notes = notes.replace('"other": null', '"other": undefined')
    return (
        '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":'
        + notes
        + '},"unrelated":new Map([])}</script>'
    )


@pytest.fixture
def network(monkeypatch):
    responses, requests = {}, []

    def handle(request):
        requests.append(request)
        return responses.get(request.url.path, httpx.Response(200, text=page()))

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(**kw, transport=httpx.MockTransport(handle))
    )

    async def public(url):
        pass

    monkeypatch.setattr("smoodl.extractors.xiaohongshu.validate_public_url", public)
    return responses, requests


@pytest.mark.asyncio
async def test_short_link_photos_preserve_tokens_order_and_signed_urls(network):
    responses, requests = network
    responses["/o/sample"] = httpx.Response(302, headers={"location": URL})
    post = await XiaohongshuExtractor(Settings()).inspect("https://xhslink.cn/o/sample")
    assert str(requests[-1].url) == URL
    assert post.source_id == NOTE_ID and post.title == "undefined in title"
    assert post.kind == MediaKind.IMAGE and len(post.assets) == 4
    assert [a.variants[0].url for a in post.assets] == [
        f"https://cdn.example/{i}.jpg?sign=a%2Fb%22c" for i in range(4)
    ]
    assert all(a.watermark == WatermarkState.UNKNOWN for a in post.assets)
    assert all("Cookie" not in a.variants[0].headers for a in post.assets)


def test_note_selection_does_not_return_recommendations_or_evaluate_javascript():
    assert _note_data(page(), "0" * 24) is None
    assert (
        _note_data('<script>window.__INITIAL_STATE__={"noteDetailMap":runCode()}</script>', NOTE_ID)
        is None
    )


@pytest.mark.asyncio
async def test_video_notes_fall_back_to_video_extractor(network):
    responses, _ = network
    responses[f"/explore/{NOTE_ID}"] = httpx.Response(200, text=page("video"))
    with pytest.raises(ExtractorRejectedError):
        await XiaohongshuExtractor(Settings()).inspect(URL)


@pytest.mark.asyncio
async def test_redirect_to_unrelated_host_rejected_before_sending_cookies(network):
    responses, requests = network
    responses["/o/sample"] = httpx.Response(302, headers={"location": "https://evil.example/"})
    with pytest.raises(SmooDLError) as caught:
        await XiaohongshuExtractor(Settings()).inspect("https://xhslink.cn/o/sample")
    assert caught.value.code == "UNSAFE_MEDIA_URL" and len(requests) == 1


@pytest.mark.asyncio
async def test_platform_cookie_scope_and_zero_expiry(network, tmp_path):
    _, requests = network
    (tmp_path / "xiaohongshu.txt").write_text(
        "# Netscape HTTP Cookie File\n"
        ".xiaohongshu.com\tTRUE\t/\tTRUE\t0\tweb_session\tXHS_SESSION\n"
        ".evil.example\tTRUE\t/\tTRUE\t0\tsecret\tNOT_FOR_XHS\n"
    )
    post = await XiaohongshuExtractor(Settings(platform_cookies_dir=tmp_path)).inspect(URL)
    assert requests[0].headers["cookie"] == "web_session=XHS_SESSION"
    assert "XHS_SESSION" not in post.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code", [(429, "UPSTREAM_RATE_LIMITED"), (461, "PLATFORM_AUTH_REQUIRED")]
)
async def test_platform_access_failures(network, status, code):
    responses, _ = network
    responses[f"/explore/{NOTE_ID}"] = httpx.Response(status)
    with pytest.raises(SmooDLError) as caught:
        await XiaohongshuExtractor(Settings()).inspect(URL)
    assert caught.value.code == code
