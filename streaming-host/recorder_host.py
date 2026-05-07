#!/usr/bin/env python3
"""
Local Network Recorder — Native Messaging Host

Receives JSON messages from the Chrome extension via stdin (Chrome native messaging
wire format: 4-byte little-endian length prefix followed by UTF-8 JSON) and writes
each captured record as one line of NDJSON to a local file.

Configuration is read from config.json in the same directory as this script.
Edit config.json to change output directory, file rotation size, and capture flags.
No CLI arguments are used — all settings live in config.json.
"""

import sys
import os
import json
import struct
import threading
import time
import logging
from datetime import datetime, timezone
from pathlib import Path

# ---------- Logging (stderr so it doesn't interfere with the stdio protocol) ----------

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

# ---------- Config ----------

SCRIPT_DIR = Path(__file__).parent
CONFIG_PATH = SCRIPT_DIR / "config.json"

DEFAULT_CONFIG = {
    "outputDir": "~/LocalNetworkRecorder",
    "maxFileSizeMb": 100,
    "flushIntervalMs": 500,
    "captureResponseBodies": True,
    "captureWebSocketFrames": True,
    "maxWebSocketFrameBytes": 4096,
    "captureTlsCerts": True,
    "captureCookies": True,
    "captureCookieValues": False,
    "capturePermissions": True,
    "captureSiteDataDomains": True,
    "captureConsole": False,
    "screenshotOnNavigation": False,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            overrides = json.load(f)
        cfg.update(overrides)
    except FileNotFoundError:
        log.warning("config.json not found, using defaults")
    except json.JSONDecodeError as e:
        log.error("config.json is invalid JSON: %s — using defaults", e)
    cfg["outputDir"] = str(Path(cfg["outputDir"]).expanduser().resolve())
    return cfg


# ---------- Native messaging wire format ----------

def read_message(stream):
    """Read one Chrome native messaging message from stream. Returns dict or None on EOF."""
    raw_len = stream.buffer.read(4)
    if len(raw_len) < 4:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    raw_msg = stream.buffer.read(msg_len)
    if len(raw_msg) < msg_len:
        return None
    return json.loads(raw_msg.decode("utf-8"))


def write_message(stream, obj):
    """Write one Chrome native messaging message to stream."""
    encoded = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    stream.buffer.write(struct.pack("<I", len(encoded)))
    stream.buffer.write(encoded)
    stream.buffer.flush()


# ---------- File management ----------

class SessionFile:
    """Manages a single open NDJSON output file for one recording session."""

    def __init__(self, output_dir: str, session_id: str, max_size_bytes: int, flush_interval_ms: int):
        self.output_dir = Path(output_dir)
        self.session_id = session_id
        self.max_size_bytes = max_size_bytes
        self.flush_interval_ms = flush_interval_ms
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
        filename = f"recorder_{ts}_{self.session_id[:8]}{suffix}.ndjson"
        self._current_path = self.output_dir / filename
        self._file = open(self._current_path, "a", encoding="utf-8", buffering=1)
        log.info("Opened %s", self._current_path)

    def write(self, record: dict):
        with self._lock:
            self._seq += 1
            record["_seq"] = self._seq
            line = json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n"
            self._file.write(line)
            # Periodic flush
            now = time.monotonic()
            if self.flush_interval_ms == 0 or (now - self._last_flush) * 1000 >= self.flush_interval_ms:
                self._file.flush()
                self._last_flush = now
            # Size-based rotation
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


# ---------- Main host loop ----------

class RecorderHost:
    def __init__(self):
        self.config = load_config()
        self._config_mtime = self._get_config_mtime()
        self._session: SessionFile | None = None
        self._session_id: str | None = None

    def _get_config_mtime(self) -> float:
        try:
            return CONFIG_PATH.stat().st_mtime
        except OSError:
            return 0.0

    def _maybe_reload_config(self):
        try:
            mtime = self._get_config_mtime()
            if mtime != self._config_mtime:
                self.config = load_config()
                self._config_mtime = mtime
                log.info("Config reloaded")
        except OSError:
            pass

    def _open_session(self, session_id: str):
        if self._session:
            self._session.close()
        self._session_id = session_id
        max_bytes = int(self.config.get("maxFileSizeMb", 100) * 1024 * 1024)
        flush_ms = int(self.config.get("flushIntervalMs", 500))
        self._session = SessionFile(
            output_dir=self.config["outputDir"],
            session_id=session_id,
            max_size_bytes=max_bytes,
            flush_interval_ms=flush_ms,
        )

    def _close_session(self):
        if self._session:
            self._session.close()
            self._session = None
            self._session_id = None

    def _resume_session(self, session_id: str):
        if self._session_id == session_id and self._session:
            log.info("Resuming existing session %s", session_id)
            return
        # Service worker restarted; open a new file (appended with same session id)
        log.info("Resuming session %s (new file part)", session_id)
        self._open_session(session_id)

    def handle(self, msg: dict) -> dict:
        """Dispatch one message. Returns the ACK to send back."""
        self._maybe_reload_config()
        msg_type = msg.get("type", "")
        seq = msg.get("_seq", 0)

        if msg_type == "PING":
            return {"ok": True, "type": "PONG", "_seq": seq}

        if msg_type == "GET_CONFIG":
            return {"ok": True, "type": "CONFIG", "config": self.config, "_seq": seq}

        if msg_type == "SESSION_START":
            sid = msg.get("sessionId", f"unknown_{int(time.time())}")
            self._open_session(sid)
            return {
                "ok": True,
                "type": "SESSION_STARTED",
                "sessionId": sid,
                "outputFile": self._session.current_path() if self._session else "",
                "_seq": seq,
            }

        if msg_type == "SESSION_RESUME":
            sid = msg.get("sessionId", f"unknown_{int(time.time())}")
            self._resume_session(sid)
            return {
                "ok": True,
                "type": "SESSION_RESUMED",
                "sessionId": sid,
                "outputFile": self._session.current_path() if self._session else "",
                "_seq": seq,
            }

        if msg_type == "SESSION_END":
            self._close_session()
            return {"ok": True, "type": "SESSION_ENDED", "_seq": seq}

        if msg_type == "RECORD":
            payload = msg.get("payload")
            if payload is None:
                return {"ok": False, "error": "missing payload", "_seq": seq}
            if self._session is None:
                log.warning("RECORD received but no session open — dropping record")
                return {"ok": False, "error": "no active session", "_seq": seq}
            self._session.write(payload)
            return {"ok": True, "_seq": seq}

        log.warning("Unknown message type: %s", msg_type)
        return {"ok": False, "error": f"unknown type: {msg_type}", "_seq": seq}

    def run(self):
        log.info("Recorder host started. Config: %s", CONFIG_PATH)
        log.info("Output directory: %s", self.config["outputDir"])
        while True:
            try:
                msg = read_message(sys.stdin)
                if msg is None:
                    log.info("stdin closed — exiting")
                    break
                ack = self.handle(msg)
                write_message(sys.stdout, ack)
            except KeyboardInterrupt:
                break
            except Exception as e:
                log.exception("Unhandled error: %s", e)
                try:
                    write_message(sys.stdout, {"ok": False, "error": str(e)})
                except Exception:
                    pass
        self._close_session()
        log.info("Recorder host stopped")


if __name__ == "__main__":
    RecorderHost().run()
