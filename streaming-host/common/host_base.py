"""
BaseHost — shared native-messaging host loop.

Each extension has its own thin entrypoint in hosts/ that instantiates BaseHost
with extension-specific defaults and a config file path. Chrome spawns one host
process per extension's connectNative() call, so multiple BaseHost instances
across the suite run as independent OS processes with no shared state.

Message protocol (unchanged from the original network-recorder host):
  PING                              -> PONG
  GET_CONFIG                        -> CONFIG (merged defaults + on-disk config)
  SESSION_START {sessionId}         -> SESSION_STARTED {outputFile}
  SESSION_RESUME {sessionId}        -> SESSION_RESUMED {outputFile}
  SESSION_END                       -> SESSION_ENDED
  RECORD {payload}                  -> {ok: true}  (writes NDJSON line)
"""

import json
import logging
import sys
import time
from pathlib import Path

from common.native_messaging import read_message, write_message
from common.session_file import SessionFile

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

BASE_DEFAULTS = {
    "maxFileSizeMb": 100,
    "flushIntervalMs": 500,
}


class BaseHost:
    def __init__(
        self,
        *,
        default_config: dict,
        config_path: Path,
        file_prefix: str,
        host_name: str,
    ):
        self.host_name = host_name
        self.file_prefix = file_prefix
        self.config_path = Path(config_path)
        self._defaults = {**BASE_DEFAULTS, **default_config}
        self.config = self._load_config()
        self._config_mtime = self._get_config_mtime()
        self._session: SessionFile | None = None
        self._session_id: str | None = None

    def _load_config(self) -> dict:
        cfg = dict(self._defaults)
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                overrides = json.load(f)
            cfg.update(overrides)
        except FileNotFoundError:
            log.warning("[%s] config file not found at %s — using defaults",
                        self.host_name, self.config_path)
        except json.JSONDecodeError as e:
            log.error("[%s] config is invalid JSON: %s — using defaults",
                      self.host_name, e)
        cfg["outputDir"] = str(Path(cfg["outputDir"]).expanduser().resolve())
        return cfg

    def _get_config_mtime(self) -> float:
        try:
            return self.config_path.stat().st_mtime
        except OSError:
            return 0.0

    def _maybe_reload_config(self):
        try:
            mtime = self._get_config_mtime()
            if mtime != self._config_mtime:
                self.config = self._load_config()
                self._config_mtime = mtime
                log.info("[%s] config reloaded", self.host_name)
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
            file_prefix=self.file_prefix,
        )

    def _close_session(self):
        if self._session:
            self._session.close()
            self._session = None
            self._session_id = None

    def _resume_session(self, session_id: str):
        if self._session_id == session_id and self._session:
            log.info("[%s] resuming existing session %s", self.host_name, session_id)
            return
        log.info("[%s] resuming session %s (new file part)", self.host_name, session_id)
        self._open_session(session_id)

    def handle(self, msg: dict) -> dict:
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
                log.warning("[%s] RECORD received but no session open — dropping", self.host_name)
                return {"ok": False, "error": "no active session", "_seq": seq}
            self._session.write(payload)
            return {"ok": True, "_seq": seq}

        log.warning("[%s] unknown message type: %s", self.host_name, msg_type)
        return {"ok": False, "error": f"unknown type: {msg_type}", "_seq": seq}

    def run(self):
        log.info("[%s] host started. Config: %s", self.host_name, self.config_path)
        log.info("[%s] output directory: %s", self.host_name, self.config["outputDir"])
        while True:
            try:
                msg = read_message(sys.stdin)
                if msg is None:
                    log.info("[%s] stdin closed — exiting", self.host_name)
                    break
                ack = self.handle(msg)
                write_message(sys.stdout, ack)
            except KeyboardInterrupt:
                break
            except Exception as e:
                log.exception("[%s] unhandled error: %s", self.host_name, e)
                try:
                    write_message(sys.stdout, {"ok": False, "error": str(e)})
                except Exception:
                    pass
        self._close_session()
        log.info("[%s] host stopped", self.host_name)
