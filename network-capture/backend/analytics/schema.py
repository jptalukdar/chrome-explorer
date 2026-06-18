"""Schema definitions for the Phase-2 projection.

DuckDB tables are created from pandas DataFrames by the projector; the column
orders here keep those tables stable (and present even when empty). Complex
fields are stored as JSON strings (VARCHAR) and queried with DuckDB's `->>` /
`json_extract`. Kùzu DDL is applied when the optional graph export runs.
"""

from __future__ import annotations

# -- DuckDB denormalized analysis tables -------------------------------------

NODE_COLS = ["id", "type", "label", "attrs", "first_seq", "session_id"]
EDGE_COLS = ["src", "dst", "type", "seq", "ts", "attrs"]

REQUEST_COLS = [
    "seq", "session_id", "urlstub", "first_party", "target_host", "target_domain",
    "is_third_party", "method", "url", "query_params", "has_body", "body_len",
    "cookies_sent", "cookies_set", "referer", "origin", "status",
    "frame_id", "navigation_id", "ts",
]

STORAGE_WRITE_COLS = [
    "seq", "session_id", "urlstub", "area", "key", "value", "op",
    "source", "writer_script", "writer_stack",
]

VALUE_FLOW_COLS = [
    "seq", "session_id", "urlstub", "first_party", "value", "value_origin",
    "origin_key", "origin_script", "sink_host", "sink_domain", "sink_request_seq",
    "location", "param_name", "transform",
]

TABLES = {
    "nodes": NODE_COLS,
    "edges": EDGE_COLS,
    "requests": REQUEST_COLS,
    "storage_writes": STORAGE_WRITE_COLS,
    "value_flows": VALUE_FLOW_COLS,
}


def create_events_view(con, page_glob: str) -> None:
    """Register a flat `events` view that reads the raw page NDJSON directly."""
    safe = page_glob.replace("'", "''")
    try:
        con.execute(
            f"CREATE OR REPLACE VIEW events AS "
            f"SELECT * FROM read_json_auto('{safe}', union_by_name=true)"
        )
    except Exception:
        # No page files yet / unreadable; skip the convenience view.
        pass


# -- Kùzu graph schema -------------------------------------------------------

KUZU_DDL = [
    "CREATE NODE TABLE IF NOT EXISTS Page(urlstub STRING, url STRING, first_party STRING, PRIMARY KEY(urlstub))",
    "CREATE NODE TABLE IF NOT EXISTS Domain(host STRING, registrable STRING, PRIMARY KEY(host))",
    "CREATE NODE TABLE IF NOT EXISTS Request(seq INT64, url STRING, method STRING, target STRING, PRIMARY KEY(seq))",
    "CREATE NODE TABLE IF NOT EXISTS StorageItem(id STRING, area STRING, key STRING, PRIMARY KEY(id))",
    "CREATE NODE TABLE IF NOT EXISTS Script(url STRING, PRIMARY KEY(url))",
    "CREATE REL TABLE IF NOT EXISTS REQUESTED(FROM Page TO Request, seq INT64)",
    "CREATE REL TABLE IF NOT EXISTS TARGETS(FROM Request TO Domain)",
    "CREATE REL TABLE IF NOT EXISTS WROTE(FROM Script TO StorageItem, seq INT64)",
    "CREATE REL TABLE IF NOT EXISTS FLOWS_TO(FROM StorageItem TO Domain, via STRING, param STRING, seq INT64)",
]
