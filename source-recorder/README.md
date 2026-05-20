# Local Source Recorder

Chrome extension that captures the **rendered DOM** (`document.documentElement.outerHTML` after JS runs) and the **served HTML** (raw bytes returned by the server for the main document) of the active tab on demand, and streams each capture to disk via a local native messaging host.

Part of the `chrome-explorer` security-analysis suite — designed for inspecting potentially hostile websites without leaving capture data inside the browser.

## What it does NOT do

- **No data uploaded** anywhere. Output goes to a local directory only.
- **No browser-side storage of captured content**. No IndexedDB, no `chrome.downloads`, no `localStorage`. The only persisted browser state is one opaque session UUID in `chrome.storage.local` (so capture sessions resume cleanly after a service-worker restart).
- **No automatic capture**. Only the explicit "Capture current tab" button triggers a capture.
- **No renderable file extensions on disk**. Output is `.ndjson` only — captured HTML lives inside JSON-escaped strings so a stray double-click in the output directory cannot execute hostile markup.

## Output

`~/LocalSourceRecorder/source_<UTC-timestamp>_<sid>.ndjson` — one JSON record per line:

```json
{"_type":"page_source","_t":"2026-05-20T...","tabId":42,"url":"https://...","title":"...","renderedHtml":"<html>...</html>","servedHtml":"<!doctype html>...","renderedSize":12345,"servedSize":9876,"_seq":1}
```

Pages are saved in full — no truncation.

## Install

1. Load this directory as an unpacked extension at `chrome://extensions` (enable Developer mode). Copy the extension ID.
2. Install the native messaging host — see [streaming-host/README.md](../streaming-host/README.md) for the manual steps. In short: copy `streaming-host/manifests/com.localsourcerecorder.recorder.json` into Chrome's `NativeMessagingHosts` directory, replace `PLACEHOLDER_HOST_PATH` with a launcher that runs `python streaming-host/hosts/source_recorder_host.py`, replace `PLACEHOLDER_EXTENSION_ID` with the ID from step 1, and (on Windows) add the matching `HKCU\Software\Google\Chrome\NativeMessagingHosts\com.localsourcerecorder.recorder` registry entry.
3. Reload the extension. The popup should show "Host: connected".

## Use

Click the toolbar icon → "Capture current tab". The popup confirms with "Captured ✓" and the record lands in the output directory immediately.

## Config

`streaming-host/configs/source_recorder.config.json`:

```json
{
  "outputDir": "~/LocalSourceRecorder",
  "captureRenderedDom": true,
  "captureServedHtml": true
}
```

Edit and save — the host hot-reloads on the next capture. Set either flag to `false` to omit that field from records.

## Limitations

- Cannot capture `chrome://`, `chrome-extension://`, or other privileged pages — the debugger API rejects them.
- Cannot capture a tab that already has DevTools open ("Another debugger is attached"). Close DevTools and retry.
- Captures the main HTML document only; subresources (JS, CSS, images) are not included.
