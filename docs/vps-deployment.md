# VPS deployment with Docker Compose

The image contains Python 3.12, FFmpeg/ffprobe, Deno, yt-dlp, gallery-dl and
the SmooDL API. The asynchronous job worker currently runs inside the API process.
Run one replica with one Uvicorn worker until the in-memory job store is replaced
with shared storage.

## Configuration

Copy `deploy/compose.env.example` to `.env`. Set `SMOODL_SIGNING_SECRET` and
`SMOODL_API_KEY` to separate random values, for example using
`openssl rand -hex 32`. Keep `.env` private (`chmod 600 .env`). Set
`SMOODL_PUBLIC_BASE_URL` to the externally reachable HTTPS URL.

The Compose service publishes port 8082 on the VPS loopback interface. Public
requests enter through the reverse proxy on ports 80/443. There is no need to
open 8082 to the Internet. The `downloads` named volume is mounted at `/data`
and holds artifacts, working files and Deno cache. The container runs as UID
10001, and a new named volume inherits the image's directory ownership.

## New VPS: Caddy

Point the domain's A record at the VPS IP, allow TCP 80 and 443, then run:

```sh
docker compose --profile https up -d --build
docker compose ps
```

Caddy obtains and renews a public HTTPS certificate. Its certificate and state
directories also use named volumes. Use this profile only when ports 80/443
are available. If a DNS proxy is enabled, use an end-to-end HTTPS mode.

## VPS with an existing host Nginx and SNI routing

The Taiwan deployment uses the existing host Nginx. Start only the API service:

```sh
cd /opt/smoodl
sudo docker compose up -d --build --wait
```

Install `deploy/nginx-host.conf` as `/etc/nginx/smoodl.conf` and include it
inside the existing `http` block. This configuration terminates HTTPS on
`127.0.0.1:8446` and forwards requests to `127.0.0.1:8082`. In the existing
port-443 stream router, add this entry to its SNI map:

```nginx
smoodl.violetcho.tech 127.0.0.1:8446;
```

Keep the other map entries and default route. Place the matching Origin
certificate and private key in `/etc/nginx/smoodl-tls/`, readable only by root.
These credentials must be provisioned separately, never committed to Git.
Validate with `sudo nginx -t`, then `sudo systemctl reload nginx`.

Keep the Cloudflare A record proxied. Verify health, authentication, `/install`,
and the existing sites before removing the old deployment. Preserve the API
keys and signing secret during migration. The Shortcut installation URL and
API endpoint remain unchanged. Do not enable the Caddy profile on this host.

## VPS with an existing Nginx Proxy Manager

Use your VPS IP and a deployment directory such as `/opt/smoodl`.

The existing Nginx Proxy Manager container owns ports 80/443. Join its existing
`npm_default` network rather than start Caddy:

```sh
cd /opt/smoodl
docker compose -f compose.yaml -f deploy/compose.npm.yaml up -d --build
```

For this VPS, `deploy/nginx-smoodl.conf` uses the existing wildcard Cloudflare
Origin certificate at `/data/custom_ssl/npm-15/`. Install it on the host at
`/opt/npm/data/nginx/custom/smoodl.conf`, and include it once from
`/opt/npm/data/nginx/custom/http.conf`:

```nginx
include /data/nginx/custom/smoodl.conf;
```

Validate and reload without restarting the existing websites:

```sh
docker exec npm-app-1 nginx -t
docker exec npm-app-1 nginx -s reload
```

This is an Nginx custom configuration, so it does not appear as a proxy-host
entry in the Nginx Proxy Manager UI. It resolves the `smoodl-api` Docker alias
dynamically and disables response buffering for SSE and streamed downloads.

Cloudflare DNS: proxied A record `smoodl` → `<VPS_PUBLIC_IP>`. Keep HTTPS enabled
between Cloudflare and the VPS; the Origin certificate is intended for that
connection. No Cloudflare Tunnel is used.

If Docker Hub cannot be reached from this VPS, the already-used registry mirror
can supply the base image without changing the Dockerfile:

```sh
PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim-bookworm \
DEBIAN_MIRROR=https://mirrors.aliyun.com \
  docker compose -f compose.yaml -f deploy/compose.npm.yaml build
docker compose -f compose.yaml -f deploy/compose.npm.yaml up -d --no-build
```

The deployed VPS `.env` stores these mirror overrides so later builds use the
same sources without repeating the command-line variables.

If the VPS cannot download Python dependencies reliably, build the Linux amd64
image on a machine with working package access and transfer it over SSH:

```sh
docker build --platform linux/amd64 -t smoodl:local .
docker save smoodl:local | gzip | ssh myserver 'gunzip | docker load'
ssh myserver 'cd /opt/smoodl && docker compose -f compose.yaml -f deploy/compose.npm.yaml up -d --no-build'
```

This only builds the image locally; the service runs on the VPS. Transfer the
updated source and Compose files separately when deploying a new release.

## Operations

```sh
# Configure the myserver alias and private key in your local ~/.ssh/config.
ssh myserver
cd /opt/smoodl
docker compose -f compose.yaml -f deploy/compose.npm.yaml ps
docker compose -f compose.yaml -f deploy/compose.npm.yaml logs --tail=100 smoodl
curl -fsS http://127.0.0.1:8082/system/health
```

The API uses `Authorization: Bearer <SMOODL_API_KEY>` for protected RPC calls. An optional `SMOODL_SHORTCUT_API_KEY` is accepted with the same access and can be rotated independently; Compose loads it from `.env`. After changing a key, recreate the service with the same Compose files. The Shortcut asks for this key during import, and the shared template remains empty. The NPM configuration redirects `/install` to the current iCloud release.
The container restarts automatically with Docker. A restart preserves files in
the download volume, but clears the current in-memory job and artifact metadata;
existing jobs and download links cannot be recovered from files alone. Avoid
`docker compose down -v` unless deleting the stored downloads is intended.

Redis, PostgreSQL, object storage and a separate worker are future additions.
Platform cookies can be mounted read-only and configured through the existing
cookie-file environment variables; they are never included in the image.

### Douyin photo-post credentials

If public extraction is restricted, configure an authorized Netscape-format
cookie file using `SMOODL_DOUYIN_COOKIES_FILE=/data/cookies/douyin.txt` in the
private `.env`. Provision that file inside the existing download volume, owned
by UID/GID 10001 with mode 0600; its parent directory should be mode 0700.
Recreate the API container after changing the environment variable. Replacing
the cookie file itself does not require a restart.

Only Douyin/iesdouyin cookie domains are loaded. Cookies are not sent to image
CDNs, returned to Shortcut clients, or added to the Docker image. Keep cookie
exports and `.env` out of Git. `DOUYIN_ACCESS_RESTRICTED` can also indicate that
the platform requires verification or that the post is unavailable; exporting
cookies does not guarantee access from the VPS.

### Per-platform login cookies

Set `SMOODL_PLATFORM_COOKIES_DIR=/data/cookies` to provision each platform
independently. Supported filenames are `instagram.txt`, `xiaohongshu.txt`,
`tiktok.txt`, `x.txt`, `youtube.txt`, and `pinterest.txt`, all in Netscape format.
Each file must contain only cookies for its named platform and must be private
(0600, UID/GID 10001). Keep the directory at 0700. Missing files fall back to
the existing tool-specific cookie settings; no other platform's file is used.

Both extraction tools and yt-dlp's download step select the same platform
cookie file. Files can be refreshed without restarting the service. Export
only an explicitly authorized platform session, never an entire browser
profile. Login cookies may expire or be rejected from another IP address.
Rate limits (`UPSTREAM_RATE_LIMITED`), login requirements
(`PLATFORM_AUTH_REQUIRED`), and verification requests
(`PLATFORM_VERIFICATION_REQUIRED`) are reported separately.


### Application-only update on 2026-09-16

The Shortcut-key release reuses the deployed runtime and installs the rebuilt application wheel without downloading dependencies. The local and server `uv.lock` hashes matched. The server build context is `/opt/smoodl/.data/shortcut-release`; the rollback image is `smoodl:before-shortcut-key`. Runtime image `smoodl:local` now points to the updated image. The main API key and signing secret are unchanged. A future full build uses the repository Dockerfile as usual. Local Docker Desktop remained stopped during this update.

### Douyin photo-post update on 2026-09-18

The native adapter was built locally as an application wheel and installed on
the Taiwan VPS using the existing runtime, without adding dependencies. The
build context is `/opt/smoodl/.data/douyin-release`; the rollback image is
`smoodl:before-douyin-photo-20260918`. Authorized Douyin cookies are provisioned
privately in `/data/cookies/douyin.txt` (0600, UID/GID 10001), outside the image.

Validation: 36 automated tests passed. A live short-link job through the public
HTTPS domain parsed 14 photos, served the signed preview, and downloaded all
14 files (5,157,232 bytes total). Every downloaded SHA-256 matched the API
artifact checksum; no images were re-encoded. The installed adapter's hash
matched the local source. Port 8082 and the Shortcut install redirect remain
unchanged, and local Docker Desktop remained stopped.

### Instagram login validation on 2026-09-18

An authorized Instagram-only session was provisioned in the Taiwan VPS's
private cookie directory (0600, UID/GID 10001), without restarting the service.
The raw browser request export and transfer staging file were removed. No
cookie values or account credentials are included in the source or image.

Through the public HTTPS API, the previously failing carousel produced six
image artifacts (300,273 bytes total) in 14.80 seconds. The earlier Reel sample
produced one video artifact (5,978,525 bytes) in 11.87 seconds. All seven files
were downloaded through authorized file URLs, and their sizes and SHA-256
checksums matched the API metadata. These checks validate server downloads;
iPhone Shortcut execution remains a separate verification step.

### Xiaohongshu photo-post update on 2026-09-18

The native `xiaohongshu-photo` adapter reads the target note's image metadata
from the first-party page, retains share-token query parameters and image
order, and defers video notes to yt-dlp. Metadata redirects are limited to
platform domains and public addresses. Only authorized Xiaohongshu cookies
are loaded; image CDN requests receive no session cookies. Signed image paths
are preserved, and advertised HTTP CDN URLs use HTTPS transport.

The rebuilt application wheel was installed in the Taiwan runtime. Rollback
image: `smoodl:before-xhs-photo-20260918`; build context:
`/opt/smoodl/.data/xhs-release`. All 50 automated tests, Ruff, and type checking
of the new adapter passed. A live public-domain short-link job returned four
photos, and all four downloads (394,524 bytes total) matched their advertised
sizes and SHA-256 checksums in 14.03 seconds. The private cookie file remains
outside the image and Git. The domain, port 8082, and install redirect remain
unchanged.

### Shortcut input release on 2026-09-19

Native macOS testing exposed that Detect URLs results can be converted into
webpage contents when embedded in text. The Shortcut now keeps HTTP(S) matches
as text through selection and API request creation. Verified on the native
runtime: actual clipboard input, captioned share text, native URL input with
query parameters, and the real manual-entry dialog with a non-URL clipboard.

The signed 271-action public template was downloaded from iCloud and checked
for an empty API Key import field and absence of the Detect URLs action.
`/install` and `/install/` now redirect to release
`e7624e30ab8d47cb80b6f0e852fc6de1` with 302 and no-store. Nginx configuration
validation and reload succeeded; the previous host configuration is backed up
as `/etc/nginx/smoodl.conf.before-input-20260919`. This release changes the
Shortcut installation target without restarting the download service.

The installed macOS Shortcut also completed a real end-to-end run: it read a
captioned Xiaohongshu link from the system clipboard, displayed four image
previews, downloaded the selected image, and saved it to Photos. The saved
image was opened in Photos and visually checked. This verifies the macOS
workflow; the user's iPhone still needs the updated template installed.

### X login validation on 2026-09-19

An authorized X-only session was provisioned as `/data/cookies/x.txt`
(0600, UID/GID 10001). A public-domain video job completed in 10.76 seconds;
the downloaded 4,804,471-byte file matched its API size and SHA-256 checksum.
The raw request export, clipboard contents, and server transfer staging file
were cleared. The service did not require a restart.

### TikTok compatibility update on 2026-09-19

An authorized TikTok-only session was provisioned as `/data/cookies/tiktok.txt`
(0600, UID/GID 10001), outside Git and the container image. Cookies alone did
not resolve the live sample: yt-dlp reported missing impersonation support and
the fallback received HTTP 403. The media dependency now includes yt-dlp's
official `curl-cffi` extra. The lock adds curl-cffi 0.16.3, cffi 2.1.1 and
pycparser 3.0; existing downloader versions are unchanged.

Linux wheels were verified against `uv.lock` SHA-256 hashes and installed in
an isolated candidate image on the Taiwan VPS. The same sample then returned
seven formats. After deploying the candidate, a public-domain job downloaded
one 1,058,866-byte video in 16.38 seconds; its size and SHA-256 matched API
metadata. All 50 automated tests and Ruff passed. Rollback image:
`smoodl:before-tiktok-20260919`; build context: `/opt/smoodl/.data/tiktok-release`.
The domain and port 8082 are unchanged; local Docker remained stopped.

Additional public-domain checks, without adding account cookies, succeeded
for a Pinterest image (114,471 bytes, 13.16 seconds) and a YouTube video
(744,413 bytes, 9.26 seconds). Both files matched their API checksums. These
sample checks do not imply that private, restricted or every platform post
can be downloaded without a login.

### Shortcut naming update on 2026-09-19

The public template is now named **SmooDL**, with no version suffix. The new
iCloud release is `e4e2c84d8e4c4d1e85a5a0fbb98da14c`; the stable `/install`
entry points to this release. The downloaded public template was verified to
contain the same 271 actions and an empty API Key field. The locally installed
copy uses the existing private API Key, which is absent from the public release.
