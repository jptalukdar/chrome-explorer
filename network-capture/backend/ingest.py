"""Record finalization: the single serialization point.

Every incoming record passes through :func:`finalize`, which is the only place
that assigns ``seq`` and ``recv_ts`` and content-addresses any inline body. This
guarantees a single, trustworthy global ordering per session.
"""

from __future__ import annotations

import base64
import time
from typing import Any

from store import SessionStore, write_blob


def _extract_body(payload: dict[str, Any]) -> bytes | None:
    """Pull an inline body out of ``payload`` and return it as raw bytes.

    The extension sends ``body`` (string) and ``bodyBase64`` (bool) for response
    bodies, mirroring CDP's ``Network.getResponseBody`` shape. We remove those
    fields from the payload here; the caller replaces them with ``body_hash``.
    """
    if not payload or "body" not in payload:
        return None
    body = payload.pop("body", None)
    is_b64 = payload.pop("bodyBase64", False)
    if body is None or body == "":
        return None
    if is_b64:
        try:
            return base64.b64decode(body)
        except (ValueError, TypeError):
            return body.encode("utf-8", "replace")
    return body.encode("utf-8")


def finalize(record: dict[str, Any], store: SessionStore) -> dict[str, Any]:
    """Stamp ``seq``/``recv_ts``, content-address the body, and persist.

    Mutates and returns ``record`` (also appended to the store's NDJSON log).
    """
    record["seq"] = store.next_seq()
    record["session_id"] = store.session_id
    record["recv_ts"] = time.time()

    payload = record.get("payload")
    if isinstance(payload, dict):
        body = _extract_body(payload)
        if body is not None:
            record["body_hash"] = write_blob(body)

    store.append(record)
    return record
