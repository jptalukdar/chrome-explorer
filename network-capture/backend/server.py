"""WebSocket ingest server — the single serialization point.

Listens on 127.0.0.1:<port> for the browser extension. Assigns a global,
monotonic ``seq`` per session, content-addresses bodies, and appends every event
to an immutable NDJSON log.

Run with::

    python server.py

Message protocol (JSON text frames from the extension):

    { "type": "SESSION_START",  "session_hint": "<iso>_<rand>", "ts": <ms> }
    { "type": "SESSION_RESUME", "session_id": "<id>" }
    { "type": "RECORD",         "payload": { <unified event record> } }
    { "type": "SESSION_END" }
    { "type": "GET_CONFIG" }

Server replies (JSON text frames):

    { "type": "SESSION_ACK", "session_id": "<id>", "config": { ... } }
    { "type": "CONFIG",      "config": { ... } }
    { "type": "ACK",         "seq": <n> }            # periodic, throttled
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from datetime import datetime, timezone

import websockets

import config
from ingest import finalize
from store import SessionStore


def _new_session_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    return f"{stamp}_{secrets.token_hex(2)}"


async def _send(ws, obj: dict) -> None:
    await ws.send(json.dumps(obj, ensure_ascii=False))


async def handle_connection(ws) -> None:
    """One connection == at most one active session at a time."""
    peer = getattr(ws, "remote_address", ("?", 0))
    print(f"[conn] open {peer}")
    store: SessionStore | None = None
    last_ack = 0.0

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            mtype = msg.get("type")

            if mtype == "GET_CONFIG":
                await _send(ws, {"type": "CONFIG", "config": config.CAPTURE_CONFIG})

            elif mtype == "SESSION_START":
                session_id = _new_session_id()
                store = SessionStore(session_id, config.CAPTURE_CONFIG)
                print(f"[session] start {session_id} -> {store.dir}")
                await _send(
                    ws,
                    {
                        "type": "SESSION_ACK",
                        "session_id": session_id,
                        "config": config.CAPTURE_CONFIG,
                    },
                )

            elif mtype == "SESSION_RESUME":
                session_id = msg.get("session_id") or _new_session_id()
                store = SessionStore(session_id, config.CAPTURE_CONFIG)
                print(f"[session] resume {session_id} @ seq>{store.count}")
                await _send(
                    ws,
                    {
                        "type": "SESSION_ACK",
                        "session_id": session_id,
                        "config": config.CAPTURE_CONFIG,
                        "resumed_count": store.count,
                    },
                )

            elif mtype == "RECORD":
                if store is None:
                    # Records before a session is established are dropped on the
                    # floor — the extension always starts a session first.
                    continue
                record = msg.get("payload")
                if not isinstance(record, dict):
                    continue
                finalize(record, store)
                # Throttle acks to ~2/sec so we don't chatter on every record.
                now = time.monotonic()
                if now - last_ack > 0.5:
                    last_ack = now
                    store.flush()
                    await _send(ws, {"type": "ACK", "seq": store.count})

            elif mtype == "SESSION_END":
                if store is not None:
                    store.close()
                    print(f"[session] end {store.session_id} ({store.count} events)")
                    store = None

    except websockets.ConnectionClosed:
        pass
    finally:
        if store is not None:
            store.close()
            print(f"[session] flushed {store.session_id} ({store.count} events)")
        print(f"[conn] close {peer}")


async def main() -> None:
    config.ensure_dirs()
    print(f"Ingest server listening on ws://{config.HOST}:{config.PORT}")
    print(f"Data dir: {config.DATA_DIR}")
    async with websockets.serve(
        handle_connection,
        config.HOST,
        config.PORT,
        max_size=None,  # response bodies can be large; don't cap frame size
        ping_interval=20,
        ping_timeout=20,
    ):
        await asyncio.Future()  # run forever


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nShutting down.")
