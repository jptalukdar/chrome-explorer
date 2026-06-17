"""Backend configuration for the Browser State Capture ingest server.

All values can be overridden via environment variables so the server can be
pointed at a different port / data directory without editing code.
"""

from __future__ import annotations

import os
from pathlib import Path

# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

HOST = os.environ.get("CAPTURE_HOST", "127.0.0.1")
PORT = int(os.environ.get("CAPTURE_PORT", "8787"))

# ---------------------------------------------------------------------------
# Storage layout
# ---------------------------------------------------------------------------

# Root data directory. Defaults to <backend>/data.
DATA_DIR = Path(os.environ.get("CAPTURE_DATA_DIR", Path(__file__).parent / "data"))
SESSIONS_DIR = DATA_DIR / "sessions"
# Global, content-addressed blob store shared across all sessions (dedup).
BLOBS_DIR = DATA_DIR / "blobs"

# ---------------------------------------------------------------------------
# Capture toggles (sent to the extension during the handshake)
# ---------------------------------------------------------------------------

# These are advisory flags handed back to the extension so capture behavior is
# controlled in one place. The extension reads them from the SESSION_START ack.
CAPTURE_CONFIG = {
    # Record raw cookie values; when False the extension redacts them.
    "captureCookieValues": os.environ.get("CAPTURE_COOKIE_VALUES", "1") != "0",
    # Capture WebSocket frame payloads.
    "captureWebSocketFrames": os.environ.get("CAPTURE_WS_FRAMES", "1") != "0",
    # Max bytes of a WebSocket frame payload to retain (0 = unlimited).
    "maxWebSocketFrameBytes": int(os.environ.get("CAPTURE_WS_MAX_BYTES", "8192")),
    # Max bytes of a response body to retain inline before truncation (0 = unlimited).
    "maxBodyBytes": int(os.environ.get("CAPTURE_MAX_BODY_BYTES", "0")),
}


def ensure_dirs() -> None:
    """Create the on-disk directory skeleton if it does not yet exist."""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    BLOBS_DIR.mkdir(parents=True, exist_ok=True)
