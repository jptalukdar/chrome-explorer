// background.js - Service worker that captures network traffic via the debugger API
// All data is stored locally in IndexedDB. Nothing is ever transmitted off-device.

const DB_NAME = 'NetworkRecorderDB';
const DB_VERSION = 2;
const STORE_REQUESTS = 'requests';
const STORE_NAVIGATIONS = 'navigations';
const STORE_DOMAINS = 'domain_edges';
const STORE_META = 'meta';

// In-memory state for actively-recording tabs
const attachedTabs = new Set();             // tabIds we have debugger attached to
const tabRequests = new Map();              // tabId -> Map<requestId, requestEntry>
const tabPageStartedAt = new Map();         // tabId -> number (ms epoch of first navigation)
const tabPageRef = new Map();               // tabId -> string (current page id reference)

// Extra CDP info keyed by requestId (cookie details from ExtraInfo events)
const tabExtraInfo = new Map();             // tabId -> Map<requestId, {cookiesSent, cookiesSet}>

// Per-page domain accumulation for site_data_domains records
const tabPageDomains = new Map();           // tabId -> Map<pageId, Map<domain, Set<type>>>

let recording = false;

// ---------- IndexedDB helpers ----------

function openDB() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = (e) => {
      const db = e.target.result;
      if (!db.objectStoreNames.contains(STORE_REQUESTS)) {
        const s = db.createObjectStore(STORE_REQUESTS, { keyPath: 'id', autoIncrement: true });
        s.createIndex('tabId', 'tabId', { unique: false });
        s.createIndex('pageId', 'pageId', { unique: false });
        s.createIndex('startedAt', 'startedAt', { unique: false });
      }
      if (!db.objectStoreNames.contains(STORE_NAVIGATIONS)) {
        const s = db.createObjectStore(STORE_NAVIGATIONS, { keyPath: 'id', autoIncrement: true });
        s.createIndex('tabId', 'tabId', { unique: false });
        s.createIndex('startedAt', 'startedAt', { unique: false });
        s.createIndex('pageId', 'pageId', { unique: true });
      }
      if (!db.objectStoreNames.contains(STORE_DOMAINS)) {
        const s = db.createObjectStore(STORE_DOMAINS, { keyPath: 'id', autoIncrement: true });
        s.createIndex('tabId', 'tabId', { unique: false });
        s.createIndex('pageId', 'pageId', { unique: false });
        s.createIndex('startedAt', 'startedAt', { unique: false });
      }
      if (!db.objectStoreNames.contains(STORE_META)) {
        db.createObjectStore(STORE_META, { keyPath: 'key' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function dbPut(store, value) {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(store, 'readwrite');
    const req = tx.objectStore(store).put(value);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function dbGetAll(store) {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(store, 'readonly');
    const req = tx.objectStore(store).getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
}

async function dbClearAll() {
  const db = await openDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction([STORE_REQUESTS, STORE_NAVIGATIONS, STORE_DOMAINS], 'readwrite');
    tx.objectStore(STORE_REQUESTS).clear();
    tx.objectStore(STORE_NAVIGATIONS).clear();
    tx.objectStore(STORE_DOMAINS).clear();
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

let recordingMode = 'capture_all';
let captureParams = true;
let recordingScope = 'all';
let recordingTargetTabId = null;

async function getRecordingState() {
  const s = await chrome.storage.local.get(['recording', 'recordingMode', 'captureParams', 'recordingScope', 'recordingTargetTabId', 'currentSessionId']);
  recordingMode = s.recordingMode || 'capture_all';
  captureParams = s.captureParams !== false;
  recordingScope = s.recordingScope || 'all';
  recordingTargetTabId = s.recordingTargetTabId || null;
  currentSessionId = s.currentSessionId || null;
  return !!s.recording;
}

async function setRecordingState(val, opts = {}) {
  recording = val;
  if (val) {
    recordingMode = opts.mode || 'capture_all';
    captureParams = opts.captureParams !== false;
    recordingScope = opts.scope || 'all';
    recordingTargetTabId = opts.targetTabId || null;
  }
  await chrome.storage.local.set({
    recording: val,
    recordingMode,
    captureParams,
    recordingScope,
    recordingTargetTabId,
    currentSessionId,
  });
}

// ---------- Page id helper ----------

function makePageId(tabId) {
  const id = `page_${tabId}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  tabPageRef.set(tabId, id);
  return id;
}

// ---------- Native messaging streaming ----------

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
      this.port = chrome.runtime.connectNative('com.localnetworkrecorder.recorder');
      this.port.onMessage.addListener((msg) => {
        if (msg.outputFile) this.outputFile = msg.outputFile;
        if (msg.config) this.hostConfig = msg.config;
      });
      this.port.onDisconnect.addListener(() => this._onDisconnect());
      // Drain buffered messages
      const buffered = this.buffer.splice(0);
      buffered.forEach(m => this.port.postMessage(m));
      this.retries = 0;
      // Request config from host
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
    if (this.port) {
      this._postRaw(msg);
    } else {
      this.buffer.push(msg);
    }
  }

  sendRecord(record) {
    this.send({ type: 'RECORD', payload: record });
  }

  startSession(id) {
    this.send({ type: 'SESSION_START', sessionId: id, ts: Date.now() });
  }

  resumeSession(id) {
    this.send({ type: 'SESSION_RESUME', sessionId: id, ts: Date.now() });
  }

  endSession() {
    this.send({ type: 'SESSION_END' });
  }

  _onDisconnect() {
    const err = chrome.runtime.lastError;
    console.warn('NativeMessaging: disconnected', err && err.message);
    this.port = null;
    if (this.retries < 3) {
      this.retries++;
      setTimeout(() => this.connect(), 2000 * this.retries);
    }
  }

  isConnected() {
    return this.port !== null;
  }

  getOutputFile() {
    return this.outputFile;
  }

  getHostConfig() {
    return this.hostConfig;
  }
}

const nativePort = new NativeStreamingPort();
let currentSessionId = null;

// ---------- Helper: parse Permissions-Policy header ----------

function parsePermissionsPolicy(headerValue) {
  if (!headerValue) return null;
  const result = {};
  // Format: "camera=(), microphone=(self), geolocation=*"
  const parts = headerValue.split(',').map(p => p.trim());
  for (const part of parts) {
    const m = part.match(/^([a-z0-9\-]+)\s*=\s*(.*)$/i);
    if (!m) continue;
    const feature = m[1];
    const val = m[2].trim();
    if (val === '()' || val === '') result[feature] = 'none';
    else if (val === '*') result[feature] = '*';
    else result[feature] = val.replace(/[()]/g, '').trim() || 'self';
  }
  return Object.keys(result).length > 0 ? result : null;
}

// ---------- Helper: redact cookie value ----------

function cookieValue(val, capture) {
  return capture ? val : '[REDACTED]';
}

// ---------- Debugger attach / detach ----------

async function attachToTab(tabId) {
  if (attachedTabs.has(tabId)) return;
  try {
    await chrome.debugger.attach({ tabId }, '1.3');
    attachedTabs.add(tabId);
    tabRequests.set(tabId, new Map());
    tabExtraInfo.set(tabId, new Map());
    // enableNetworkExtraInfo: true surfaces httpOnly cookies via ExtraInfo events
    await chrome.debugger.sendCommand({ tabId }, 'Network.enable', { enableNetworkExtraInfo: true });
    await chrome.debugger.sendCommand({ tabId }, 'Page.enable');
    // Connect native port on first successful attach
    if (!nativePort.isConnected()) {
      nativePort.connect();
    }
  } catch (err) {
    // Some tabs (chrome:// pages, the Web Store, etc.) cannot be attached. Silently skip.
    console.warn(`Could not attach to tab ${tabId}:`, err && err.message);
  }
}

async function detachFromTab(tabId) {
  if (!attachedTabs.has(tabId)) return;
  try {
    await chrome.debugger.detach({ tabId });
  } catch (e) {
    // Tab might already be gone
  }
  attachedTabs.delete(tabId);
  tabRequests.delete(tabId);
  tabExtraInfo.delete(tabId);
  tabPageStartedAt.delete(tabId);
  tabPageRef.delete(tabId);
  tabPageDomains.delete(tabId);
}

async function attachToAllTabs() {
  if (recordingScope === 'current' && recordingTargetTabId != null) {
    await attachToTab(recordingTargetTabId);
    return;
  }
  const tabs = await chrome.tabs.query({});
  for (const t of tabs) {
    if (t.id != null && t.url && !t.url.startsWith('chrome://') && !t.url.startsWith('edge://') && !t.url.startsWith('chrome-extension://')) {
      await attachToTab(t.id);
    }
  }
}

async function detachFromAllTabs() {
  const ids = Array.from(attachedTabs);
  for (const id of ids) {
    await detachFromTab(id);
  }
}

// ---------- Network event handler ----------

chrome.debugger.onEvent.addListener(async (source, method, params) => {
  if (!recording) return;
  const tabId = source.tabId;
  if (tabId == null) return;
  const tabMap = tabRequests.get(tabId);
  if (!tabMap) return;

  switch (method) {
    case 'Network.requestWillBeSent': {
      const pageId = tabPageRef.get(tabId) || makePageId(tabId);

      // Accumulate site-data domains
      const domain = hostnameOf(params.request.url);
      if (domain) {
        if (!tabPageDomains.has(tabId)) tabPageDomains.set(tabId, new Map());
        const pageMap = tabPageDomains.get(tabId);
        if (!pageMap.has(pageId)) pageMap.set(pageId, new Map());
        const domMap = pageMap.get(pageId);
        if (!domMap.has(domain)) domMap.set(domain, new Set());
        const resourceType = (params.type || 'other').toLowerCase();
        domMap.get(domain).add(resourceType);
      }

      if (recordingMode === 'collect_domains') {
        const toDomain = hostnameOf(params.request.url);
        let fromDomain = 'unknown';
        if (params.initiator && params.initiator.url) {
          fromDomain = hostnameOf(params.initiator.url);
        }
        await dbPut(STORE_DOMAINS, {
          tabId, pageId, startedAt: Date.now(),
          fromDomain, toDomain, method: params.request.method, failed: false
        });
        break; // do not store full request
      }

      const entry = {
        requestId: params.requestId,
        pageId,
        request: params.request,         // { url, method, headers, postData, ... }
        timestamp: params.timestamp,     // monotonic seconds (CDP)
        wallTime: params.wallTime,       // epoch seconds
        initiator: params.initiator,
        type: params.type,
        redirectResponse: params.redirectResponse,
        response: null,
        responseBody: null,
        responseBodyBase64: false,
        timing: null,
        finished: false,
        failed: false,
        errorText: null,
        encodedDataLength: 0,
      };
      tabMap.set(params.requestId, entry);
      break;
    }

    // Cookie details including httpOnly (requires enableNetworkExtraInfo: true)
    case 'Network.requestWillBeSentExtraInfo': {
      const extraMap = tabExtraInfo.get(tabId);
      if (!extraMap) break;
      if (!extraMap.has(params.requestId)) extraMap.set(params.requestId, {});
      const extra = extraMap.get(params.requestId);
      extra.cookiesSent = (params.associatedCookies || []).map(ac => {
        const c = ac.cookie || {};
        const capture = nativePort.getHostConfig()?.captureCookieValues !== false;
        return {
          name: c.name || '',
          value: cookieValue(c.value || '', capture),
          domain: c.domain || '',
          path: c.path || '/',
          httpOnly: !!c.httpOnly,
          secure: !!c.secure,
          sameSite: c.sameSite || '',
          blocked: (ac.blockedReasons || []).length > 0,
        };
      });
      break;
    }

    case 'Network.responseReceivedExtraInfo': {
      const extraMap = tabExtraInfo.get(tabId);
      if (!extraMap) break;
      if (!extraMap.has(params.requestId)) extraMap.set(params.requestId, {});
      const extra = extraMap.get(params.requestId);
      // Parse Set-Cookie headers (including httpOnly ones not visible in normal responseReceived)
      const setCookieHeaders = [];
      const headers = params.headers || {};
      for (const [k, v] of Object.entries(headers)) {
        if (k.toLowerCase() === 'set-cookie') {
          const capture = nativePort.getHostConfig()?.captureCookieValues !== false;
          for (const cookieLine of v.split('\n')) {
            const parts = cookieLine.split(';').map(s => s.trim());
            const [nameVal, ...attrs] = parts;
            const eqIdx = nameVal.indexOf('=');
            const name = eqIdx >= 0 ? nameVal.slice(0, eqIdx).trim() : nameVal;
            const value = eqIdx >= 0 ? nameVal.slice(eqIdx + 1).trim() : '';
            const attrMap = {};
            for (const a of attrs) {
              const [ak, av] = a.split('=');
              attrMap[(ak || '').toLowerCase().trim()] = (av || '').trim();
            }
            setCookieHeaders.push({
              name,
              value: cookieValue(value, capture),
              domain: attrMap['domain'] || '',
              path: attrMap['path'] || '/',
              httpOnly: cookieLine.toLowerCase().includes('httponly'),
              secure: cookieLine.toLowerCase().includes('secure'),
              sameSite: attrMap['samesite'] || '',
            });
          }
        }
      }
      extra.cookiesSet = setCookieHeaders;
      break;
    }

    case 'Network.responseReceived': {
      const entry = tabMap.get(params.requestId);
      if (!entry) return;
      entry.response = params.response;     // { status, statusText, headers, mimeType, ... }
      entry.timing = params.response.timing;
      entry.type = params.type || entry.type;
      break;
    }

    case 'Network.dataReceived': {
      const entry = tabMap.get(params.requestId);
      if (!entry) return;
      entry.encodedDataLength += params.encodedDataLength || 0;
      break;
    }

    case 'Network.loadingFinished': {
      const entry = tabMap.get(params.requestId);
      if (!entry) return;
      entry.finished = true;
      entry.endTimestamp = params.timestamp;
      entry.encodedDataLength = params.encodedDataLength || entry.encodedDataLength;

      // Try to grab the response body. This can fail for many reasons (redirects, no content,
      // websocket frames, blocked by CORS internals); we just record what we can.
      try {
        const body = await chrome.debugger.sendCommand(
          { tabId },
          'Network.getResponseBody',
          { requestId: params.requestId }
        );
        if (body) {
          entry.responseBody = body.body || '';
          entry.responseBodyBase64 = !!body.base64Encoded;
        }
      } catch (e) {
        // Body not available, that's fine - record without it.
      }

      // TLS certificate details for HTTPS requests
      const protocol = entry.response ? (entry.response.protocol || '') : '';
      if (protocol.startsWith('h') && entry.response && entry.response.securityState !== 'insecure') {
        try {
          const certInfo = await chrome.debugger.sendCommand(
            { tabId },
            'Network.getCertificate',
            { requestId: params.requestId }
          );
          if (certInfo && certInfo.tableNames) {
            entry.tlsCert = certInfo.tableNames;
          } else if (certInfo) {
            entry.tlsCert = certInfo;
          }
        } catch (e) {
          // Certificate info not available for this request
        }
      }

      await persistEntry(tabId, entry);
      tabMap.delete(params.requestId);
      // Clean up extra info
      const extraMap = tabExtraInfo.get(tabId);
      if (extraMap) extraMap.delete(params.requestId);
      break;
    }

    case 'Network.loadingFailed': {
      const entry = tabMap.get(params.requestId);
      if (!entry) return;
      entry.failed = true;
      entry.errorText = params.errorText;
      entry.endTimestamp = params.timestamp;
      await persistEntry(tabId, entry);
      tabMap.delete(params.requestId);
      const extraMap = tabExtraInfo.get(tabId);
      if (extraMap) extraMap.delete(params.requestId);
      break;
    }

    case 'Network.webSocketFrameSent':
    case 'Network.webSocketFrameReceived': {
      const hostCfg = nativePort.getHostConfig();
      if (!hostCfg || !hostCfg.captureWebSocketFrames) break;
      const pageId = tabPageRef.get(tabId);
      if (!pageId) break;
      let payload = params.response ? params.response.payloadData : '';
      const maxBytes = hostCfg.maxWebSocketFrameBytes || 4096;
      let truncated = false;
      if (maxBytes > 0 && payload && payload.length > maxBytes) {
        payload = payload.slice(0, maxBytes);
        truncated = true;
      }
      const wsRecord = {
        _type: 'websocket_frame',
        _t: new Date().toISOString(),
        direction: method === 'Network.webSocketFrameSent' ? 'sent' : 'received',
        tabId,
        pageId,
        requestId: params.requestId,
        timestamp: params.timestamp,
        opcode: params.response ? params.response.opcode : 0,
        payload,
        truncated,
      };
      nativePort.sendRecord(wsRecord);
      break;
    }

    case 'Page.frameNavigated': {
      // Only treat top-frame navigations as new pages
      if (params.frame && !params.frame.parentId) {
        const oldPageId = tabPageRef.get(tabId);

        // Emit site_data_domains summary for the page we're leaving
        if (oldPageId) {
          const hostCfg = nativePort.getHostConfig();
          if (!hostCfg || hostCfg.captureSiteDataDomains !== false) {
            emitSiteDataDomains(tabId, oldPageId, nativePort);
          }
        }

        const pageId = makePageId(tabId);
        tabPageStartedAt.set(tabId, Date.now());
        const navRecord = {
          pageId,
          tabId,
          url: params.frame.url,
          startedAt: Date.now(),
          title: null,
        };
        await dbPut(STORE_NAVIGATIONS, navRecord);

        // Parse Permissions-Policy header if we have access to frame response headers
        // (Available via entry.response.headers on the Document request in persistEntry)
      }
      break;
    }
  }
});

function hostnameOf(url) {
  try { return new URL(url).hostname; } catch { return url; }
}

function emitSiteDataDomains(tabId, pageId, port) {
  const tabMap = tabPageDomains.get(tabId);
  if (!tabMap) return;
  const domMap = tabMap.get(pageId);
  if (!domMap || domMap.size === 0) return;

  const tabMap2 = tabRequests.get(tabId);
  // Try to get the page URL from the in-memory navigation ref (best effort)
  const domains = [];
  for (const [domain, types] of domMap.entries()) {
    domains.push({ domain, types: Array.from(types) });
  }
  // Determine first-party domain from first domain entry that appears as 'document' type
  const firstParty = domains.find(d => d.types.includes('document'))?.domain || '';
  const thirdPartyCount = firstParty
    ? domains.filter(d => d.domain !== firstParty).length
    : 0;

  const record = {
    _type: 'site_data_domains',
    _t: new Date().toISOString(),
    tabId,
    pageId,
    domains,
    firstPartyDomain: firstParty,
    thirdPartyCount,
  };
  port.sendRecord(record);
  // Remove accumulated data for this page
  tabMap.delete(pageId);
}

async function persistEntry(tabId, entry) {
  if (recordingMode === 'capture_requests') {
    if (!captureParams) {
      try {
        const u = new URL(entry.request.url);
        u.search = '';
        entry.request.url = u.toString();
      } catch { }
      entry.request.postData = null;
    }
    entry.request.headers = {};
    entry.response = null;
    entry.timing = null;
    entry.responseBody = null;
    entry.responseBodyBase64 = false;
  }

  const record = {
    tabId,
    pageId: entry.pageId,
    startedAt: entry.wallTime ? Math.round(entry.wallTime * 1000) : Date.now(),
    url: entry.request.url,
    method: entry.request.method,
    requestHeaders: entry.request.headers || {},
    postData: entry.request.postData || null,
    status: entry.response ? entry.response.status : 0,
    statusText: entry.response ? entry.response.statusText : '',
    responseHeaders: entry.response ? (entry.response.headers || {}) : {},
    mimeType: entry.response ? entry.response.mimeType : '',
    fromCache: entry.response ? !!entry.response.fromDiskCache : false,
    protocol: entry.response ? entry.response.protocol : '',
    remoteIPAddress: entry.response ? entry.response.remoteIPAddress : '',
    remotePort: entry.response ? entry.response.remotePort : 0,
    timing: entry.timing || null,
    encodedDataLength: entry.encodedDataLength || 0,
    durationMs: entry.endTimestamp && entry.timestamp
      ? Math.max(0, (entry.endTimestamp - entry.timestamp) * 1000)
      : 0,
    type: entry.type || '',
    initiator: entry.initiator || null,
    failed: !!entry.failed,
    errorText: entry.errorText || null,
    responseBody: entry.responseBody,
    responseBodyBase64: entry.responseBodyBase64,
  };

  // TLS certificate details
  if (entry.tlsCert) {
    record._tlsCert = entry.tlsCert;
  }

  // Cookie details from ExtraInfo events
  const extraMap = tabExtraInfo.get(tabId);
  if (extraMap) {
    const extra = extraMap.get(entry.requestId);
    if (extra) {
      if (extra.cookiesSent) record._cookiesSent = extra.cookiesSent;
      if (extra.cookiesSet) record._cookiesSet = extra.cookiesSet;
    }
  }

  // Security headers extraction
  if (entry.response && entry.response.headers) {
    const h = entry.response.headers;
    const secHeaders = {};
    const picks = [
      'content-security-policy', 'content-security-policy-report-only',
      'strict-transport-security', 'referrer-policy',
      'permissions-policy', 'cross-origin-opener-policy',
      'cross-origin-embedder-policy', 'cross-origin-resource-policy',
      'x-content-type-options', 'x-frame-options',
    ];
    for (const [k, v] of Object.entries(h)) {
      if (picks.includes(k.toLowerCase())) {
        secHeaders[k.toLowerCase()] = v;
      }
    }
    if (Object.keys(secHeaders).length > 0) {
      record._securityHeaders = secHeaders;
    }

    // Parse Permissions-Policy on main document requests
    if (entry.type === 'Document') {
      const ppHeader = Object.entries(h).find(([k]) => k.toLowerCase() === 'permissions-policy');
      if (ppHeader) {
        const parsed = parsePermissionsPolicy(ppHeader[1]);
        if (parsed) record._permissionsPolicy = parsed;
      }
      // If this is the main document, also update the navigation record with permissions policy
      if (record._permissionsPolicy) {
        try {
          const all = await dbGetAll(STORE_NAVIGATIONS);
          const nav = all.find(n => n.pageId === entry.pageId);
          if (nav) {
            nav._permissionsPolicy = record._permissionsPolicy;
            await dbPut(STORE_NAVIGATIONS, nav);
            // Stream updated nav record
            nativePort.sendRecord({ _type: 'navigation_update', ...nav });
          }
        } catch (e) { /* ignore */ }
      }
    }
  }

  await dbPut(STORE_REQUESTS, record);

  // Stream to disk via native messaging
  nativePort.sendRecord({ _type: 'request', _t: new Date().toISOString(), ...record });
}

// ---------- Tab lifecycle: attach to new tabs while recording ----------

chrome.tabs.onCreated.addListener(async (tab) => {
  if (recording && tab.id != null) {
    if (recordingScope === 'current') return; // Do not attach to new tabs if restricted to current
    // Wait a tick for the URL to settle
    setTimeout(() => attachToTab(tab.id), 50);
  }
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  await detachFromTab(tabId);
});

chrome.tabs.onUpdated.addListener(async (tabId, info, tab) => {
  if (recording && info.status === 'loading' && tab.url &&
    !tab.url.startsWith('chrome://') && !tab.url.startsWith('chrome-extension://')) {
    if (recordingScope === 'current' && tabId !== recordingTargetTabId) return;
    await attachToTab(tabId);
  }
});

// Capture page titles via webNavigation - useful for the navigations log
chrome.webNavigation.onCompleted.addListener(async (details) => {
  if (!recording) return;
  if (details.frameId !== 0) return; // top frame only
  try {
    const tab = await chrome.tabs.get(details.tabId);
    // Update the most recent navigation for this tab with the page title
    const all = await dbGetAll(STORE_NAVIGATIONS);
    const candidates = all.filter(n => n.tabId === details.tabId).sort((a, b) => b.startedAt - a.startedAt);
    if (candidates[0] && !candidates[0].title) {
      candidates[0].title = tab.title || '';
      await dbPut(STORE_NAVIGATIONS, candidates[0]);
      nativePort.sendRecord({ _type: 'navigation_update', ...candidates[0] });
    }
  } catch (e) { /* tab gone */ }
});

// If the user manually detaches via the DevTools yellow bar
chrome.debugger.onDetach.addListener((source, reason) => {
  if (source.tabId != null) {
    attachedTabs.delete(source.tabId);
    tabRequests.delete(source.tabId);
    tabExtraInfo.delete(source.tabId);
  }
  if (reason === 'canceled_by_user' && recording) {
    // User clicked "Cancel" on the debugging banner; stop recording entirely
    setRecordingState(false);
    nativePort.endSession();
  }
});

// ---------- Message handlers from popup ----------

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        case 'GET_STATE': {
          const r = await getRecordingState();
          recording = r;
          const reqs = await dbGetAll(STORE_REQUESTS);
          const navs = await dbGetAll(STORE_NAVIGATIONS);
          const domains = await dbGetAll(STORE_DOMAINS);
          sendResponse({
            recording: r,
            recordingMode,
            captureParams,
            recordingScope,
            requestCount: reqs.length + domains.length,
            navigationCount: navs.length,
          });
          return;
        }
        case 'START': {
          const mode = msg.mode || 'capture_all';
          const scope = msg.scope || 'all';
          const captureP = msg.captureParams !== false;
          const targetTabId = msg.targetTabId || null;
          currentSessionId = crypto.randomUUID();
          await setRecordingState(true, { mode, scope, captureParams: captureP, targetTabId });
          if (!nativePort.isConnected()) nativePort.connect();
          nativePort.startSession(currentSessionId);
          await attachToAllTabs();
          sendResponse({ ok: true });
          return;
        }
        case 'STOP': {
          await setRecordingState(false);
          await detachFromAllTabs();
          nativePort.endSession();
          currentSessionId = null;
          sendResponse({ ok: true });
          return;
        }
        case 'CLEAR': {
          await dbClearAll();
          sendResponse({ ok: true });
          return;
        }
        case 'GET_NAVIGATIONS': {
          const navs = await dbGetAll(STORE_NAVIGATIONS);
          navs.sort((a, b) => b.startedAt - a.startedAt);
          sendResponse({ navigations: navs });
          return;
        }
        case 'GET_REQUESTS_FOR_PAGE': {
          const all = await dbGetAll(STORE_REQUESTS);
          const filtered = all.filter(r => r.pageId === msg.pageId);
          filtered.sort((a, b) => a.startedAt - b.startedAt);
          sendResponse({ requests: filtered });
          return;
        }
        case 'GET_DOMAINS_FOR_PAGE': {
          const all = await dbGetAll(STORE_DOMAINS);
          const filtered = all.filter(r => r.pageId === msg.pageId);
          filtered.sort((a, b) => a.startedAt - b.startedAt);
          sendResponse({ domains: filtered });
          return;
        }
        case 'NATIVE_STATUS': {
          sendResponse({
            connected: nativePort.isConnected(),
            sessionId: currentSessionId,
            outputFile: nativePort.getOutputFile(),
          });
          return;
        }
        case 'EXPORT_DATA': {
          if (recordingMode === 'collect_domains') {
            const domains = await dbGetAll(STORE_DOMAINS);
            const navs = await dbGetAll(STORE_NAVIGATIONS);
            const filteredDomains = msg.pageId ? domains.filter(r => r.pageId === msg.pageId) : domains;
            const filteredNavs = msg.pageId ? navs.filter(n => n.pageId === msg.pageId) : navs;

            let csv = 'timestamp,source_domain,target_domain\n';
            for (const d of filteredDomains) {
              const dt = new Date(d.startedAt).toISOString();
              let fDom = d.fromDomain;
              if (fDom === 'unknown') {
                const nav = filteredNavs.find(n => n.pageId === d.pageId);
                if (nav) fDom = hostnameOf(nav.url);
              }
              csv += `${dt},${fDom},${d.toDomain}\n`;
            }
            sendResponse({ content: csv, type: 'text/csv', filename: `domains-${msg.pageId || 'all'}.csv` });
            return;
          }
          if (recordingMode === 'capture_requests' && !captureParams) {
            const requests = await dbGetAll(STORE_REQUESTS);
            const filteredReqs = msg.pageId ? requests.filter(r => r.pageId === msg.pageId) : requests;
            const navs = await dbGetAll(STORE_NAVIGATIONS);

            const arr = filteredReqs.map(r => {
              const nav = navs.find(n => n.pageId === r.pageId);
              return {
                url: r.url,
                time: new Date(r.startedAt).toISOString(),
                page: nav ? nav.url : ''
              };
            });
            sendResponse({ content: arr, type: 'application/json', filename: `requests-${msg.pageId || 'all'}.json` });
            return;
          }

          const har = await buildHar(msg.pageId || null);
          sendResponse({ content: har, type: 'application/json', filename: `network-${msg.pageId || 'all'}.har` });
          return;
        }
      }
    } catch (e) {
      sendResponse({ error: String(e && e.message || e) });
    }
  })();
  return true; // async sendResponse
});

// ---------- HAR builder (HAR 1.2 spec) ----------

function headersToHar(obj) {
  if (!obj) return [];
  return Object.entries(obj).map(([name, value]) => ({ name, value: String(value) }));
}

function queryFromUrl(url) {
  try {
    const u = new URL(url);
    return Array.from(u.searchParams.entries()).map(([name, value]) => ({ name, value }));
  } catch {
    return [];
  }
}

function postDataToHar(req) {
  if (!req.postData) return undefined;
  const ct = (req.requestHeaders && (req.requestHeaders['Content-Type'] || req.requestHeaders['content-type'])) || '';
  const out = { mimeType: ct || 'application/octet-stream', text: req.postData };
  if (ct.includes('application/x-www-form-urlencoded')) {
    try {
      const params = new URLSearchParams(req.postData);
      out.params = Array.from(params.entries()).map(([name, value]) => ({ name, value }));
    } catch { /* ignore */ }
  }
  return out;
}

function timingsToHar(timing, durationMs) {
  // CDP timing values are offsets in milliseconds from requestTime, with -1 meaning "not applicable".
  if (!timing) {
    return { send: 0, wait: durationMs > 0 ? durationMs : 0, receive: 0 };
  }
  const t = timing;
  const blocked = Math.max(-1, t.dnsStart >= 0 ? t.dnsStart : 0);
  const dns = (t.dnsEnd >= 0 && t.dnsStart >= 0) ? (t.dnsEnd - t.dnsStart) : -1;
  const connect = (t.connectEnd >= 0 && t.connectStart >= 0) ? (t.connectEnd - t.connectStart) : -1;
  const ssl = (t.sslEnd >= 0 && t.sslStart >= 0) ? (t.sslEnd - t.sslStart) : -1;
  const send = (t.sendEnd >= 0 && t.sendStart >= 0) ? (t.sendEnd - t.sendStart) : 0;
  const wait = (t.receiveHeadersEnd >= 0 && t.sendEnd >= 0) ? (t.receiveHeadersEnd - t.sendEnd) : 0;
  const receive = Math.max(0, durationMs - (t.receiveHeadersEnd >= 0 ? t.receiveHeadersEnd : 0));
  return {
    blocked: blocked >= 0 ? blocked : -1,
    dns,
    connect,
    ssl,
    send: send >= 0 ? send : 0,
    wait: wait >= 0 ? wait : 0,
    receive: receive >= 0 ? receive : 0,
  };
}

async function buildHar(pageIdFilter) {
  const requests = await dbGetAll(STORE_REQUESTS);
  const navigations = await dbGetAll(STORE_NAVIGATIONS);

  const filteredReqs = pageIdFilter ? requests.filter(r => r.pageId === pageIdFilter) : requests;
  const filteredNavs = pageIdFilter ? navigations.filter(n => n.pageId === pageIdFilter) : navigations;

  const pages = filteredNavs.map(n => ({
    startedDateTime: new Date(n.startedAt).toISOString(),
    id: n.pageId,
    title: n.title || n.url || '',
    pageTimings: { onContentLoad: -1, onLoad: -1 },
  }));

  // Make sure every request's pageId has a matching <page> entry
  const pageIds = new Set(pages.map(p => p.id));
  for (const r of filteredReqs) {
    if (r.pageId && !pageIds.has(r.pageId)) {
      pages.push({
        startedDateTime: new Date(r.startedAt).toISOString(),
        id: r.pageId,
        title: '(no navigation captured)',
        pageTimings: { onContentLoad: -1, onLoad: -1 },
      });
      pageIds.add(r.pageId);
    }
  }

  const entries = filteredReqs.map(r => {
    const reqHeaders = headersToHar(r.requestHeaders);
    const respHeaders = headersToHar(r.responseHeaders);
    const bodyText = r.responseBody || '';
    const bodySize = r.responseBodyBase64
      ? Math.floor(bodyText.length * 3 / 4) // base64 -> raw bytes (approx)
      : (bodyText ? new TextEncoder().encode(bodyText).length : 0);

    return {
      pageref: r.pageId || undefined,
      startedDateTime: new Date(r.startedAt).toISOString(),
      time: r.durationMs || 0,
      request: {
        method: r.method || 'GET',
        url: r.url,
        httpVersion: r.protocol || 'HTTP/1.1',
        cookies: [],
        headers: reqHeaders,
        queryString: queryFromUrl(r.url),
        postData: postDataToHar(r),
        headersSize: -1,
        bodySize: r.postData ? new TextEncoder().encode(r.postData).length : 0,
      },
      response: {
        status: r.status || 0,
        statusText: r.statusText || '',
        httpVersion: r.protocol || 'HTTP/1.1',
        cookies: [],
        headers: respHeaders,
        content: {
          size: bodySize,
          mimeType: r.mimeType || '',
          text: bodyText || undefined,
          encoding: r.responseBodyBase64 ? 'base64' : undefined,
        },
        redirectURL: '',
        headersSize: -1,
        bodySize: r.encodedDataLength || bodySize || 0,
      },
      cache: {},
      timings: timingsToHar(r.timing, r.durationMs || 0),
      serverIPAddress: r.remoteIPAddress || '',
      _resourceType: r.type || '',
      _initiator: r.initiator || undefined,
      _fromCache: r.fromCache || undefined,
      _failed: r.failed || undefined,
      _errorText: r.errorText || undefined,
      _tlsCert: r._tlsCert || undefined,
      _cookiesSent: r._cookiesSent || undefined,
      _cookiesSet: r._cookiesSet || undefined,
      _securityHeaders: r._securityHeaders || undefined,
      _permissionsPolicy: r._permissionsPolicy || undefined,
    };
  });

  return {
    log: {
      version: '1.2',
      creator: { name: 'Local Network Recorder', version: '1.0.0' },
      browser: { name: 'Chrome', version: '' },
      pages,
      entries,
    },
  };
}

// ---------- Init on service worker startup ----------

(async () => {
  recording = await getRecordingState();
  if (recording) {
    // Re-attach if the service worker was restarted mid-recording
    if (!nativePort.isConnected()) nativePort.connect();
    if (currentSessionId) nativePort.resumeSession(currentSessionId);
    await attachToAllTabs();
  }
})();
