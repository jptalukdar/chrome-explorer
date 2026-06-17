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
    events.ndjson      # append-only source of truth (one record per line)
    manifest.json      # metadata + counts + capture-config snapshot
  blobs/<ab>/<sha256>  # global content-addressed bodies, deduped across sessions
```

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

The raw log is queryable directly with DuckDB:

```sql
-- pip install duckdb
SELECT type, count(*) FROM read_json_auto('data/sessions/<id>/events.ndjson') GROUP BY 1;

-- "what did this request change?" starting point: cookies set on a response
SELECT seq, json_extract_string(payload,'$.url') AS url,
       json_extract(payload,'$.cookiesSet') AS set_cookies
FROM read_json_auto('data/sessions/<id>/events.ndjson')
WHERE type='network.responseReceived' AND payload->>'cookiesSet' IS NOT NULL;

-- dual-capture: bind a localStorage write (hook) to its CDP fact
SELECT h.seq AS hook_seq, c.seq AS cdp_seq,
       h.payload->>'key' AS key, h.payload->>'value' AS value, h.stack
FROM read_json_auto('data/sessions/<id>/events.ndjson') h
JOIN read_json_auto('data/sessions/<id>/events.ndjson') c
  ON h.payload->>'key' = c.payload->>'key'
 AND h.payload->>'value' = c.payload->>'value'
WHERE h.type='dom.storageWrite' AND c.type='dom.storageChange';
```

Phase 2 (`projector.py`, `queries.sql`) folds these into a node/edge causal graph.
