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


def records():
    """The events a real session would send, in order."""
    return [
        {"source": "cdp", "type": "page.frameNavigated", "frame_id": "F1",
         "navigation_id": "N1", "payload": {"url": "http://127.0.0.1:9000/", "isTopFrame": True}},
        {"source": "cdp", "type": "network.requestWillBeSent", "frame_id": "F1",
         "navigation_id": "N1", "request_id": "R1",
         "payload": {"url": "http://127.0.0.1:9000/data.json", "method": "GET"}},
        {"source": "cdp", "type": "network.responseReceived", "frame_id": "F1",
         "navigation_id": "N1", "request_id": "R1",
         "payload": {"url": "http://127.0.0.1:9000/data.json", "status": 200,
                     "body": '{"message":"hello"}', "bodyBase64": False}},
        # Second identical body -> must dedup to the same blob hash.
        {"source": "cdp", "type": "network.responseReceived", "frame_id": "F1",
         "navigation_id": "N1", "request_id": "R2",
         "payload": {"url": "http://127.0.0.1:9000/data2.json", "status": 200,
                     "body": '{"message":"hello"}', "bodyBase64": False}},
        # CDP authoritative fact of a localStorage change...
        {"source": "cdp", "type": "dom.storageChange",
         "payload": {"area": "local", "op": "set", "key": "bsc_ls_key", "value": "ls-value-1"}},
        # ...and the MAIN-world hook (perpetrator) of the same change.
        {"source": "hook", "type": "dom.storageWrite", "ts_native": 1234.5,
         "stack": ["http://127.0.0.1:9000/:42:7"],
         "payload": {"area": "local", "op": "set", "key": "bsc_ls_key", "value": "ls-value-1",
                     "stack": ["http://127.0.0.1:9000/:42:7"]}},
        {"source": "hook", "type": "dom.cookieWrite",
         "payload": {"area": "cookie", "op": "set", "key": "bsc_test", "value": "bsc_test=hello"}},
        {"source": "hook", "type": "idb.write",
         "payload": {"area": "indexeddb", "op": "put", "db": "bsc_db", "store": "items", "key": "1"}},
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


def verify(sid: str) -> bool:
    path = config.SESSIONS_DIR / sid / "events.ndjson"
    lines = [json.loads(x) for x in path.read_text("utf-8").splitlines()]
    ok = True

    seqs = [r["seq"] for r in lines]
    gapless = seqs == list(range(1, len(seqs) + 1))
    print(f"[{'OK' if gapless else 'FAIL'}] seq gap-free 1..{len(seqs)}: {seqs}")
    ok &= gapless

    bodies = [r for r in lines if r.get("body_hash")]
    deduped = len(bodies) == 2 and bodies[0]["body_hash"] == bodies[1]["body_hash"]
    print(f"[{'OK' if deduped else 'FAIL'}] identical bodies dedup: {bodies[0]['body_hash'] if bodies else None}")
    ok &= deduped

    blob = config.BLOBS_DIR / bodies[0]["body_hash"].split(":")[1][:2] / bodies[0]["body_hash"].split(":")[1]
    blob_ok = blob.exists()
    print(f"[{'OK' if blob_ok else 'FAIL'}] blob written to store: {blob}")
    ok &= blob_ok

    hook = next((r for r in lines if r["type"] == "dom.storageWrite"), None)
    cdp = next((r for r in lines if r["type"] == "dom.storageChange"), None)
    corr = (hook and cdp
            and hook["payload"]["key"] == cdp["payload"]["key"]
            and hook["payload"]["value"] == cdp["payload"]["value"]
            and hook.get("stack"))
    print(f"[{'OK' if corr else 'FAIL'}] localStorage dual-capture correlates (key+value, stack present)")
    ok &= bool(corr)

    print(f"\nlog: {path}")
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
