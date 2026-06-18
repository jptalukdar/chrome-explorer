"""On-disk persistence: page-keyed NDJSON logs + a global content-addressed blob store.

Layout (see config.py):

    data/
      sessions/<session_id>/
        events.ndjson          # INDEX: one `page.ref` record per distinct page (urlstub)
        pages-<urlstub>.ndjson # the actual events for that page (seq-bearing)
        manifest.json          # session metadata + counts + capture config snapshot
      blobs/<ab>/<sha256>      # GLOBAL content-addressed bodies, deduped across sessions

Events are routed to a page file by their top-level page URL (origin + path). The
session's events.ndjson stays small: it is just an index of the pages visited.
The raw logs are treated as immutable (append-only); the graph projection (Phase 2)
is a pure, re-derivable function of them.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from config import BLOBS_DIR, SESSIONS_DIR

PAGE_FILE_PREFIX = "pages-"
PAGE_FILE_SUFFIX = ".ndjson"
_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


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


def page_ref(page_url: str | None) -> tuple[str, str]:
    """Map a top-level page URL to ``(urlstub, page_key)``.

    ``page_key`` is the canonical identity — scheme://netloc + path, with query
    and fragment dropped — so repeated visits to the same path group together.
    ``urlstub`` is a filesystem-safe, readable slug plus a short hash of the key.
    """
    if not page_url:
        return ("_unknown", "")
    try:
        u = urlsplit(page_url)
    except ValueError:
        return ("_unknown", "")
    if not u.netloc:
        return ("_unknown", "")
    page_key = f"{u.scheme}://{u.netloc}{u.path}"
    slug = _SLUG_RE.sub("_", f"{u.netloc}{u.path}").strip("_")[:60] or "page"
    h = hashlib.sha256(page_key.encode("utf-8")).hexdigest()[:8]
    return (f"{slug}_{h}", page_key)


class SessionStore:
    """Owns the files for a single capture session and routes records by page."""

    def __init__(self, session_id: str, config_snapshot: dict[str, Any]):
        self.session_id = session_id
        self.dir = SESSIONS_DIR / session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.dir / "events.ndjson"
        self.manifest_path = self.dir / "manifest.json"

        # The session index (page references) stays open for appends.
        self._index_fh = self.index_path.open("ab")
        # Lazily-opened append handles, keyed by urlstub.
        self._page_fh: dict[str, Any] = {}
        # Pages we've already emitted a `page.ref` for (recovered on resume).
        self.known_pages: set[str] = set()

        self.count = self._recover_state()
        self._init_manifest(config_snapshot)

    # -- lifecycle ---------------------------------------------------------

    def _recover_state(self) -> int:
        """Recover the event count (→ next seq) and known pages from disk.

        The total event count is the sum of line counts across every existing
        ``pages-*.ndjson`` file; that drives gap-free seq across a resume.
        """
        total = 0
        for f in self.dir.glob(f"{PAGE_FILE_PREFIX}*{PAGE_FILE_SUFFIX}"):
            stub = f.name[len(PAGE_FILE_PREFIX):-len(PAGE_FILE_SUFFIX)]
            self.known_pages.add(stub)
            with f.open("rb") as fh:
                for _ in fh:
                    total += 1
        return total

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
            }
        self._flush_manifest()

    def _flush_manifest(self) -> None:
        self.manifest["count"] = self.count
        self.manifest["page_count"] = len(self.known_pages)
        self.manifest["updated_at"] = time.time()
        self.manifest_path.write_text(
            json.dumps(self.manifest, indent=2), encoding="utf-8"
        )

    # -- routing -----------------------------------------------------------

    def _page_handle(self, urlstub: str):
        fh = self._page_fh.get(urlstub)
        if fh is None:
            fh = (self.dir / f"{PAGE_FILE_PREFIX}{urlstub}{PAGE_FILE_SUFFIX}").open("ab")
            self._page_fh[urlstub] = fh
        return fh

    @staticmethod
    def _write_line(fh, obj: dict[str, Any]) -> None:
        fh.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        fh.write(b"\n")

    # -- writing -----------------------------------------------------------

    def append(self, record: dict[str, Any]) -> None:
        """Route one finalized record to its page file, indexing new pages."""
        urlstub, page_key = page_ref(record.get("page_url"))
        record["urlstub"] = urlstub

        # First time we see this page in the session: write an index reference.
        if urlstub not in self.known_pages:
            self.known_pages.add(urlstub)
            self._write_line(self._index_fh, {
                "type": "page.ref",
                "urlstub": urlstub,
                "page_url": record.get("page_url"),
                "page_key": page_key,
                "first_seq": record.get("seq"),
                "session_id": self.session_id,
                "recv_ts": record.get("recv_ts"),
            })

        self._write_line(self._page_handle(urlstub), record)
        self.count += 1

    def next_seq(self) -> int:
        """The seq the *next* appended record will receive (1-based, gap-free)."""
        return self.count + 1

    def flush(self) -> None:
        import os

        for fh in (self._index_fh, *self._page_fh.values()):
            try:
                fh.flush()
                os.fsync(fh.fileno())
            except (OSError, ValueError):
                pass
        self._flush_manifest()

    def close(self) -> None:
        self.flush()
        for fh in (self._index_fh, *self._page_fh.values()):
            try:
                fh.close()
            except OSError:
                pass
        self._page_fh.clear()
