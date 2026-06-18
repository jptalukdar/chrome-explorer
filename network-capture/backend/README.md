# Browser State Capture — backend (Phase 1: ingest + log)

WebSocket ingest server that is the **single serialization point** for a capture
session: it assigns a global monotonic `seq`, content-addresses response bodies
into a deduplicated blob store, and appends every event to an immutable NDJSON
log. The graph projector + query layer (Phase 2) read this log; nothing here
needs re-capturing later.

## Run

```bash
pip install -r requirements.txt
python server.py                 # ws://127.0.0.1:8787  (override CAPTURE_PORT / CAPTURE_DATA_DIR)
```

Then load `../extension/` as an unpacked extension in Chromium
(`chrome://extensions` → Developer mode → Load unpacked), open the popup, and
click **Start**.

## On-disk layout

```
data/
  sessions/<session_id>/
    events.ndjson            # INDEX: one `page.ref` per distinct page visited
    pages-<urlstub>.ndjson   # the actual events for that page (the source of truth)
    manifest.json            # metadata + counts + capture-config snapshot
  blobs/<ab>/<sha256>        # global content-addressed bodies, deduped across sessions
```

Events are routed **by page** — the top-level page URL (origin + path, query/fragment
dropped) — so everything a page did, including its third-party / iframe requests, lives
in one `pages-<urlstub>.ndjson`. `urlstub` is a readable slug + short hash, e.g.
`example.com_login_a1b2c3d4`. The session's `events.ndjson` is just an index of those
pages. `seq` stays session-global and gap-free across all page files, so the total
order is recovered by merging them on `seq`.

## Test page (no login needed)

```bash
python -m http.server 9000 --directory testpage
# visit http://127.0.0.1:9000/  (after Start), click "Run all"
```

## No-browser smoke test

Exercises the full ingest contract (seq ordering, body dedup, dual-capture
correlation) without Chrome:

```bash
python tools/simulate_capture.py            # needs the server running
```

## Quick analysis (Phase 1, zero ETL)

The raw logs are queryable directly with DuckDB. Glob the page files to query a whole
session; read a single `pages-<urlstub>.ndjson` to scope to one page. The index
(`events.ndjson`) lists which pages exist.

```sql
-- pip install duckdb

-- which pages were visited?
SELECT urlstub, page_url, first_seq FROM read_json_auto('data/sessions/<id>/events.ndjson')
WHERE type='page.ref' ORDER BY first_seq;

-- event-type histogram across the whole session (all pages)
SELECT type, count(*) FROM read_json_auto('data/sessions/<id>/pages-*.ndjson') GROUP BY 1;

-- everything that happened on ONE page, in order
SELECT seq, type, payload->>'url' AS url FROM read_json_auto('data/sessions/<id>/pages-example.com_login_a1b2c3d4.ndjson')
ORDER BY seq;

-- "what did this request change?" starting point: cookies set on a response
SELECT seq, json_extract_string(payload,'$.url') AS url,
       json_extract(payload,'$.cookiesSet') AS set_cookies
FROM read_json_auto('data/sessions/<id>/pages-*.ndjson')
WHERE type='network.responseReceived' AND payload->>'cookiesSet' IS NOT NULL;

-- dual-capture: bind a localStorage write (hook) to its CDP fact (same page file)
SELECT h.seq AS hook_seq, c.seq AS cdp_seq,
       h.payload->>'key' AS key, h.payload->>'value' AS value, h.stack
FROM read_json_auto('data/sessions/<id>/pages-*.ndjson') h
JOIN read_json_auto('data/sessions/<id>/pages-*.ndjson') c
  ON h.urlstub = c.urlstub
 AND h.payload->>'key' = c.payload->>'key'
 AND h.payload->>'value' = c.payload->>'value'
WHERE h.type='dom.storageWrite' AND c.type='dom.storageChange';
```

## Phase 2 — graph projection & analytics

Fold a session's log into a queryable graph (DuckDB canonical + optional Kùzu export):

```bash
pip install -r requirements.txt              # adds duckdb, tldextract, pandas, kuzu, jupyter, plotly
python -m analytics.projector --session <id> # or --all  (add --no-kuzu to skip the graph export)
```

This writes `data/sessions/<id>/analysis/graph.duckdb` (tables: `nodes`, `edges`,
`requests`, `storage_writes`, `value_flows`, plus a flat `events` view) and
`analysis/kuzu/`. It is a pure, re-derivable function of the immutable log — delete
`analysis/` and rebuild anytime.

The priority analysis — **cross-domain information flow** (which third parties a page
contacts and what first-party data is sent across) — is in the notebook:

```bash
jupyter lab analytics/notebooks/01_cross_domain_flow.ipynb
```

`value_flows` answers "what information did the page send across domains": first-party
values (storage/cookie writes, with the writer script) found in third-party requests,
under encodings trackers use (identity, URL-encode, base64, md5/sha1/sha256).

No-browser smoke test for the whole projection + value-flow detection:

```bash
python tools/verify_phase2.py
```

See [PHASE2.md](PHASE2.md) for the full design (schema, Kùzu, taint heuristics, the
other notebooks, and limitations).
