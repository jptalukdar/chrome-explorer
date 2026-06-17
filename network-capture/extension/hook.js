// hook.js — MAIN-world page hook (runs in the page's own JS context).
//
// Monkeypatches storage / cookie / IndexedDB *writes* and, for each one, captures
// the responsible call stack + a page-relative timestamp. This is the "perpetrator"
// half of the dual capture: CDP records the authoritative *fact* of a change, this
// records *who* caused it. Records are posted to the page window where the isolated
// bridge.js relays them to the background.
//
// Stays dormant until the bridge sends a control message enabling it, so an
// idle (not-recording) page pays essentially nothing.

(() => {
  // Guard against double-injection (manifest content_script + scripting.executeScript).
  if (window.__bscHooked) return;
  window.__bscHooked = true;

  const TAG = "__bsc__"; // message marker shared with bridge.js
  let enabled = false;

  // Receive enable/disable control from the bridge.
  window.addEventListener("message", (e) => {
    if (e.source !== window) return;
    const d = e.data;
    if (!d || d[TAG] !== true || d.dir !== "bridge->hook") return;
    if (d.control && typeof d.control.enabled === "boolean") {
      enabled = d.control.enabled;
    }
  });

  function parseStack(raw) {
    if (!raw) return [];
    const frames = [];
    for (const line of raw.split("\n")) {
      // Match "...(http://host/app.js:128:14)" or "... http://host/app.js:128:14"
      const m = line.match(/(?:at\s+)?.*?((?:https?|chrome-extension|blob|file):\/\/[^\s)]+):(\d+):(\d+)/);
      if (m) {
        frames.push(`${m[1]}:${m[2]}:${m[3]}`);
      }
    }
    // Drop the first frame(s) that point back into this hook file.
    return frames.filter((f) => !f.includes("hook.js"));
  }

  function emit(type, payload) {
    if (!enabled) return;
    const raw = new Error().stack;
    payload.stack = parseStack(raw);
    payload.raw_stack = raw;
    window.postMessage(
      {
        [TAG]: true,
        dir: "hook->bridge",
        record: {
          source: "hook",
          type,
          ts_native: performance.now(),
          payload,
        },
      },
      "*"
    );
  }

  // -- localStorage / sessionStorage -------------------------------------
  // Storage.prototype methods are shared by both window.localStorage and
  // window.sessionStorage; resolve which area `this` is at call time.
  function areaOf(store) {
    try {
      if (store === window.localStorage) return "local";
      if (store === window.sessionStorage) return "session";
    } catch { /* access can throw in sandboxed frames */ }
    return "unknown";
  }

  const proto = window.Storage && window.Storage.prototype;
  if (proto) {
    const _set = proto.setItem;
    const _remove = proto.removeItem;
    const _clear = proto.clear;
    proto.setItem = function (key, value) {
      emit("dom.storageWrite", { area: areaOf(this), op: "set", key: String(key), value: String(value) });
      return _set.apply(this, arguments);
    };
    proto.removeItem = function (key) {
      emit("dom.storageWrite", { area: areaOf(this), op: "remove", key: String(key) });
      return _remove.apply(this, arguments);
    };
    proto.clear = function () {
      emit("dom.storageWrite", { area: areaOf(this), op: "clear" });
      return _clear.apply(this, arguments);
    };
  }

  // -- document.cookie ----------------------------------------------------
  try {
    const desc = Object.getOwnPropertyDescriptor(Document.prototype, "cookie");
    if (desc && desc.configurable && desc.set && desc.get) {
      Object.defineProperty(Document.prototype, "cookie", {
        configurable: true,
        enumerable: desc.enumerable,
        get() {
          return desc.get.call(this);
        },
        set(val) {
          const s = String(val);
          const name = s.split("=")[0].trim();
          emit("dom.cookieWrite", { area: "cookie", op: "set", key: name, value: s });
          return desc.set.call(this, val);
        },
      });
    }
  } catch { /* some environments lock this down */ }

  // -- IndexedDB writes ---------------------------------------------------
  const idbProto = window.IDBObjectStore && window.IDBObjectStore.prototype;
  if (idbProto) {
    for (const op of ["put", "add", "delete"]) {
      const orig = idbProto[op];
      if (typeof orig !== "function") continue;
      idbProto[op] = function (value, key) {
        let storeName, dbName;
        try {
          storeName = this.name;
          dbName = this.transaction && this.transaction.db && this.transaction.db.name;
        } catch { /* detached */ }
        emit("idb.write", {
          area: "indexeddb",
          op,
          db: dbName,
          store: storeName,
          key: op === "delete" ? safeStr(value) : safeStr(key),
        });
        return orig.apply(this, arguments);
      };
    }
  }

  function safeStr(v) {
    if (v === undefined) return undefined;
    try {
      return typeof v === "object" ? JSON.stringify(v) : String(v);
    } catch {
      return String(v);
    }
  }
})();
