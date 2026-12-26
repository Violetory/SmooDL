# SmooDL

A smooth, extensible, API-first service for downloading the highest-quality images and videos from URLs across platforms.

SmooDL exposes a small action-oriented HTTP API for Shortcuts today and Web or CLI clients later. It delegates platform extraction to replaceable adapters, keeps media selection independent from extraction, and avoids transcoding by default.

## Current status

The repository contains the first server MVP:

- action-oriented RPC endpoints such as `POST /job/create`;
- asynchronous inspection and materialization jobs;
- YouTube and generic video extraction through `yt-dlp`;
- image collection extraction through `gallery-dl`;
- native Douyin and Xiaohongshu adapters for photo and video posts, with optional private cookies;
- direct image downloading without re-encoding;
- local artifact storage, signed downloads, Range support, and SSE progress;
- a signed, source-controlled Apple Shortcut workflow under `shortcuts/`;
- extension points for extractors, selectors, stores, and storage backends.

See [the development plan](docs/development-plan.md) for the complete architecture and roadmap.

## Quick start

Prerequisites:

- Python 3.12+
- FFmpeg and ffprobe
- Deno 2.3+ for current YouTube extraction
- `yt-dlp` and `yt-dlp-ejs`
- `gallery-dl` for image-oriented platforms

Install the development environment with `uv`:

```bash
uv sync --extra media --group dev
```

Start the server:

```bash
uv run uvicorn smoodl.main:app --reload
```

Create a job:

```bash
curl -X POST http://127.0.0.1:8000/job/create \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/VIDEO_ID"}'
```

Runtime data is written to `.data/` by default and is ignored by Git.

## VPS deployment

`Dockerfile` and `compose.yaml` package the API and its in-process worker with
FFmpeg, Deno, yt-dlp and gallery-dl. Downloads use a persistent Docker volume.
See [the VPS deployment guide](docs/vps-deployment.md) for configuration,
optional Caddy HTTPS, and integration with the existing Nginx Proxy Manager.

## Apple Shortcut

The Shortcut is compiled from source, with the production HTTPS endpoint embedded at release time. Install it from [smoodl.violetcho.com/install](https://smoodl.violetcho.com/install) and enter your API Key in the import setup field; the server URL is already configured. The shared template contains no credential.

```bash
shortcuts/build.sh https://download.example.com
```

See [the Shortcut documentation](shortcuts/README.md) for behavior, build requirements, and release guidance.

## Configuration

Environment variables use the `SMOODL_` prefix:

```text
SMOODL_DATA_DIR=.data
SMOODL_PUBLIC_BASE_URL=http://127.0.0.1:8000
SMOODL_SIGNING_SECRET=replace-this-in-production
SMOODL_API_KEY=
SMOODL_JOB_TIMEOUT_SECONDS=300
SMOODL_DOWNLOAD_TOKEN_TTL_SECONDS=3600
SMOODL_MAX_DOWNLOAD_BYTES=2147483648
SMOODL_YT_DLP_COOKIES_FILE=
SMOODL_GALLERYDL_COOKIES_FILE=
SMOODL_DOUYIN_COOKIES_FILE=
```

The in-memory job store is intended for the first local MVP. The documented production path replaces it with PostgreSQL/Redis without changing the public API or domain contracts. The VPS keeps API authentication enabled. An optional `SMOODL_SHORTCUT_API_KEY` gives the Shortcut a separately revocable credential alongside `SMOODL_API_KEY`. Users enter their key during import; the shared template must not embed a reusable secret.

### Supported media

| Platform | Media | Adapter |
|---|---|---|
| YouTube | videos, Shorts | `yt-dlp` |
| X | photos, videos, GIFs, mixed posts | `gallery-dl`, then `yt-dlp` |
| Instagram | Reels and videos | `yt-dlp`, then `gallery-dl` |
| Instagram | photos, mixed posts (saved login required) | `gallery-dl`, then `yt-dlp` |
| TikTok | videos | `yt-dlp`, then `gallery-dl` |
| TikTok | photo posts, without their music | `gallery-dl`, then `yt-dlp` |
| Pinterest | images, videos, idea pins | `gallery-dl` |
| Douyin | photo posts, Live Photos, videos | native |
| Xiaohongshu | photo notes, Live Photos, video notes | native |

Live Photos are a shared capability: an extractor that finds a photo's clip sets
`MediaAsset.motion`, and the download step pairs the two. A client asks for them with
`"live_photos": true` in `POST /job/create` and receives a `.pvt.zip` artifact whose
`save_target` is `live_photo`. Without that flag, or when the clip cannot be
downloaded, it receives the still photo. gallery-dl reports no such
clips for the other platforms. The Shortcut asks for still photos: Apple's **Save to
Photo Album** action takes only pictures and videos, and stops on a `.pvt` package.

Photos, including Live Photos, are downloaded in the largest size a platform offers.
Videos stop at 1080p, counted on the shorter side (`MAX_VIDEO_RESOLUTION`). A platform
may offer less: Instagram's H.264 versions, the ones iOS Photos can import, are often
720p.

`yt-dlp` reads only the videos of a post, so `gallery-dl` goes first wherever a
post can also contain photos.

A post with a single photo or video downloads at once. A post with more than one
waits in `awaiting_selection` until `/job/materialize` names the chosen ones. Up to ten
of them are then downloaded at the same time, two for videos that need `yt-dlp`.

A finished job also has a `bundle_url`: one ZIP with all of its files, in order, so a
client needs a single download. It answers 404 for a job with one file, when a file cannot
be saved to Photos, or when they total more than 200 MB; a client then uses the
`download_url` that each file keeps.

`/job/create`, `/job/get` and `/job/materialize` answer as soon as the job has a result
or needs a selection, and after `SMOODL_JOB_WAIT_SECONDS` (25) at the latest. A client
polls `/job/get` only when the job is still running by then. `/job/get` also reports
every failure that happens after a job was accepted.

### Xiaohongshu notes

The `xiaohongshu` adapter accepts `xhslink.com`, `xhslink.cn`, `xiaohongshu.com`
and `rednote.com` links. Requests from outside mainland China are redirected to
`rednote.com`, which has its own login session.

The adapter reads the public share page that phones open, so share links need no
cookies. The desktop page is the fallback. Photos are downloaded as the uploaded
files, often HEIC. The platform's own video copies are usually 720p, so a video
uploaded in 1080p is downloaded as the uploaded file, often HEVC; one uploaded in a
larger size is downloaded as the largest copy up to 1080p. A compressed copy also
replaces an original that is missing or exceeds `SMOODL_MAX_DOWNLOAD_BYTES`.
Optional cookies go in `xiaohongshu.txt` in
`SMOODL_PLATFORM_COOKIES_DIR`; the file can hold those of both sites, and each site
receives only its own. If neither page returns the note, a login page is reported
as `PLATFORM_AUTH_REQUIRED` and a not-found page as `POST_UNAVAILABLE`.

### Douyin posts

The `douyin` adapter accepts `v.douyin.com` share links and Douyin `/note/`,
`/video/`, `/share/note/`, `/share/slides/` and `modal_id` links. It reads
first-party page metadata or the web detail endpoint. Photo posts preserve image
order. Videos download in Douyin's 1080p rendition, or the largest one below it.
Watermark status remains unknown.

Douyin may return an empty response or require verification, including for
public posts. These cases fail with `DOUYIN_ACCESS_RESTRICTED`, rather than
waiting indefinitely. An optional Netscape-format cookie file is configured
with `SMOODL_DOUYIN_COOKIES_FILE`. Cookies are scoped to Douyin metadata requests
and are never included in API responses or image CDN requests. Cookies may
expire or remain unusable from a different server IP; they do not guarantee access.
