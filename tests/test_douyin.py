import base64
import json
from urllib.parse import quote

import httpx
import pytest

from smoodl.config import Settings
from smoodl.container import AppContainer
from smoodl.domain import JobStatus, WatermarkState
from smoodl.errors import SmooDLError
from smoodl.extractors.douyin import DouyinExtractor
from smoodl.main import create_app
from smoodl.services.process import CommandResult, CommandRunner

SOURCE_ID = "7685429510683461787"
POST_URL = f"https://www.douyin.com/note/{SOURCE_ID}"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jGSkAAAAASUVORK5CYII="
)


def photo_data(count: int = 14) -> dict:
    return {
        "aweme_id": SOURCE_ID,
        "desc": "一起去札幌吗？",
        "author": {"nickname": "测试作者"},
        "images": [
            {"url_list": [f"https://cdn.example/{i}.png"], "width": 1080, "height": 1440}
            for i in range(1, count + 1)
        ],
    }


@pytest.fixture
def network(monkeypatch):
    requests = []
    responses = {}

    def handle(request):
        requests.append(request)
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})
        key = request.url.path
        return responses.get(key, httpx.Response(200, text=""))

    original_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handle))
        return original_client(*args, **kwargs)

    async def public(url):
        if httpx.URL(url).host == "127.0.0.1":
            raise SmooDLError("UNSAFE_MEDIA_URL", "private address", 422)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr("smoodl.extractors.douyin.validate_public_url", public)
    monkeypatch.setattr("smoodl.services.materializer.validate_public_url", public)
    return responses, requests


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["router", "string_router", "render", "json"])
async def test_photo_metadata_preserves_order_and_ignores_other_posts(network, encoding):
    responses, requests = network
    other = {**photo_data(2), "aweme_id": "1111111111111111111"}
    data = {"loaderData": {"post": photo_data(), "recommendations": [other]}}
    encoded = json.dumps(data, ensure_ascii=False)
    bodies = {
        "router": f"<script>window._ROUTER_DATA = {encoded};</script>",
        "string_router": f"<script>window._ROUTER_DATA = {json.dumps(encoded)};</script>",
        "render": f'<script id="RENDER_DATA">{quote(encoded)}</script>',
        "json": encoded,
    }
    responses[f"/share/note/{SOURCE_ID}/"] = httpx.Response(200, text=bodies[encoding])
    post = await DouyinExtractor(Settings()).inspect(POST_URL)
    assert post.source_id == SOURCE_ID
    assert post.title == "一起去札幌吗？"
    assert post.author == "测试作者"
    assert len(post.assets) == 14
    assert [a.variants[0].url for a in post.assets] == [
        f"https://cdn.example/{i}.png" for i in range(1, 15)
    ]
    assert all(a.watermark == WatermarkState.UNKNOWN for a in post.assets)
    assert post.assets[0].variants[0].filename_hint.endswith("-01.png")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_short_link_and_detail_fallback(network):
    responses, _ = network
    responses["/short/"] = httpx.Response(
        302, headers={"Location": f"https://www.iesdouyin.com/share/note/{SOURCE_ID}/?track=1"}
    )
    responses["/aweme/v1/web/aweme/detail/"] = httpx.Response(
        200, json={"aweme_detail": photo_data()}
    )
    extractor = DouyinExtractor(Settings())
    url = await extractor.normalize_url("https://v.douyin.com/short/")
    assert url == POST_URL
    assert len((await extractor.inspect(url)).assets) == 14
    assert await extractor.normalize_url(f"https://www.douyin.com/?modal_id={SOURCE_ID}") == url


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["https://evil.example/a", "http://127.0.0.1/a"])
async def test_redirect_cannot_contact_untrusted_host(network, target):
    responses, requests = network
    responses["/short/"] = httpx.Response(302, headers={"Location": target})
    with pytest.raises(SmooDLError, match="不允许") as caught:
        await DouyinExtractor(Settings()).normalize_url("https://v.douyin.com/short/")
    assert caught.value.code == "UNSAFE_MEDIA_URL"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_private_dns_result_is_rejected(network, monkeypatch):
    async def reject(_url):
        raise SmooDLError("UNSAFE_MEDIA_URL", "private address", 422)

    monkeypatch.setattr("smoodl.extractors.douyin.validate_public_url", reject)
    with pytest.raises(SmooDLError) as caught:
        await DouyinExtractor(Settings()).inspect(POST_URL)
    assert caught.value.code == "UNSAFE_MEDIA_URL"
    assert not network[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 403, 429])
async def test_restricted_or_empty_response_fails_clearly(network, status):
    responses, _ = network
    responses["/aweme/v1/web/aweme/detail/"] = httpx.Response(status, text="")
    with pytest.raises(SmooDLError) as caught:
        await DouyinExtractor(Settings()).inspect(POST_URL)
    assert caught.value.code == "DOUYIN_ACCESS_RESTRICTED"
    assert "Cookie" in caught.value.message


@pytest.mark.asyncio
async def test_incomplete_gallery_is_not_silently_truncated(network):
    data = photo_data(2)
    data["images"][1] = {"url_list": []}
    network[0][f"/share/note/{SOURCE_ID}/"] = httpx.Response(200, json=data)
    with pytest.raises(SmooDLError) as caught:
        await DouyinExtractor(Settings()).inspect(POST_URL)
    assert caught.value.code == "DOUYIN_INCOMPLETE_POST"


@pytest.mark.asyncio
async def test_cookie_file_scoping_and_metadata_do_not_expose_credentials(network, tmp_path):
    cookie_file = tmp_path / "cookies.txt"
    cookie_file.write_text(
        "# Netscape HTTP Cookie File\n"
        ".douyin.com\tTRUE\t/\tTRUE\t0\tsession\tprivate-test-value\n"
        ".example.com\tTRUE\t/\tTRUE\t0\tother\tunrelated-value\n"
    )
    network[0]["/aweme/v1/web/aweme/detail/"] = httpx.Response(
        200, json={"aweme_detail": photo_data(1)}
    )
    extractor = DouyinExtractor(Settings(douyin_cookies_file=cookie_file))
    post = await extractor.inspect(POST_URL)
    assert "cookie" not in network[1][0].headers  # iesdouyin is a different cookie domain
    assert network[1][1].headers["cookie"] == "session=private-test-value"
    assert "private-test-value" not in post.model_dump_json()
    assert "Cookie" not in post.assets[0].variants[0].headers


@pytest.mark.asyncio
async def test_gallery_api_selects_and_downloads_only_chosen_images(network, tmp_path, monkeypatch):
    network[0][f"/share/note/{SOURCE_ID}/"] = httpx.Response(200, json=photo_data())
    settings = Settings(
        data_dir=tmp_path,
        public_base_url="http://test",
        signing_secret="test",
        api_key=None,
        shortcut_api_key=None,
        douyin_cookies_file=None,
    )
    container = AppContainer.build(settings)

    # Isolate the optional ffprobe subprocess; exercise real HTTP download and artifact storage.
    async def probe(*args, **kwargs):
        return CommandResult(stdout="{}", stderr="")

    monkeypatch.setattr(CommandRunner, "run", probe)
    from test_api import wait_for_status

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container)), base_url="http://test"
    ) as client:
        created = await client.post("/job/create", json={"url": POST_URL})
        assert created.status_code == 202
        job_id = created.json()["id"]
        inspected = await wait_for_status(client, job_id, "awaiting_selection")
        assert len(inspected["assets"]) == 14
        chosen = [inspected["assets"][i]["id"] for i in (0, 13)]
        started = await client.post(
            "/job/materialize", json={"job_id": job_id, "asset_ids": chosen}
        )
        assert started.status_code == 202
        completed = await wait_for_status(client, job_id, "completed")
        assert len(completed["artifacts"]) == 2
        for artifact in completed["artifacts"]:
            authorized = await client.post("/file/authorize", json={"artifact_id": artifact["id"]})
            downloaded = await client.get(authorized.json()["download_url"])
            assert downloaded.content == PNG
        saved = await container.jobs.get(job_id)
        assert saved.status == JobStatus.COMPLETED
        assert [a.filename for a in saved.artifacts] == [
            f"douyin-{SOURCE_ID}-01.png",
            f"douyin-{SOURCE_ID}-14.png",
        ]
        assert all(a.save_target == "photos" for a in saved.artifacts)
        assert [r.url.path for r in network[1] if r.url.host == "cdn.example"] == [
            "/1.png",
            "/14.png",
        ]
    await container.jobs.shutdown()


@pytest.mark.asyncio
async def test_filtered_response_is_not_mistaken_for_a_video(network):
    network[0]["/aweme/v1/web/aweme/detail/"] = httpx.Response(
        200,
        json={
            "aweme_detail": None,
            "filter_detail": {"aweme_id": SOURCE_ID, "filter_reason": "images_base"},
            "status_code": 0,
        },
    )
    with pytest.raises(SmooDLError) as caught:
        await DouyinExtractor(Settings()).inspect(POST_URL)
    assert caught.value.code == "DOUYIN_ACCESS_RESTRICTED"


@pytest.mark.asyncio
async def test_incomplete_ssr_falls_back_to_photo_capable_web_api(network):
    responses, requests = network
    responses[f"/share/note/{SOURCE_ID}/"] = httpx.Response(
        200, json={"aweme_id": SOURCE_ID, "images": None}
    )
    responses["/aweme/v1/web/aweme/detail/"] = httpx.Response(
        200, json={"aweme_detail": photo_data()}
    )
    post = await DouyinExtractor(Settings()).inspect(POST_URL)
    assert len(post.assets) == 14
    assert requests[-1].url.params["aweme_id"] == SOURCE_ID
    assert requests[-1].url.params["aid"] == "6383"
    assert requests[-1].url.params["version_code"] == "170400"
    assert requests[-1].url.params["update_version_code"] == "170400"


@pytest.mark.asyncio
async def test_oversized_metadata_fails_with_a_bounded_error(network):
    network[0][f"/share/note/{SOURCE_ID}/"] = httpx.Response(200, content=b"x" * (4 * 1024**2 + 1))
    with pytest.raises(SmooDLError) as caught:
        await DouyinExtractor(Settings()).inspect(POST_URL)
    assert caught.value.code == "DOUYIN_INVALID_RESPONSE"


@pytest.mark.asyncio
@pytest.mark.parametrize("encoded", [False, True])
async def test_signed_image_url_encoding_is_preserved(network, encoded):
    data = photo_data(1)
    url = "https://cdn.example/photo.webp?signature=a%2Bb%2Fc%3D"
    data["images"][0]["url_list"] = [url]
    body = json.dumps(data)
    if encoded:
        body = '<script id="RENDER_DATA">' + quote(body) + "</script>"
    network[0][f"/share/note/{SOURCE_ID}/"] = httpx.Response(200, text=body)
    post = await DouyinExtractor(Settings()).inspect(POST_URL)
    assert post.assets[0].variants[0].url == url
