# Browser State Capture & Causal Graph

A dynamic-analysis sandbox for the web. It captures a manually-driven Chromium
session at high fidelity — full network request/response cycle, cookies
(incl. HttpOnly), localStorage / sessionStorage / IndexedDB / cache storage — and
records **who caused each state change** (the responsible script + call stack), so
the session can later be replayed, sliced at any moment, and reconstructed as a
time-aware causal graph.

> Research / self-analysis tool. It attaches the Chromium debugger and shows a
> capture banner. Use it only on your own browsing. Nothing is uploaded — every
> event is written to a local ingest server on `127.0.0.1`.

## Layout

```
network-capture/
  extension/      Chromium MV3 extension (CDP capture + MAIN-world write hooks)
  backend/        Python WebSocket ingest server + immutable event log
    README.md     Backend-specific details + analysis query recipes
    data/         Sessions + blob store (created at runtime, gitignored)
```

The architecture: the extension streams a unified event record over a WebSocket;
the backend is the **single serialization point** — it assigns a global monotonic
`seq`, content-addresses response bodies into a deduplicated blob store, and
appends every event to an append-only NDJSON log. The raw log is immutable, so
improved attribution logic can be re-run later without re-capturing.

---

## Prerequisites

- **Python 3.10+** (developed on 3.12)
- **Chromium / Chrome 111+** (needs `world: "MAIN"` content scripts)
- One Python dependency: `websockets` (Phase 2 analysis adds `duckdb` etc.)

---

## First-time setup

```bash
cd backend
python -m venv .venv && . .venv/Scripts/activate   # optional but recommended (Windows path)
pip install -r requirements.txt
```

Load the extension once:

1. Open `chrome://extensions`.
2. Toggle **Developer mode** (top-right).
3. **Load unpacked** → select the `extension/` folder.
4. (Optional) Pin the extension so the popup is one click away.

---

## Starting a capture

**1. Start the ingest server** (leave it running in its own terminal):

```bash
cd backend
python server.py
# -> Ingest server listening on ws://127.0.0.1:8787
```

**2. Start recording** from the extension popup:

- Click the extension icon.
- The **server dot** turns green once the WebSocket connects.
- Choose **scope** (all tabs / current tab only) and click **Start**.
- The **recording dot** turns green and a session id appears.
- Chromium shows its "X is debugging this browser" banner — leave it up.

**3. Browse.** Navigate, click, log in — drive the session manually. New tabs and
cross-origin iframes are attached automatically (in "all tabs" scope).

> Tip — pages open *before* you clicked Start are attached and their write-hooks
> are injected on Start, but for the cleanest capture, **open/reload the target
> page after Start** so `document_start` hooks run before any page script.

**4. Stop** from the popup. The session is flushed and the debugger detaches.
Dismissing the Chromium debugging banner ("Cancel") also stops recording.

### Try it with the bundled test page

```bash
# in a third terminal
cd backend
python -m http.server 9000 --directory testpage
# then, after Start, visit http://127.0.0.1:9000/ and click "Run all"
```

---

## Where the data goes

```
backend/data/
  sessions/<session_id>/
    events.ndjson            # INDEX: one `page.ref` record per distinct page visited
    pages-<urlstub>.ndjson   # the actual events for that page (source of truth)
    manifest.json            # metadata, capture-config snapshot, event/page counts
  blobs/<ab>/<sha256>        # response bodies, content-addressed + deduped across sessions
```

`session_id` looks like `2026-06-17T14-03-22Z_a1b2`. Events are stored **by page**: the
top-level page URL (origin + path) determines the file, so a page's third-party / iframe
activity is grouped with it. `urlstub` is a readable slug + short hash
(`example.com_login_a1b2c3d4`). The session's `events.ndjson` is a lightweight index of
the pages; `seq` is session-global and gap-free across all page files. Each event
references its body (if any) by `body_hash`; the bytes live once in `blobs/`.

### Quick look at a session

```bash
# which pages were visited (needs: pip install duckdb)
duckdb -c "SELECT urlstub, page_url FROM read_json_auto('data/sessions/<id>/events.ndjson') WHERE type='page.ref'"

# event-type histogram across the whole session (all pages)
duckdb -c "SELECT type, count(*) FROM read_json_auto('data/sessions/<id>/pages-*.ndjson') GROUP BY 1 ORDER BY 2 DESC"
```

More query recipes (cookies set by a response, localStorage dual-capture
correlation) are in [backend/README.md](backend/README.md).

---

## Maintaining

### After editing extension code
Go to `chrome://extensions` and click the **reload** ↻ icon on the card. Then
**reload any open tab** you want to capture (content scripts re-inject on load).
If you changed `manifest.json`, reload the extension card.

### After editing backend code
Stop the server (`Ctrl-C`) and re-run `python server.py`. The extension's
WebSocket reconnects automatically with backoff; in-flight records are buffered in
memory and drained on reconnect. If a session was interrupted, the extension sends
`SESSION_RESUME` and the server resumes the same session with `seq` intact
(recovered by summing line counts across the existing `pages-*.ndjson` files) and
without re-indexing pages it already knows.

### Configuration
All backend settings are environment variables (see `backend/config.py`):

| Variable | Default | Purpose |
|---|---|---|
| `CAPTURE_PORT` | `8787` | WebSocket port |
| `CAPTURE_HOST` | `127.0.0.1` | Bind address (keep it loopback) |
| `CAPTURE_DATA_DIR` | `backend/data` | Where logs + blobs are written |
| `CAPTURE_COOKIE_VALUES` | `1` | Set `0` to redact cookie values |
| `CAPTURE_WS_FRAMES` | `1` | Capture WebSocket frame payloads |
| `CAPTURE_MAX_BODY_BYTES` | `0` | Truncate large bodies (0 = unlimited) |

If you change the port, update the **Server** field in the popup to match
(`ws://127.0.0.1:<port>`).

### Managing disk usage
The blob store and logs grow with use. To reclaim space, stop the server and
delete whole session folders under `data/sessions/`. To garbage-collect orphaned
blobs, remove `data/blobs/` entirely **only** when no sessions you care about
remain — blobs are shared across sessions, so deleting selectively requires
cross-referencing `body_hash` values still in use. Simplest safe reset: stop the
server and delete the entire `data/` directory.

### Health check without a browser
`python tools/simulate_capture.py` (with the server running) replays a
representative session and asserts gap-free `seq`, body dedup, and dual-capture
correlation. Run it after backend changes to confirm the ingest contract holds.

---

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Server dot stays grey | Server not running, or popup's Server URL ≠ server port. |
| `address already in use` on start | A previous `server.py` is still running — stop it, or use a different `CAPTURE_PORT`. |
| No `dom.storageWrite` (hook) records | Page loaded before Start; reload the tab after Start. |
| No records from a cross-origin iframe | OOPIF auto-attach; confirm scope is "all tabs". This path relies on `chrome.debugger` flat-mode `sessionId` support — needs a recent Chromium. |
| `chrome://`, Web Store, extension pages capture nothing | These cannot be debugger-attached by design; expected. |
| Recording stopped unexpectedly | The Chromium debugging banner was dismissed ("Cancel"), which stops capture. |

---

## Roadmap (Phase 2 — analysis)

The immutable log is the input to a graph projector (`backend/projector.py`, not
yet built): it folds events into a node/edge causal graph (Request → Response →
StorageItem writes → subsequent Requests), queryable in DuckDB and later Kùzu.
Time-slice = filter to `seq ≤ T`. No re-capture needed — see
[backend/README.md](backend/README.md) for the planned queries.
