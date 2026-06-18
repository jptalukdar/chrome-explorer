"""No-browser smoke test for the ingest server.

Connects to a running server and emits a representative session that mirrors the
exact record shapes the extension produces (CDP network + storage facts and a
MAIN-world hook write), then verifies the resulting NDJSON log:

  * seq is gap-free across all sources,
  * identical response bodies dedup to one blob,
  * a localStorage hook write correlates with its CDP fact on key+value.

Usage:  python tools/simulate_capture.py   (with `python server.py` running)
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import websockets  # noqa: E402

import config  # noqa: E402

URL = f"ws://{config.HOST}:{config.PORT}"


P1 = "http://127.0.0.1:9000/app"        # first top-level page
P2 = "http://127.0.0.1:9000/other"      # a second page navigated to later


def records():
    """The events a real session would send, in order. `page_url` is the
    top-level page each event belongs to (set by the extension)."""
    return [
        {"source": "cdp", "type": "page.frameNavigated", "frame_id": "F1", "page_url": P1,
         "navigation_id": "N1", "payload": {"url": P1, "isTopFrame": True}},
        {"source": "cdp", "type": "network.requestWillBeSent", "frame_id": "F1", "page_url": P1,
         "navigation_id": "N1", "request_id": "R1",
         "payload": {"url": "http://127.0.0.1:9000/data.json", "method": "GET"}},
        {"source": "cdp", "type": "network.responseReceived", "frame_id": "F1", "page_url": P1,
         "navigation_id": "N1", "request_id": "R1",
         "payload": {"url": "http://127.0.0.1:9000/data.json", "status": 200,
                     "body": '{"message":"hello"}', "bodyBase64": False}},
        # A third-party request on page 1 -> still filed under the top page P1.
        {"source": "cdp", "type": "network.responseReceived", "frame_id": "Fiframe", "page_url": P1,
         "navigation_id": "N1", "request_id": "R2",
         "payload": {"url": "https://ads.example/track", "status": 200,
                     "body": '{"message":"hello"}', "bodyBase64": False}},  # identical body -> dedup
        # CDP authoritative fact of a localStorage change on P1...
        {"source": "cdp", "type": "dom.storageChange", "page_url": P1,
         "payload": {"area": "local", "op": "set", "key": "bsc_ls_key", "value": "ls-value-1"}},
        # ...and the MAIN-world hook (perpetrator) of the same change, also on P1.
        {"source": "hook", "type": "dom.storageWrite", "ts_native": 1234.5, "page_url": P1,
         "stack": ["http://127.0.0.1:9000/:42:7"],
         "payload": {"area": "local", "op": "set", "key": "bsc_ls_key", "value": "ls-value-1",
                     "stack": ["http://127.0.0.1:9000/:42:7"]}},
        {"source": "hook", "type": "dom.cookieWrite", "page_url": P1,
         "payload": {"area": "cookie", "op": "set", "key": "bsc_test", "value": "bsc_test=hello"}},
        {"source": "hook", "type": "idb.write", "page_url": P1,
         "payload": {"area": "indexeddb", "op": "put", "db": "bsc_db", "store": "items", "key": "1"}},
        # Navigate to a second page.
        {"source": "cdp", "type": "page.frameNavigated", "frame_id": "F1", "page_url": P2,
         "navigation_id": "N2", "payload": {"url": P2, "isTopFrame": True}},
        {"source": "cdp", "type": "dom.storageChange", "page_url": P2,
         "payload": {"area": "session", "op": "set", "key": "p2_key", "value": "p2-value"}},
    ]


async def run() -> str:
    async with websockets.connect(URL) as ws:
        await ws.send(json.dumps({"type": "SESSION_START"}))
        ack = json.loads(await ws.recv())
        sid = ack["session_id"]
        for r in records():
            await ws.send(json.dumps({"type": "RECORD", "payload": r}))
        await asyncio.sleep(0.7)  # let the throttled flush land
        await ws.send(json.dumps({"type": "SESSION_END"}))
        await asyncio.sleep(0.3)
        return sid


def _read(path):
    return [json.loads(x) for x in path.read_text("utf-8").splitlines()]


def verify(sid: str) -> bool:
    sdir = config.SESSIONS_DIR / sid
    index = _read(sdir / "events.ndjson")
    page_files = sorted(sdir.glob("pages-*.ndjson"))
    by_page = {p.name: _read(p) for p in page_files}
    events = [r for recs in by_page.values() for r in recs]
    ok = True

    # 1. Index holds one page.ref per distinct page (P1, P2).
    refs = [r for r in index if r.get("type") == "page.ref"]
    refs_ok = len(refs) == 2 and all(r.get("first_seq") for r in refs)
    print(f"[{'OK' if refs_ok else 'FAIL'}] events.ndjson index has {len(refs)} page.ref (expect 2)")
    ok &= refs_ok

    # 2. Two per-page files exist.
    files_ok = len(page_files) == 2
    print(f"[{'OK' if files_ok else 'FAIL'}] per-page files: {[p.name for p in page_files]}")
    ok &= files_ok

    # 3. seq is gap-free ACROSS all page files (session-global order).
    seqs = sorted(r["seq"] for r in events)
    gapless = seqs == list(range(1, len(seqs) + 1))
    print(f"[{'OK' if gapless else 'FAIL'}] seq gap-free across pages 1..{len(seqs)}: {seqs}")
    ok &= gapless

    # 4. Identical bodies (incl. the third-party one) dedup to one blob.
    bodies = [r for r in events if r.get("body_hash")]
    deduped = len(bodies) == 2 and bodies[0]["body_hash"] == bodies[1]["body_hash"]
    print(f"[{'OK' if deduped else 'FAIL'}] identical bodies dedup: {bodies[0]['body_hash'] if bodies else None}")
    ok &= deduped
    if bodies:
        h = bodies[0]["body_hash"].split(":")[1]
        blob_ok = (config.BLOBS_DIR / h[:2] / h).exists()
        print(f"[{'OK' if blob_ok else 'FAIL'}] blob written to store")
        ok &= blob_ok

    # 5. The dual-capture pair lands in the SAME page file (P1), and the
    #    third-party request is filed under P1 too (not its own file).
    same_file = None
    for name, recs in by_page.items():
        types = [r["type"] for r in recs]
        if "dom.storageChange" in types and "dom.storageWrite" in types:
            same_file = name
    hook = next((r for r in events if r["type"] == "dom.storageWrite"), None)
    cdp = next((r for r in events if r["type"] == "dom.storageChange"
                and r["payload"]["area"] == "local"), None)
    corr = (same_file and hook and cdp
            and hook["payload"]["key"] == cdp["payload"]["key"]
            and hook["payload"]["value"] == cdp["payload"]["value"]
            and hook.get("stack"))
    print(f"[{'OK' if corr else 'FAIL'}] dual-capture co-located in one page file ({same_file})")
    ok &= bool(corr)

    third_party = next((r for r in events if r.get("payload", {}).get("url", "").startswith("https://ads")), None)
    tp_ok = bool(same_file) and third_party in by_page.get(same_file, [])
    print(f"[{'OK' if tp_ok else 'FAIL'}] third-party request filed under the top page")
    ok &= tp_ok

    print(f"\nsession dir: {sdir}")
    return ok


def main() -> None:
    try:
        sid = asyncio.run(run())
    except OSError:
        print(f"Could not connect to {URL} — is `python server.py` running?")
        sys.exit(2)
    sys.exit(0 if verify(sid) else 1)


if __name__ == "__main__":
    main()
