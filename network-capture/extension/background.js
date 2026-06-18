// background.js — service-worker orchestrator (ES module).
//
// Wires the CDP controller and the MAIN-world hook bridge into a single
// WebSocket stream to the local ingest server. Owns recording lifecycle, tab
// attachment, and survival across service-worker restarts.

import { IngestTransport } from "./transport.js";
import { CdpController } from "./cdp/attach.js";
import { makeRecord } from "./events.js";

const DEFAULT_SERVER_URL = "ws://127.0.0.1:8787";

const transport = new IngestTransport(DEFAULT_SERVER_URL);
const controller = new CdpController(transport);
controller.installListeners();

// In-memory mirror of persisted state.
let state = {
  recording: false,
  scope: "all",        // 'all' | 'current'
  targetTabId: null,
  sessionId: null,
  serverUrl: DEFAULT_SERVER_URL,
  wsConnected: false,
};

// -- transport callbacks ------------------------------------------------

transport.onSessionAck = (sessionId, config) => {
  state.sessionId = sessionId;
  controller.setConfig(config || {});
  persist();
};

transport.onStatusChange = (connected) => {
  state.wsConnected = connected;
  // No persist needed for transient connection status.
};

// When the user dismisses the debugging banner, stop everything.
controller.onUserDetach = (source, reason) => {
  if (reason === "canceled_by_user" && state.recording) {
    stopRecording();
  }
};

// -- persistence --------------------------------------------------------

async function loadState() {
  const s = await chrome.storage.local.get([
    "recording", "scope", "targetTabId", "sessionId", "serverUrl",
  ]);
  state.recording = !!s.recording;
  state.scope = s.scope || "all";
  state.targetTabId = s.targetTabId || null;
  state.sessionId = s.sessionId || null;
  state.serverUrl = s.serverUrl || DEFAULT_SERVER_URL;
  transport.url = state.serverUrl;
  return state.recording;
}

function persist() {
  chrome.storage.local.set({
    recording: state.recording,
    scope: state.scope,
    targetTabId: state.targetTabId,
    sessionId: state.sessionId,
    serverUrl: state.serverUrl,
  });
}

// -- tab attachment helpers --------------------------------------------

function isAttachable(url) {
  return !!url && /^https?:|^file:|^about:blank/.test(url) &&
    !url.startsWith("chrome://") && !url.startsWith("edge://") &&
    !url.startsWith("chrome-extension://");
}

async function attachInScope() {
  if (state.scope === "current" && state.targetTabId != null) {
    await controller.attachTab(state.targetTabId);
    return;
  }
  const tabs = await chrome.tabs.query({});
  for (const t of tabs) {
    if (t.id != null && isAttachable(t.url)) await controller.attachTab(t.id);
  }
}

// Inject hook + bridge into already-open tabs (static content scripts only run
// on future navigations).
async function injectExistingTabs() {
  const tabs = state.scope === "current" && state.targetTabId != null
    ? [await chrome.tabs.get(state.targetTabId).catch(() => null)].filter(Boolean)
    : await chrome.tabs.query({});
  for (const t of tabs) {
    if (t.id == null || !isAttachable(t.url)) continue;
    try {
      await chrome.scripting.executeScript({
        target: { tabId: t.id, allFrames: true },
        world: "MAIN",
        files: ["hook.js"],
      });
      await chrome.scripting.executeScript({
        target: { tabId: t.id, allFrames: true },
        world: "ISOLATED",
        files: ["bridge.js"],
      });
    } catch { /* restricted page; skip */ }
  }
}

async function broadcastCaptureState(recording) {
  const tabs = await chrome.tabs.query({});
  for (const t of tabs) {
    if (t.id == null) continue;
    chrome.tabs.sendMessage(t.id, { type: "CAPTURE_STATE", recording }).catch(() => {});
  }
}

// -- lifecycle ----------------------------------------------------------

async function startRecording({ scope = "all", targetTabId = null } = {}) {
  state.recording = true;
  state.scope = scope;
  state.targetTabId = targetTabId;
  state.sessionId = null;
  persist();

  transport.connect();
  transport.startSession();

  await attachInScope();
  await injectExistingTabs();
  await broadcastCaptureState(true);
}

async function stopRecording() {
  state.recording = false;
  persist();
  await broadcastCaptureState(false);
  await controller.detachAll();
  transport.endSession();
  // Keep the socket open briefly so the SESSION_END frame flushes, then close.
  setTimeout(() => transport.disconnect(), 500);
}

// -- tab lifecycle listeners -------------------------------------------

chrome.tabs.onCreated.addListener((tab) => {
  if (!state.recording || tab.id == null) return;
  if (state.scope === "current") return;
  setTimeout(() => controller.attachTab(tab.id), 50);
});

chrome.tabs.onUpdated.addListener((tabId, info, tab) => {
  if (!state.recording) return;
  if (info.status !== "loading" || !isAttachable(tab.url)) return;
  if (state.scope === "current" && tabId !== state.targetTabId) return;
  controller.attachTab(tabId);
});

chrome.tabs.onRemoved.addListener((tabId) => {
  controller.detachTab(tabId);
});

// -- messages -----------------------------------------------------------

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  (async () => {
    try {
      switch (msg.type) {
        // From the isolated bridge: a hook (perpetrator) record.
        case "HOOK_RECORD": {
          if (!state.recording) return sendResponse({ ok: false });
          const r = msg.record || {};
          const tabId = sender.tab ? sender.tab.id : null;
          const rec = makeRecord({
            source: "hook",
            type: r.type || "dom.storageWrite",
            tsNative: r.ts_native ?? null,
            stack: (r.payload && r.payload.stack) || null,
            // File the perpetrator record under the same top-level page as its
            // CDP fact. Fall back to the frame's own URL if the tab isn't tracked.
            pageUrl: controller.topPageUrlForTab(tabId) || sender.url || null,
            payload: {
              ...(r.payload || {}),
              tabId,
              chromeFrameId: sender.frameId ?? null,
              frameUrl: sender.url || null,
            },
          });
          transport.sendRecord(rec);
          return sendResponse({ ok: true });
        }

        // From the bridge on load: should the hook be active?
        case "GET_RECORDING":
          return sendResponse({ recording: state.recording });

        // From the popup.
        case "GET_STATE":
          return sendResponse({
            recording: state.recording,
            scope: state.scope,
            sessionId: state.sessionId,
            wsConnected: transport.isConnected(),
            serverUrl: state.serverUrl,
          });

        case "START": {
          if (msg.serverUrl) {
            state.serverUrl = msg.serverUrl;
            transport.url = msg.serverUrl;
            persist();
          }
          let targetTabId = null;
          if (msg.scope === "current") {
            const [active] = await chrome.tabs.query({ active: true, currentWindow: true });
            targetTabId = active ? active.id : null;
          }
          await startRecording({ scope: msg.scope || "all", targetTabId });
          return sendResponse({ ok: true });
        }

        case "STOP":
          await stopRecording();
          return sendResponse({ ok: true });

        case "SET_SERVER_URL":
          state.serverUrl = msg.serverUrl || DEFAULT_SERVER_URL;
          transport.url = state.serverUrl;
          persist();
          return sendResponse({ ok: true });
      }
    } catch (e) {
      sendResponse({ error: String((e && e.message) || e) });
    }
  })();
  return true; // async sendResponse
});

// -- service-worker resume ---------------------------------------------

(async () => {
  const wasRecording = await loadState();
  if (wasRecording) {
    transport.connect();
    if (state.sessionId) transport.resumeSession(state.sessionId);
    else transport.startSession();
    await attachInScope();
    await broadcastCaptureState(true);
  }
})();
