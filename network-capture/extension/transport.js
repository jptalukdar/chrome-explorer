// transport.js — resilient WebSocket client to the local ingest server.
//
// Mirrors the buffer/drain/reconnect design of the old native-messaging port,
// adapted to a WebSocket. Records are buffered while disconnected and drained on
// (re)connect, so a brief server restart or service-worker wake doesn't lose data
// already queued in memory.

const DEFAULT_URL = "ws://127.0.0.1:8787";
const MAX_BUFFER = 50000; // cap so a long offline stretch can't OOM the worker
const MAX_BACKOFF = 15000;

export class IngestTransport {
  constructor(url = DEFAULT_URL) {
    this.url = url;
    this.ws = null;
    this.buffer = [];
    this.backoff = 1000;
    this.shouldRun = false;
    this.sessionId = null;
    this.config = null;
    // Callbacks (assigned by background).
    this.onSessionAck = null; // (sessionId, config) => void
    this.onStatusChange = null; // (connected: bool) => void
    this._reconnectTimer = null;
  }

  connect() {
    this.shouldRun = true;
    if (this.ws && (this.ws.readyState === WebSocket.OPEN || this.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    try {
      this.ws = new WebSocket(this.url);
    } catch (e) {
      this._scheduleReconnect();
      return;
    }
    this.ws.addEventListener("open", () => {
      this.backoff = 1000;
      this._notifyStatus(true);
      this._drain();
    });
    this.ws.addEventListener("message", (ev) => this._onMessage(ev));
    this.ws.addEventListener("close", () => {
      this._notifyStatus(false);
      this.ws = null;
      if (this.shouldRun) this._scheduleReconnect();
    });
    this.ws.addEventListener("error", () => {
      try { this.ws && this.ws.close(); } catch { /* ignore */ }
    });
  }

  disconnect() {
    this.shouldRun = false;
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
    try { this.ws && this.ws.close(); } catch { /* ignore */ }
    this.ws = null;
  }

  isConnected() {
    return !!this.ws && this.ws.readyState === WebSocket.OPEN;
  }

  _scheduleReconnect() {
    if (this._reconnectTimer || !this.shouldRun) return;
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      this.connect();
    }, this.backoff);
    this.backoff = Math.min(this.backoff * 2, MAX_BACKOFF);
  }

  _notifyStatus(connected) {
    if (this.onStatusChange) {
      try { this.onStatusChange(connected); } catch { /* ignore */ }
    }
  }

  _onMessage(ev) {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "SESSION_ACK") {
      this.sessionId = msg.session_id;
      this.config = msg.config || null;
      if (this.onSessionAck) {
        try { this.onSessionAck(this.sessionId, this.config); } catch { /* ignore */ }
      }
    } else if (msg.type === "CONFIG") {
      this.config = msg.config || null;
    }
    // ACK messages are informational (throttled seq high-water); ignored here.
  }

  _sendRaw(obj) {
    if (this.isConnected()) {
      try {
        this.ws.send(JSON.stringify(obj));
        return true;
      } catch { /* fallthrough to buffer */ }
    }
    return false;
  }

  // -- session control ---------------------------------------------------

  startSession() {
    this.sessionId = null;
    this._enqueue({ type: "SESSION_START", ts: Date.now() });
  }

  resumeSession(sessionId) {
    this._enqueue({ type: "SESSION_RESUME", session_id: sessionId });
  }

  endSession() {
    this._enqueue({ type: "SESSION_END" });
  }

  // -- records -----------------------------------------------------------

  sendRecord(record) {
    this._enqueue({ type: "RECORD", payload: record });
  }

  _enqueue(obj) {
    if (!this._sendRaw(obj)) {
      if (this.buffer.length < MAX_BUFFER) {
        this.buffer.push(obj);
      }
      // else: drop oldest-vs-newest? We drop the new one to preserve session
      // control frames already queued. Overflow is logged once.
      else if (!this._warnedOverflow) {
        this._warnedOverflow = true;
        console.warn("IngestTransport buffer full; dropping records.");
      }
    }
  }

  _drain() {
    if (!this.buffer.length) return;
    const pending = this.buffer;
    this.buffer = [];
    for (const obj of pending) {
      if (!this._sendRaw(obj)) {
        // Connection dropped mid-drain; requeue the rest.
        this.buffer = pending.slice(pending.indexOf(obj)).concat(this.buffer);
        break;
      }
    }
  }
}
