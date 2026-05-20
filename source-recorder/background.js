// Local Source Recorder — service worker
//
// Captures rendered DOM and served HTML of the active tab on demand and streams
// each capture as one NDJSON record through the native messaging port. Nothing
// is stored in IndexedDB, downloads, or chrome.storage beyond an opaque session
// UUID used for SESSION_RESUME after a service-worker restart.

const NATIVE_HOST = 'com.localsourcerecorder.recorder';
const SESSION_KEY = 'sourceRecorderSessionId';
const RECENT_CAP = 20;

// ---------- Native streaming port ----------

class NativeStreamingPort {
  constructor() {
    this.port = null;
    this.seq = 0;
    this.buffer = [];
    this.retries = 0;
    this.outputFile = '';
    this.hostConfig = null;
  }

  connect() {
    try {
      this.port = chrome.runtime.connectNative(NATIVE_HOST);
      this.port.onMessage.addListener((msg) => {
        if (msg.outputFile) this.outputFile = msg.outputFile;
        if (msg.config) this.hostConfig = msg.config;
      });
      this.port.onDisconnect.addListener(() => this._onDisconnect());
      const buffered = this.buffer.splice(0);
      buffered.forEach(m => this.port.postMessage(m));
      this.retries = 0;
      this._postRaw({ type: 'GET_CONFIG', _seq: ++this.seq });
    } catch (e) {
      this.port = null;
      console.warn('NativeMessaging: connect failed', e && e.message);
    }
  }

  _postRaw(msg) {
    if (this.port) {
      try { this.port.postMessage(msg); } catch (e) { /* port died */ }
    }
  }

  send(msg) {
    msg._seq = ++this.seq;
    if (this.port) this._postRaw(msg);
    else this.buffer.push(msg);
  }

  sendRecord(record) { this.send({ type: 'RECORD', payload: record }); }
  startSession(id)  { this.send({ type: 'SESSION_START',  sessionId: id, ts: Date.now() }); }
  resumeSession(id) { this.send({ type: 'SESSION_RESUME', sessionId: id, ts: Date.now() }); }
  endSession()      { this.send({ type: 'SESSION_END' }); }

  _onDisconnect() {
    const err = chrome.runtime.lastError;
    console.warn('NativeMessaging: disconnected', err && err.message);
    this.port = null;
    if (this.retries < 3) {
      this.retries++;
      setTimeout(() => this.connect(), 2000 * this.retries);
    }
  }

  isConnected()    { return this.port !== null; }
  getOutputFile()  { return this.outputFile; }
  getHostConfig()  { return this.hostConfig; }
}

const nativePort = new NativeStreamingPort();
let currentSessionId = null;
const recentCaptures = []; // metadata only — never holds HTML

// ---------- Session lifecycle ----------

async function ensureSession() {
  if (!nativePort.isConnected()) nativePort.connect();
  if (currentSessionId) return;
  const stored = await chrome.storage.local.get(SESSION_KEY);
  if (stored[SESSION_KEY]) {
    currentSessionId = stored[SESSION_KEY];
    nativePort.resumeSession(currentSessionId);
  } else {
    currentSessionId = crypto.randomUUID();
    await chrome.storage.local.set({ [SESSION_KEY]: currentSessionId });
    nativePort.startSession(currentSessionId);
  }
}

// Restore on service-worker wake.
chrome.runtime.onStartup.addListener(() => { nativePort.connect(); });
chrome.runtime.onInstalled.addListener(() => { nativePort.connect(); });
nativePort.connect();

// ---------- CDP helpers ----------

function sendCommand(target, method, params) {
  return new Promise((resolve, reject) => {
    chrome.debugger.sendCommand(target, method, params || {}, (result) => {
      const err = chrome.runtime.lastError;
      if (err) reject(new Error(err.message));
      else resolve(result);
    });
  });
}

function attachDebugger(tabId) {
  return new Promise((resolve, reject) => {
    chrome.debugger.attach({ tabId }, '1.3', () => {
      const err = chrome.runtime.lastError;
      if (err) reject(new Error(err.message));
      else resolve();
    });
  });
}

function detachDebugger(tabId) {
  return new Promise((resolve) => {
    chrome.debugger.detach({ tabId }, () => {
      // Swallow errors — detach must always succeed from the caller's view.
      void chrome.runtime.lastError;
      resolve();
    });
  });
}

// ---------- Capture flow ----------

async function captureCurrentTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab) throw new Error('No active tab');
  if (!tab.url || tab.url.startsWith('chrome://') || tab.url.startsWith('chrome-extension://')) {
    throw new Error('Cannot capture chrome:// or extension pages');
  }

  const target = { tabId: tab.id };
  const cfg = nativePort.getHostConfig() || {};
  const wantRendered = cfg.captureRenderedDom !== false;
  const wantServed = cfg.captureServedHtml !== false;

  let renderedHtml = null;
  let servedHtml = null;

  await attachDebugger(tab.id);
  try {
    await sendCommand(target, 'Page.enable');

    if (wantRendered) {
      const ev = await sendCommand(target, 'Runtime.evaluate', {
        expression: 'document.documentElement.outerHTML',
        returnByValue: true,
      });
      if (ev && ev.result && typeof ev.result.value === 'string') {
        renderedHtml = ev.result.value;
      } else if (ev && ev.exceptionDetails) {
        throw new Error('Runtime.evaluate failed: ' + (ev.exceptionDetails.text || 'unknown'));
      }
    }

    if (wantServed) {
      const tree = await sendCommand(target, 'Page.getResourceTree');
      const frame = tree && tree.frameTree && tree.frameTree.frame;
      if (frame) {
        const rc = await sendCommand(target, 'Page.getResourceContent', {
          frameId: frame.id,
          url: frame.url,
        });
        if (rc && typeof rc.content === 'string') {
          servedHtml = rc.base64Encoded ? atob(rc.content) : rc.content;
        }
      }
    }
  } finally {
    await detachDebugger(tab.id);
  }

  await ensureSession();

  const record = {
    _type: 'page_source',
    _t: new Date().toISOString(),
    tabId: tab.id,
    url: tab.url,
    title: tab.title || '',
    renderedHtml,
    servedHtml,
    renderedSize: renderedHtml === null ? null : renderedHtml.length,
    servedSize: servedHtml === null ? null : servedHtml.length,
  };
  nativePort.sendRecord(record);

  const meta = {
    t: record._t,
    url: record.url,
    title: record.title,
    renderedSize: record.renderedSize,
    servedSize: record.servedSize,
  };
  recentCaptures.unshift(meta);
  if (recentCaptures.length > RECENT_CAP) recentCaptures.length = RECENT_CAP;
  return meta;
}

// ---------- Popup message handlers ----------

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case 'GET_STATE': {
          sendResponse({
            connected: nativePort.isConnected(),
            outputFile: nativePort.getOutputFile(),
            hostConfig: nativePort.getHostConfig(),
            recent: recentCaptures,
            captureCount: recentCaptures.length,
          });
          return;
        }
        case 'CAPTURE_NOW': {
          const meta = await captureCurrentTab();
          sendResponse({ ok: true, meta });
          return;
        }
        case 'RECONNECT': {
          nativePort.connect();
          sendResponse({ ok: true });
          return;
        }
        default:
          sendResponse({ ok: false, error: 'unknown type: ' + msg.type });
      }
    } catch (e) {
      sendResponse({ ok: false, error: e && e.message ? e.message : String(e) });
    }
  })();
  return true;
});
