// bridge.js — ISOLATED-world content script.
//
// Relays MAIN-world hook records (received via window.postMessage) to the
// background service worker, and propagates recording state back to the hook so
// it only does work while a session is active.

(() => {
  if (window.__bscBridged) return;
  window.__bscBridged = true;

  const TAG = "__bsc__"; // must match hook.js

  function setHookEnabled(enabled) {
    window.postMessage({ [TAG]: true, dir: "bridge->hook", control: { enabled } }, "*");
  }

  // Hook -> background.
  window.addEventListener("message", (e) => {
    if (e.source !== window) return;
    const d = e.data;
    if (!d || d[TAG] !== true || d.dir !== "hook->bridge" || !d.record) return;
    try {
      chrome.runtime.sendMessage({ type: "HOOK_RECORD", record: d.record });
    } catch {
      // Service worker may be asleep / context invalidated; drop silently.
    }
  });

  // Background -> hook (recording state changes pushed from background).
  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "CAPTURE_STATE") {
      setHookEnabled(!!msg.recording);
    }
  });

  // On load, ask the background whether we're already recording (covers frames
  // that load mid-session).
  try {
    chrome.runtime.sendMessage({ type: "GET_RECORDING" }, (resp) => {
      if (chrome.runtime.lastError) return;
      if (resp && resp.recording) setHookEnabled(true);
    });
  } catch { /* no-op */ }
})();
