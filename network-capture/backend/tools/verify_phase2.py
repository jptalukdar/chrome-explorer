"""No-browser smoke test for the Phase-2 projection + value-flow analytics.

Builds a synthetic session (a first-party page that leaks a stored user id to
several third parties via different encodings) straight through the store, runs
the projector, and asserts the DuckDB tables — exercising domain classification
and cross-domain value-flow detection without a browser or the server.

    python tools/verify_phase2.py
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# Route all data into a throwaway dir BEFORE importing config.
import os  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="bsc_p2_"))
os.environ["CAPTURE_DATA_DIR"] = str(_TMP)

import config  # noqa: E402
from ingest import finalize  # noqa: E402
from store import SessionStore  # noqa: E402
from analytics import projector  # noqa: E402

P1 = "https://shop.example.com/checkout"
VAL = "u-abc123XYZ-secret-987"
SCRIPT = "https://shop.example.com/app.js"
VAL_SHA = hashlib.sha256(VAL.encode()).hexdigest()


def records():
    return [
        {"source": "cdp", "type": "page.frameNavigated", "page_url": P1,
         "payload": {"url": P1, "isTopFrame": True}},
        # First-party stores a user id (CDP fact + hook perpetrator w/ script).
        {"source": "cdp", "type": "dom.storageChange", "page_url": P1,
         "payload": {"area": "local", "op": "set", "key": "user_id", "value": VAL}},
        {"source": "hook", "type": "dom.storageWrite", "page_url": P1, "stack": [f"{SCRIPT}:10:5"],
         "payload": {"area": "local", "op": "set", "key": "user_id", "value": VAL,
                     "stack": [f"{SCRIPT}:10:5"]}},
        # First-party API call (NOT a third party).
        {"source": "cdp", "type": "network.requestWillBeSent", "request_id": "R1", "page_url": P1,
         "payload": {"url": "https://shop.example.com/api/cart", "method": "GET", "headers": {}}},
        {"source": "cdp", "type": "network.responseReceived", "request_id": "R1", "page_url": P1,
         "payload": {"url": "https://shop.example.com/api/cart", "status": 200,
                     "cookiesSet": [{"name": "sid", "value": "cookieval-1234567"}]}},
        # Third party #1: value echoed in a query param (identity).
        {"source": "cdp", "type": "network.requestWillBeSent", "request_id": "R2", "page_url": P1,
         "payload": {"url": f"https://track.ads-network.net/pixel?uid={VAL}&ev=load",
                     "method": "GET", "headers": {"Referer": P1}}},
        {"source": "cdp", "type": "network.responseReceived", "request_id": "R2", "page_url": P1,
         "payload": {"url": "https://track.ads-network.net/pixel", "status": 200}},
        # Third party #2: value sha256-hashed in a query param.
        {"source": "cdp", "type": "network.requestWillBeSent", "request_id": "R3", "page_url": P1,
         "payload": {"url": f"https://metrics.thirdparty.io/c?h={VAL_SHA}", "method": "GET", "headers": {}}},
        {"source": "cdp", "type": "network.responseReceived", "request_id": "R3", "page_url": P1,
         "payload": {"url": "https://metrics.thirdparty.io/c", "status": 204}},
        # Third party #3: value in a POST body (identity).
        {"source": "cdp", "type": "network.requestWillBeSent", "request_id": "R4", "page_url": P1,
         "payload": {"url": "https://collector.tracker.co/e", "method": "POST",
                     "postData": '{"id":"' + VAL + '","t":1}'}},
        {"source": "cdp", "type": "network.responseReceived", "request_id": "R4", "page_url": P1,
         "payload": {"url": "https://collector.tracker.co/e", "status": 200}},
    ]


def build_session() -> str:
    sid = "phase2-fixture"
    store = SessionStore(sid, config.CAPTURE_CONFIG)
    for r in records():
        finalize(r, store)
    store.close()
    return sid


def verify(sid: str) -> bool:
    import duckdb

    projector.project_session(sid, do_kuzu=True)
    con = duckdb.connect(str(config.SESSIONS_DIR / sid / "analysis" / "graph.duckdb"))
    con.execute("LOAD json;")
    ok = True

    n_pages = con.execute("SELECT count(DISTINCT urlstub) FROM requests").fetchone()[0]
    n_req = con.execute("SELECT count(*) FROM requests").fetchone()[0]
    n_tp = con.execute("SELECT count(*) FROM requests WHERE is_third_party").fetchone()[0]
    print(f"[{'OK' if n_req == 4 else 'FAIL'}] requests captured: {n_req} (expect 4)"); ok &= n_req == 4
    print(f"[{'OK' if n_tp == 3 else 'FAIL'}] third-party requests: {n_tp} (expect 3)"); ok &= n_tp == 3

    fp = con.execute("SELECT DISTINCT first_party FROM requests").fetchone()[0]
    print(f"[{'OK' if fp == 'example.com' else 'FAIL'}] first-party domain: {fp} (expect example.com)")
    ok &= fp == "example.com"

    sinks = con.execute("SELECT DISTINCT sink_domain FROM value_flows ORDER BY 1").fetchall()
    sink_set = {s[0] for s in sinks}
    expect = {"ads-network.net", "thirdparty.io", "tracker.co"}
    print(f"[{'OK' if sink_set == expect else 'FAIL'}] value-flow sink domains: {sorted(sink_set)}")
    ok &= sink_set == expect

    transforms = {t[0] for t in con.execute("SELECT DISTINCT transform FROM value_flows").fetchall()}
    print(f"[{'OK' if {'identity', 'sha256'} <= transforms else 'FAIL'}] transforms detected: {sorted(transforms)}")
    ok &= {"identity", "sha256"} <= transforms

    locs = {l[0] for l in con.execute("SELECT DISTINCT location FROM value_flows").fetchall()}
    print(f"[{'OK' if {'query', 'body'} <= locs else 'FAIL'}] flow locations: {sorted(locs)}")
    ok &= {"query", "body"} <= locs

    script = con.execute(
        "SELECT DISTINCT origin_script FROM value_flows WHERE origin_script IS NOT NULL"
    ).fetchall()
    script_ok = any(s[0] == SCRIPT for s in script)
    print(f"[{'OK' if script_ok else 'FAIL'}] flow attributed to writer script: {[s[0] for s in script]}")
    ok &= script_ok

    # The uid query param should be named on the identity flow to the ad network.
    param = con.execute(
        "SELECT param_name FROM value_flows WHERE sink_domain='ads-network.net' AND location='query' AND transform='identity'"
    ).fetchone()
    print(f"[{'OK' if param and param[0] == 'uid' else 'FAIL'}] ad-network flow param: {param}")
    ok &= bool(param and param[0] == "uid")

    con.close()
    return ok


def main() -> None:
    try:
        sid = build_session()
        result = verify(sid)
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    sys.exit(0 if result else 1)


if __name__ == "__main__":
    main()
