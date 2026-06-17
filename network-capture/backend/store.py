"""On-disk persistence: session NDJSON logs + a global content-addressed blob store.

Layout (see config.py):

    data/
      sessions/<session_id>/
        events.ndjson      # append-only source of truth (one record per line)
        manifest.json      # session metadata + counts + capture config snapshot
      blobs/<ab>/<sha256>  # GLOBAL content-addressed bodies, deduped across sessions

The raw event log is treated as immutable: records are only ever appended. The
graph projection (Phase 2) is a pure, re-derivable function of this log.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from config import BLOBS_DIR, SESSIONS_DIR


def write_blob(data: bytes) -> str:
    """Content-address ``data`` into the global blob store.

    Returns the hash reference string ``sha256:<hex>``. The blob is written only
    if it is not already present (automatic dedup across the whole corpus).
    """
    digest = hashlib.sha256(data).hexdigest()
    shard = BLOBS_DIR / digest[:2]
    path = shard / digest
    if not path.exists():
        shard.mkdir(parents=True, exist_ok=True)
        # Write to a temp file then atomically rename so a crash never leaves a
        # partially-written blob under its final (content-addressed) name.
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return f"sha256:{digest}"


class SessionStore:
    """Owns the files for a single capture session and appends records to them."""

    def __init__(self, session_id: str, config_snapshot: dict[str, Any]):
        self.session_id = session_id
        self.dir = SESSIONS_DIR / session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.dir / "events.ndjson"
        self.manifest_path = self.dir / "manifest.json"
        # Append in binary so we control encoding/newlines explicitly.
        self._fh = self.events_path.open("ab")
        self.count = self._count_existing_lines()
        self._init_manifest(config_snapshot)

    # -- lifecycle ---------------------------------------------------------

    def _count_existing_lines(self) -> int:
        """Recover the record count (and therefore next seq) for a resumed session."""
        if not self.events_path.exists():
            return 0
        n = 0
        with self.events_path.open("rb") as f:
            for _ in f:
                n += 1
        return n

    def _init_manifest(self, config_snapshot: dict[str, Any]) -> None:
        if self.manifest_path.exists():
            try:
                self.manifest = json.loads(self.manifest_path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError):
                self.manifest = {}
            self.manifest["resumed_at"] = time.time()
        else:
            self.manifest = {
                "session_id": self.session_id,
                "created_at": time.time(),
                "config": config_snapshot,
                "count": self.count,
            }
        self._flush_manifest()

    def _flush_manifest(self) -> None:
        self.manifest["count"] = self.count
        self.manifest["updated_at"] = time.time()
        self.manifest_path.write_text(
            json.dumps(self.manifest, indent=2), encoding="utf-8"
        )

    # -- writing -----------------------------------------------------------

    def append(self, record: dict[str, Any]) -> None:
        """Append one finalized record as a single NDJSON line."""
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        self._fh.write(line.encode("utf-8"))
        self._fh.write(b"\n")
        self.count += 1

    def next_seq(self) -> int:
        """The seq the *next* appended record will receive (1-based, gap-free)."""
        return self.count + 1

    def flush(self) -> None:
        self._fh.flush()
        try:
            import os

            os.fsync(self._fh.fileno())
        except (OSError, ValueError):
            pass
        self._flush_manifest()

    def close(self) -> None:
        self.flush()
        try:
            self._fh.close()
        except OSError:
            pass
