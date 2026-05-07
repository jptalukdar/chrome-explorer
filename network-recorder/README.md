# Local Network Recorder

A Chrome extension that records every site you visit and the network requests each page makes — similar to what you see in DevTools' Network tab — and lets you export captures as standard HAR files.

**All data is stored locally in your browser's IndexedDB. Nothing is ever uploaded anywhere.**

## How it works

The extension uses Chrome's `chrome.debugger` API (the same one DevTools uses) to attach to your tabs while recording is on. This gives it access to full request and response data including:

- Request URL, method, headers, and POST body
- Response status, headers, MIME type, and body (text or base64)
- Timing information (DNS, connect, SSL, send, wait, receive)
- Resource type, initiator, and protocol
- Remote IP / port and cache hits

A separate index of top-frame navigations (your "visited sites") is kept so requests can be grouped by page.

> **Note:** While the debugger is attached, Chrome shows a yellow banner reading *"Local Network Recorder started debugging this browser"*. This is a Chrome security requirement and cannot be removed by an extension. Clicking *Cancel* on the banner stops recording.

## Install

1. Open `chrome://extensions` in Chrome.
2. Turn on **Developer mode** (top-right).
3. Click **Load unpacked** and select this folder.
4. Pin the extension to your toolbar so the popup is easy to reach.

## Use

1. Click the extension icon, then **Start recording**. The dot turns red.
2. Browse normally. Each top-frame navigation becomes a "page" entry, and every network request is recorded under it.
3. Open the popup at any time to see:
   - The list of pages you've visited
   - A **View** button on each page that shows captured requests inline
   - A **HAR** button on each page to export just that page's traffic
   - **Export all as HAR** to dump everything in one file
4. Click **Stop recording** when finished. Click **Clear data** to wipe the local store.

HAR files can be opened in Chrome DevTools (drag-and-drop into the Network tab), Firefox DevTools, or tools like [HAR Analyzer](https://toolbox.googleapps.com/apps/har_analyzer/), Charles, Fiddler, or Wireshark's HAR import.

## What gets captured vs. what doesn't

Captured: HTTP(S) requests on tabs that the debugger could attach to.

Not captured:
- `chrome://`, `chrome-extension://`, and Web Store pages — Chrome blocks debugger attachment on these.
- Tabs that already had DevTools open at the moment recording started in that tab (only one debugger client per tab is allowed).
- WebSocket frame payloads (request/response metadata is captured, but individual frames are not exported by default — you can extend `Network.webSocketFrameReceived` / `Sent` handlers in `background.js` if you need them).
- Some response bodies that Chrome refuses to surface (e.g., certain redirects, opaque cross-origin responses, cached entries with no body retained).

## Files

```
manifest.json      Extension manifest (Manifest V3)
background.js      Service worker — debugger attach, event capture, IndexedDB, HAR builder
popup.html         Popup markup
popup.css          Popup styling
popup.js           Popup logic — talks to the service worker
icons/             16/48/128 px icons
```

## Privacy

The extension has broad host permissions because it needs to observe traffic on every site you visit. It has **no** code paths that send data to a remote server. You can confirm this by searching `background.js` and `popup.js` for `fetch(`, `XMLHttpRequest`, or any URL — the only network output is `chrome.downloads.download` for HAR export, which writes to your local disk.

Storage lives in the extension's own IndexedDB (under the extension's origin) and is wiped when you click **Clear data** or uninstall the extension.

## Research caveats

If you're using this for measurement or replay studies, two things to be aware of:

1. The HAR `bodySize` field is approximate when bodies are returned base64-encoded — Chrome doesn't always give us the on-the-wire byte count separately.
2. `timings` come from CDP's `Network.responseReceived.timing` and may differ slightly from values DevTools reports, since DevTools post-processes some intervals.
