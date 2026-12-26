# SmooDL Shortcut

`SmooDL` receives a URL from the Apple share sheet and calls the SmooDL service. A single photo or video downloads automatically. Posts with more than one show a multi-select preview before downloading.

The HTTPS service URL is embedded at release build time. Importing the Shortcut shows one setup field for the API Key; enter only the key, without a `Bearer` prefix. The shared template contains no credential. Subsequent runs reuse the entered key.

## Build

On an Apple Silicon Mac with Python 3 and the Shortcuts app signed into iCloud:

```sh
shortcuts/build.sh https://download.example.com
```

The build script downloads the pinned Cherri compiler, verifies its SHA-256 checksum, compiles the source, validates control-flow groups and emitted materialization JSON, and asks Apple's `shortcuts` command to sign the result for anyone. Transient signing failures are retried up to five times. The signed artifact is written to `shortcuts/dist/SmooDL.shortcut`.

Compile and validate without contacting a signing service:

```sh
shortcuts/build.sh https://smoodl.violetcho.com --unsigned
```

If Apple's signing endpoint is temporarily unavailable, keep the unsigned artifact for validation and retry Apple signing later. HubSign recompiles the source and would discard the required mixed-loop correction.

Do not add Cherri's `--derive-uuids` flag here. Version 2.3.0 assigns the same grouping identifier to nested control-flow blocks in this workflow; random UUID generation is required for a valid Shortcut.

For a local macOS smoke test, HTTP is allowed only for loopback addresses:

```sh
shortcuts/build.sh http://127.0.0.1:8000
```

## Release behavior

- Share-sheet input: text, URL, or Safari webpage
- Direct launch: extracts HTTP(S) links from clipboard text (including captions and Markdown); prompts for text only if none are found
- Share-sheet input takes precedence and does not read the clipboard
- Multiple links: asks which URL to download
- Quality: `ios_compatible`
- Live Photos: `false`, so they are saved as still photos. Save to Photo Album takes only pictures and videos; given a `.pvt` package it stopped with `WebKitErrorDomain 102` on iOS 17.5. The action in macOS 15.7 has the same two cases, and Apple's [Shortcuts release notes](https://support.apple.com/en-us/149045) up to 27.3 list no change to it
- Watermark policy: `prefer_clean`
- Single photo or video: saved without asking
- Several: preview and select; all are selected initially
- Several files: downloaded as one ZIP and unpacked on the device; one by one if the server offers no ZIP, replies with something else, or it does not unpack completely
- Compatible images and videos: saved to Photos
- Other original-quality containers: saved under `iCloud Drive/Shortcuts/SmooDL/<job ID>/`, without overwriting existing files
- Server errors: displays the API error; a missing API key gets a dedicated explanation
- Polling: up to 300 refreshes, with one-second waits; each request waits up to 25 seconds on the server, so most jobs need none
- Completion reads the latest materialization result, including immediately completed jobs

Cancelling the native picker stops the Shortcut; it does not send a cancellation request to the server. Network errors and denied Photos/Files permissions may stop execution with Apple's own error dialog. The macOS import form and public authentication endpoints have been verified. A complete media download and save on iPhone has not yet been verified.

## Installation URL

Install from [smoodl.violetcho.com/install](https://smoodl.violetcho.com/install). This entry redirects (302, no-store) to [the iCloud release](https://www.icloud.com/shortcuts/8912b085121440a6a086fdda3266fe59). The installed shortcut is named **SmooDL**. Choose **Add Shortcut**, fill the **SmooDL API Key** setup field, and confirm. The service URL is already set.

The production service keeps authentication enabled. `SMOODL_SHORTCUT_API_KEY` is an optional separate credential accepted alongside `SMOODL_API_KEY`, with the same API access; it is not a separate user account or job namespace. Rotate or clear the Shortcut key in the server `.env` and recreate the service to revoke it while leaving the original key valid. Keep at least the main key configured on the public deployment.

For updates, rebuild and import the signed file, choose **Replace** so that only one **SmooDL** remains and the release keeps that name, choose **Share → Copy iCloud Link**, and replace the redirect target in `deploy/nginx-smoodl.conf`. Verify the published iCloud template still has an empty key field. The explicit introductory Comment action is required with Cherri 2.3.0: it prevents the compiler from omitting `ActionIndex=0`, which would cause Apple to discard the import question.

### Runtime compatibility

The build corrects Cherri 2.3's loop variable names, and the input field of Get
Details of Files, before signing. Apple counts
all enclosing repeat actions; an item loop inside the polling loop must use
`Repeat Item 2`. The native macOS Shortcut runtime was used to reproduce and
verify this fix. Do not distribute a raw compiler output without this step.
HubSign recompilation is disabled because it would discard the correction.

The Shortcut requests `ios_compatible` to prefer an existing H.264/AAC MP4 for
Photos. Unsupported links and API errors stop with a message instead of polling
an empty job ID. Douyin and Xiaohongshu photo posts use native server adapters.

### Input conversion fix (2026-09-19)

HTTP(S) links remain regex-matched text through selection and request creation.
The native Detect URLs action can convert its results into webpage contents
when interpolated into text, causing delays and an invalid source URL. Native
macOS checks verified actual clipboard text, captioned share text, a native URL
with query parameters, and the manual-entry dialog when no clipboard URL exists.
The published template was downloaded and checked for an empty API Key field.
Existing installed Shortcuts must be replaced or reimported to receive updates.
