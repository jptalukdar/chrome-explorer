# Phase 2 — Graph projection & analytics

> Status: **core built**. The projector (`analytics/projector.py`), DuckDB schema, Kùzu
> export, domain classification (`domains.py`), value-flow taint (`valueflow.py`), the
> priority notebook (`notebooks/01_cross_domain_flow.ipynb`), and a no-browser smoke test
> (`tools/verify_phase2.py`) are implemented and passing. **Remaining:** notebooks `02`–`04`
> (what-changed / storage attribution / time-slice) and the cross-origin browser fixture.
> Phase 1 (capture → page-keyed NDJSON log + blob store) is complete.

## Goal

Turn the raw event log into a queryable, time-aware causal graph and ship an analytics
module on top of it. The **priority analytical question** (chosen by the user):

> **Cross-domain information flow** — for a given page (its first-party / source domain),
> *which domains does it connect to*, and *what information does the page send across those
> domains* (cookies, query params, request bodies, and first-party values that get
> forwarded to third parties)?

The general causal queries from the architecture doc ("what did request R change?", "who
wrote this storage value?", point-in-time / delta) are also supported by the same graph,
but the **first notebook** targets cross-domain flow.

Everything here is a **pure, re-derivable function of the Phase-1 log** — outputs live under
`analysis/` and can be deleted and rebuilt at any time, including with improved logic against
old sessions.

---

## Architecture

```
sessions/<id>/pages-*.ndjson  ──►  projector  ──►  analysis/graph.duckdb   (canonical: SQL)
sessions/<id>/events.ndjson         (pure fn)  └─►  analysis/kuzu/          (graph: Cypher)
sessions/<id>/blobs (by hash)                          │
                                                       ▼
                                          analytics/notebooks/*.ipynb  (DuckDB + Kùzu)
```

- **DuckDB** is the canonical projection — reads NDJSON directly, holds the `nodes`/`edges`
  tables plus denormalized analysis tables, traversal via recursive CTEs. Zero new infra.
- **Kùzu** is an export for graph-native multi-hop traversal / flow animation (Cypher).
- **Notebooks** are the user-facing surface; they open `graph.duckdb` (and Kùzu where graph
  traversal is clearer) and render tables + plots.

### Module layout (new)
```
backend/analytics/
  __init__.py
  projector.py     # CLI + orchestration: log -> duckdb + kuzu
  schema.py        # DuckDB DDL (nodes/edges + derived tables); Kùzu DDL
  domains.py       # registrable-domain (eTLD+1) classification via tldextract
  valueflow.py     # first-party value -> third-party sink taint matching
  notebooks/
    01_cross_domain_flow.ipynb      # PRIORITY
    02_what_request_changed.ipynb
    03_storage_attribution.ipynb
    04_timeslice_delta.ipynb
backend/requirements.txt            # add: duckdb, kuzu, tldextract, pandas, plotly, jupyter
```
Build: `python -m analytics.projector --session <session_id>` (or `--all`). Re-run anytime.

---

## Inputs the projector reads

Per session, the page files carry everything needed for the send-side flow analysis **inline**
(no blob reads required for "information sent"):

- `network.requestWillBeSent` → `payload.url`, `method`, `headers`, `postData`, `initiator`
  (+ `initiator.stack` for causality), `frame_id`, `navigation_id`, `seq`, `page_url`, `urlstub`.
- `network.responseReceived` → `payload.status`, `responseHeaders`, `cookiesSent`, `cookiesSet`,
  `securityHeaders`, `body_hash` (response bytes live in `blobs/`, only needed for receive-side).
- `dom.storageChange` (CDP fact) + `dom.storageWrite` / `dom.cookieWrite` / `idb.write` (hook
  perpetrator, with `stack`) → the first-party values + who wrote them.
- `page.frameNavigated` → page/navigation epochs; `events.ndjson` `page.ref` → page list.

---

## Domain classification (`domains.py`)

- `registrable(url)` → eTLD+1 via **`tldextract`** (bundled PSL; offline). Fallback to
  last-two-labels if the dep is unavailable.
- For each page: `first_party = registrable(page_url)`.
- For each request: `target = registrable(request.url)`; `is_third_party = target != first_party`.
- Surface both the registrable domain and the full host (subdomain matters for trackers).

---

## DuckDB schema (`schema.py`)

**Canonical graph tables** (per the doc; each edge carries `seq` + `ts`):

- `nodes(id PK, type, label, attrs JSON, first_seq, session_id)`
  types: `Page`, `Request`, `Response`, `Script`, `StorageItem`, `Worker`, **`Domain`**.
- `edges(src, dst, type, seq, ts, attrs JSON)`
  types: `initiated`, `redirected_to`, `responded`, `set_cookie`, `wrote`, `loaded`,
  `in_frame`, `temporal_next`, **`targets`** (Request→Domain), **`connects_to`** (Page→Domain),
  **`flows_to`** (StorageItem→Domain).

**Denormalized analysis tables** (what the flow notebook actually queries):

- `requests(seq, session_id, urlstub, first_party, target_host, target_domain, is_third_party,
  method, url, query_params JSON, has_body, body_len, cookies_sent JSON, cookies_set JSON,
  referer, origin, status, frame_id, navigation_id, ts)`
- `storage_writes(seq, urlstub, area, key, value, op, source, writer_script, writer_stack JSON)`
  (`source` = cdp|hook; `writer_*` from the hook record's stack, top non-hook frame)
- `value_flows(seq, urlstub, first_party, value, value_origin, origin_key, origin_script,
  sink_host, sink_domain, sink_request_seq, location, param_name, transform)`
  — the taint results (see below).

A flat `events` view (`read_json_auto('pages-*.ndjson')`) is also registered for ad-hoc SQL.

---

## Kùzu schema (graph export)

Node tables: `Page(urlstub, url, first_party)`, `Request(seq, url, method, target)`,
`Domain(host, registrable)`, `StorageItem(id, area, key)`, `Script(url)`.
Rel tables: `REQUESTED(Page→Request)`, `TARGETS(Request→Domain)`, `SET_COOKIE(Request→StorageItem)`,
`WROTE(Script→StorageItem)`, `FLOWS_TO(StorageItem→Domain, via, param)`.

Enables flow queries like:
```cypher
MATCH (p:Page)-[:REQUESTED]->(r:Request)-[:TARGETS]->(d:Domain)
WHERE d.registrable <> p.first_party
RETURN p.urlstub, d.registrable, count(r) ORDER BY count(r) DESC;

MATCH (s:StorageItem)-[f:FLOWS_TO]->(d:Domain)
RETURN s.key, d.registrable, f.via;     // first-party value -> third party
```

---

## Value-flow / taint matching (`valueflow.py`) — the core of the priority question

For each page, build the set of **first-party candidate values** and search for them in
**third-party outbound requests** on that page.

1. **Candidates** from `storage_writes` + `cookiesSet` + `cookieWrite` values on the page.
   Filter to reduce false positives: `len(value) >= 8`, not purely numeric/boolean, dedupe;
   keep provenance (origin area+key, writer script from the hook stack).
2. **Sinks** = third-party requests on the same page (`is_third_party`). Search each candidate
   in: full URL / query values, `Referer`/`Origin`/custom headers, `Cookie` header, `postData`.
3. **Transforms** tried per candidate (normalize encodings trackers use): identity,
   URL-encoded, base64, and `md5`/`sha1`/`sha256` hex digests. Record which `transform` matched.
4. Emit `value_flows` rows: "page P sent value V (origin: localStorage key K written by
   script S) to domain D via query param `uid`, transform=identity".

Documented caveats: substring matching yields possible false positives (short/common values
filtered) and misses values transformed in ways not enumerated (custom hashing, encryption,
chunking). This is an **indicator**, not proof.

---

## Notebooks

### `01_cross_domain_flow.ipynb` (priority)
1. Select a session; load `graph.duckdb`.
2. **Per page → third-party domains:** table + bar chart of distinct third-party
   registrable domains contacted, request counts, total bytes, first-seen `seq`.
3. **Connection graph / Sankey:** page (first party) → third-party domains, weighted by
   request count (Plotly Sankey or networkx).
4. **What is sent to each third party:** for each `(page, third_party)` — cookies sent
   (names; values if captured), query-param keys, whether a body was sent, Referer/Origin.
5. **Cross-domain value flows:** the `value_flows` table — first-party values that reached a
   third party, with origin (storage key + writer script) and the sink (domain, location,
   transform). This is the "list of information sent by the page across multiple domains".
6. **Session rollup:** all third parties across all pages; which appear on the most pages
   (cross-site trackers).

### `02_what_request_changed.ipynb`
Canonical doc query: from a `Request` node, follow `responded → set_cookie`, and join `wrote`
events whose stack frames reference scripts loaded by R or its descendants, bounded to R's
`seq`/time window.

### `03_storage_attribution.ipynb`
Reverse attribution / dual-capture join: given a cookie/localStorage/IDB key, bind the CDP
`dom.storageChange` fact to the hook `dom.storageWrite` (on area+key+value within a small
`seq` window) → responsible script → loading request → initiator chain.

### `04_timeslice_delta.ipynb`
State at moment T (`WHERE seq <= T` reductions per StorageItem), and delta between T1 and T2
(added/removed/changed items, attributed to the writer).

---

## Verification
1. `pip install -r requirements.txt`; capture a session that visits a page with known third
   parties + a localStorage value echoed into a tracker URL (extend `testpage/` with an
   outbound `img`/`fetch` to a second origin carrying a stored id).
2. `python -m analytics.projector --session <id>` builds `analysis/graph.duckdb` + `kuzu/`
   with no errors; `nodes`/`edges`/`requests`/`value_flows` populated.
3. `01_cross_domain_flow.ipynb` lists the expected third-party domain(s) for the page and a
   `value_flows` row binding the first-party stored id → the third-party sink (correct
   `location`/`transform`).
4. Cross-check counts against raw NDJSON (`SELECT count(*) … pages-*.ndjson`) to confirm the
   projection is lossless.
5. Kùzu parity: the Cypher third-party query returns the same domain set as the DuckDB query.
6. Re-derivability: delete `analysis/`, rebuild, confirm identical outputs.

## Notes / limitations
- Value-flow is an indicator (substring + a fixed transform set), not proof of exfiltration.
- Registrable-domain accuracy depends on `tldextract`'s PSL snapshot.
- Cookie/body values are only present if capture wasn't redacted (`CAPTURE_COOKIE_VALUES`).
- Kùzu is additive; if it proves heavy, DuckDB recursive CTEs cover the same queries.
