// popup.js — controls recording and reflects live status.

const $ = (id) => document.getElementById(id);

function render(s) {
  const wsOn = !!s.wsConnected;
  $("wsDot").className = "dot " + (wsOn ? "on" : "off");
  $("wsText").textContent = wsOn ? "connected" : "disconnected";

  const rec = !!s.recording;
  $("recDot").className = "dot " + (rec ? "on" : "off");
  $("recText").textContent = rec ? "recording" : "idle";

  $("startBtn").disabled = rec;
  $("stopBtn").disabled = !rec;
  $("scope").disabled = rec;
  $("serverUrl").disabled = rec;

  if (s.scope) $("scope").value = s.scope;
  if (s.serverUrl) $("serverUrl").value = s.serverUrl;
  $("sid").textContent = s.sessionId || "—";
}

async function refresh() {
  try {
    const s = await chrome.runtime.sendMessage({ type: "GET_STATE" });
    if (s) render(s);
  } catch { /* worker waking up */ }
}

$("startBtn").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({
    type: "START",
    scope: $("scope").value,
    serverUrl: $("serverUrl").value.trim() || undefined,
  });
  setTimeout(refresh, 200);
});

$("stopBtn").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "STOP" });
  setTimeout(refresh, 200);
});

refresh();
setInterval(refresh, 1000);
