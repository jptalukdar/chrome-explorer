"""
NDJSON output file for one recording session, with size-based rotation.

Filename pattern: {file_prefix}_{YYYYMMDD_HHMMSS}_{sid8}[_partN].ndjson
The file_prefix lets different hosts produce distinguishable files in the same
directory if they ever share one.
"""

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


class SessionFile:
    def __init__(
        self,
        output_dir: str,
        session_id: str,
        max_size_bytes: int,
        flush_interval_ms: int,
        file_prefix: str = "recorder",
    ):
        self.output_dir = Path(output_dir)
        self.session_id = session_id
        self.max_size_bytes = max_size_bytes
        self.flush_interval_ms = flush_interval_ms
        self.file_prefix = file_prefix
        self._lock = threading.Lock()
        self._file = None
        self._current_path = None
        self._part = 0
        self._seq = 0
        self._last_flush = time.monotonic()
        self._open_new_part()

    def _open_new_part(self):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        suffix = f"_part{self._part}" if self._part > 0 else ""
        filename = f"{self.file_prefix}_{ts}_{self.session_id[:8]}{suffix}.ndjson"
        self._current_path = self.output_dir / filename
        self._file = open(self._current_path, "a", encoding="utf-8", buffering=1)
        log.info("Opened %s", self._current_path)

    def write(self, record: dict):
        with self._lock:
            self._seq += 1
            record["_seq"] = self._seq
            line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
            self._file.write(line)
            now = time.monotonic()
            if self.flush_interval_ms == 0 or (now - self._last_flush) * 1000 >= self.flush_interval_ms:
                self._file.flush()
                self._last_flush = now
            if self.max_size_bytes > 0:
                try:
                    size = self._current_path.stat().st_size
                    if size >= self.max_size_bytes:
                        self._file.flush()
                        self._file.close()
                        self._part += 1
                        self._open_new_part()
                except OSError:
                    pass

    def current_path(self) -> str:
        return str(self._current_path) if self._current_path else ""

    def close(self):
        with self._lock:
            if self._file:
                self._file.flush()
                self._file.close()
                self._file = None
                log.info("Closed %s", self._current_path)
