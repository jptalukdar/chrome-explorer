// cdp/attach.js — the CDP controller.
//
// Owns the chrome.debugger attachment, enables the CDP domains, and dispatches
// events to the per-domain handlers. Critically, with Target.setAutoAttach({
// flatten:true }) the events from out-of-process iframes / workers arrive on the
// same chrome.debugger.onEvent stream, distinguished by a `sessionId` in the
// event source. All per-target bookkeeping is therefore keyed by a session key,
// not just tabId.

import { handleNetworkEvent } from "./network.js";
import { handleStorageEvent } from "./storage.js";
import { handlePageEvent } from "./page.js";

const ASYNC_STACK_DEPTH = 32;

export class CdpController {
  constructor(transport) {
    this.transport = transport;
    this.config = {};
    this.attachedTabs = new Set();               // root tabIds we attached to
    this.sessions = new Map();                    // sessionKey -> session state
    this.navByFrame = new Map();                  // frameId -> { navigationId, url }
    this.tabTopPage = new Map();                  // tabId -> top-level page URL
    this._navCounter = 0;
    this._listener = this._onEvent.bind(this);
    this._detachListener = this._onDetach.bind(this);
  }

  setConfig(config) {
    this.config = config || {};
  }

  // -- session bookkeeping ----------------------------------------------

  sessionKey(source) {
    return source.sessionId || `tab:${source.tabId}`;
  }

  getSession(source) {
    const key = this.sessionKey(source);
    let s = this.sessions.get(key);
    if (!s) {
      s = {
        key,
        target: source.sessionId ? { sessionId: source.sessionId } : { tabId: source.tabId },
        tabId: source.tabId,
        requests: new Map(),    // requestId -> entry
        extraInfo: new Map(),   // requestId -> { cookiesSent, cookiesSet }
      };
      this.sessions.set(key, s);
    }
    return s;
  }

  // -- navigation epochs -------------------------------------------------

  newNavigationId() {
    return `N${Date.now().toString(36)}_${(++this._navCounter).toString(36)}`;
  }

  setNavigation(frameId, navigationId, url) {
    this.navByFrame.set(frameId, { navigationId, url });
  }

  navIdForFrame(frameId) {
    const n = this.navByFrame.get(frameId);
    return n ? n.navigationId : null;
  }

  // -- top-level page tracking (for page-keyed storage) ------------------
  // Every event in a tab is filed under that tab's current top-level page, so
  // a page's subframe / third-party activity lands in the same page file.

  setTopPage(tabId, url) {
    if (tabId != null && url) this.tabTopPage.set(tabId, url);
  }

  topPageUrlForTab(tabId) {
    return this.tabTopPage.get(tabId) || null;
  }

  // -- attach / detach ---------------------------------------------------

  installListeners() {
    chrome.debugger.onEvent.addListener(this._listener);
    chrome.debugger.onDetach.addListener(this._detachListener);
  }

  removeListeners() {
    chrome.debugger.onEvent.removeListener(this._listener);
    chrome.debugger.onDetach.removeListener(this._detachListener);
  }

  async attachTab(tabId) {
    if (this.attachedTabs.has(tabId)) return;
    try {
      await chrome.debugger.attach({ tabId }, "1.3");
      this.attachedTabs.add(tabId);
      // Seed the top-level page from the tab's current URL so events that
      // precede the first Page.frameNavigated still get filed under a page.
      try {
        const tab = await chrome.tabs.get(tabId);
        if (tab && tab.url) this.setTopPage(tabId, tab.url);
      } catch { /* tab may be gone */ }
      await this._enableDomains({ tabId });
      // Follow OOPIFs + service/shared workers. waitForDebuggerOnStart lets us
      // enable domains on a child before it runs; we resume it after enabling.
      await this._send({ tabId }, "Target.setAutoAttach", {
        autoAttach: true,
        waitForDebuggerOnStart: true,
        flatten: true,
      });
    } catch (err) {
      // chrome:// pages, the Web Store, etc. cannot be attached. Skip quietly.
      console.warn(`attach tab ${tabId}:`, err && err.message);
    }
  }

  async detachTab(tabId) {
    if (!this.attachedTabs.has(tabId)) return;
    try {
      await chrome.debugger.detach({ tabId });
    } catch { /* tab may be gone */ }
    this.attachedTabs.delete(tabId);
    this.tabTopPage.delete(tabId);
    for (const [key, s] of this.sessions) {
      if (s.tabId === tabId) this.sessions.delete(key);
    }
  }

  async detachAll() {
    for (const tabId of Array.from(this.attachedTabs)) {
      await this.detachTab(tabId);
    }
    this.sessions.clear();
    this.navByFrame.clear();
    this.tabTopPage.clear();
  }

  async _enableDomains(target) {
    // Order matters a little: enable Debugger before setting async depth.
    const tries = [
      ["Network.enable", { enableNetworkExtraInfo: true }],
      ["Page.enable", {}],
      ["DOMStorage.enable", {}],
      ["Runtime.enable", {}],
      ["Debugger.enable", {}],
      ["Debugger.setAsyncCallStackDepth", { maxDepth: ASYNC_STACK_DEPTH }],
    ];
    for (const [method, params] of tries) {
      try {
        await this._send(target, method, params);
      } catch (e) {
        // Some domains are unavailable on worker targets; tolerate per-method.
      }
    }
  }

  async _trackStorageForFrame(target, securityOrigin) {
    if (!securityOrigin || securityOrigin === "://") return;
    for (const method of [
      "Storage.trackIndexedDBForOrigin",
      "Storage.trackCacheStorageForOrigin",
    ]) {
      try {
        await this._send(target, method, { origin: securityOrigin });
      } catch { /* origin may be opaque */ }
    }
  }

  _send(target, method, params = {}) {
    return chrome.debugger.sendCommand(target, method, params);
  }

  // -- event dispatch ----------------------------------------------------

  async _onEvent(source, method, params) {
    // A newly auto-attached child target: enable domains on it, then resume.
    if (method === "Target.attachedToTarget") {
      const childTarget = { sessionId: params.sessionId };
      // Seed session state keyed by the child sessionId.
      this.getSession({ sessionId: params.sessionId, tabId: source.tabId });
      await this._enableDomains(childTarget);
      if (params.waitingForDebugger) {
        try { await this._send(childTarget, "Runtime.runIfWaitingForDebugger", {}); } catch { /* ignore */ }
      }
      return;
    }
    if (method === "Target.detachedFromTarget") {
      this.sessions.delete(this.sessionKey({ sessionId: params.sessionId, tabId: source.tabId }));
      return;
    }

    const domain = method.split(".")[0];
    try {
      if (domain === "Network") {
        await handleNetworkEvent(this, source, method, params);
      } else if (domain === "DOMStorage" || domain === "Storage") {
        await handleStorageEvent(this, source, method, params);
      } else if (domain === "Page") {
        await handlePageEvent(this, source, method, params);
      }
    } catch (e) {
      console.warn(`cdp handler ${method}:`, e && e.message);
    }
  }

  _onDetach(source, reason) {
    if (source.tabId != null) {
      this.attachedTabs.delete(source.tabId);
      for (const [key, s] of this.sessions) {
        if (s.tabId === source.tabId) this.sessions.delete(key);
      }
    }
    if (this.onUserDetach) this.onUserDetach(source, reason);
  }

  // -- emit --------------------------------------------------------------

  emit(record) {
    this.transport.sendRecord(record);
  }
}
