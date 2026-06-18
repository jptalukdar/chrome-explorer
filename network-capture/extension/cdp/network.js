// cdp/network.js — CDP Network domain handlers.
//
// Emits unified records for the full request/response cycle and merges the
// ExtraInfo cookie events (which expose HttpOnly cookies the standard events
// redact). Response bodies are sent inline; the server content-addresses them.
//
// Ported from the original recorder's network handling, adapted to emit records.

import { makeRecord } from "../events.js";

const SECURITY_HEADERS = new Set([
  "content-security-policy", "content-security-policy-report-only",
  "strict-transport-security", "referrer-policy",
  "permissions-policy", "cross-origin-opener-policy",
  "cross-origin-embedder-policy", "cross-origin-resource-policy",
  "x-content-type-options", "x-frame-options",
]);

function captureCookieValues(ctrl) {
  return ctrl.config.captureCookieValues !== false;
}

function redact(value, capture) {
  return capture ? value : "[REDACTED]";
}

function parseSetCookie(headerValue, capture) {
  const out = [];
  for (const line of String(headerValue).split("\n")) {
    if (!line.trim()) continue;
    const parts = line.split(";").map((s) => s.trim());
    const [nameVal, ...attrs] = parts;
    const eq = nameVal.indexOf("=");
    const name = eq >= 0 ? nameVal.slice(0, eq).trim() : nameVal;
    const value = eq >= 0 ? nameVal.slice(eq + 1).trim() : "";
    const attrMap = {};
    for (const a of attrs) {
      const [ak, av] = a.split("=");
      attrMap[(ak || "").toLowerCase().trim()] = (av || "").trim();
    }
    out.push({
      name,
      value: redact(value, capture),
      domain: attrMap["domain"] || "",
      path: attrMap["path"] || "/",
      httpOnly: line.toLowerCase().includes("httponly"),
      secure: line.toLowerCase().includes("secure"),
      sameSite: attrMap["samesite"] || "",
    });
  }
  return out;
}

function pickSecurityHeaders(headers) {
  const out = {};
  for (const [k, v] of Object.entries(headers || {})) {
    if (SECURITY_HEADERS.has(k.toLowerCase())) out[k.toLowerCase()] = v;
  }
  return Object.keys(out).length ? out : null;
}

export async function handleNetworkEvent(ctrl, source, method, params) {
  const s = ctrl.getSession(source);
  const reqs = s.requests;
  const extra = s.extraInfo;

  switch (method) {
    case "Network.requestWillBeSent": {
      const frameId = params.frameId || null;
      reqs.set(params.requestId, {
        requestId: params.requestId,
        frameId,
        url: params.request.url,
        timestamp: params.timestamp,
        wallTime: params.wallTime,
        type: params.type,
        response: null,
        encodedDataLength: 0,
      });
      ctrl.emit(makeRecord({
        source: "cdp",
        type: "network.requestWillBeSent",
        tsNative: params.timestamp,
        frameId,
        navigationId: ctrl.navIdForFrame(frameId),
        requestId: params.requestId,
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        // Initiator carries a call stack — free causality data.
        stack: stackFromInitiator(params.initiator),
        payload: {
          url: params.request.url,
          method: params.request.method,
          headers: params.request.headers || {},
          postData: params.request.postData || null,
          resourceType: params.type || null,
          initiator: params.initiator || null,
          redirectResponse: params.redirectResponse || null,
          wallTime: params.wallTime,
        },
      }));
      break;
    }

    case "Network.requestWillBeSentExtraInfo": {
      const capture = captureCookieValues(ctrl);
      const e = extra.get(params.requestId) || {};
      e.cookiesSent = (params.associatedCookies || []).map((ac) => {
        const c = ac.cookie || {};
        return {
          name: c.name || "",
          value: redact(c.value || "", capture),
          domain: c.domain || "",
          path: c.path || "/",
          httpOnly: !!c.httpOnly,
          secure: !!c.secure,
          sameSite: c.sameSite || "",
          blocked: (ac.blockedReasons || []).length > 0,
        };
      });
      extra.set(params.requestId, e);
      break;
    }

    case "Network.responseReceivedExtraInfo": {
      const capture = captureCookieValues(ctrl);
      const e = extra.get(params.requestId) || {};
      const headers = params.headers || {};
      const setCookies = [];
      for (const [k, v] of Object.entries(headers)) {
        if (k.toLowerCase() === "set-cookie") {
          setCookies.push(...parseSetCookie(v, capture));
        }
      }
      if (setCookies.length) e.cookiesSet = setCookies;
      extra.set(params.requestId, e);
      break;
    }

    case "Network.responseReceived": {
      const entry = reqs.get(params.requestId);
      if (!entry) break;
      entry.response = params.response;
      entry.type = params.type || entry.type;
      if (params.frameId) entry.frameId = params.frameId;
      break;
    }

    case "Network.dataReceived": {
      const entry = reqs.get(params.requestId);
      if (entry) entry.encodedDataLength += params.encodedDataLength || 0;
      break;
    }

    case "Network.loadingFinished": {
      const entry = reqs.get(params.requestId);
      if (!entry) break;
      entry.encodedDataLength = params.encodedDataLength || entry.encodedDataLength;
      await emitResponse(ctrl, s, entry, params, false);
      reqs.delete(params.requestId);
      extra.delete(params.requestId);
      break;
    }

    case "Network.loadingFailed": {
      const entry = reqs.get(params.requestId);
      if (!entry) break;
      entry.failed = true;
      entry.errorText = params.errorText;
      await emitResponse(ctrl, s, entry, params, true);
      reqs.delete(params.requestId);
      extra.delete(params.requestId);
      break;
    }

    case "Network.webSocketFrameSent":
    case "Network.webSocketFrameReceived": {
      if (!ctrl.config.captureWebSocketFrames) break;
      let payload = params.response ? params.response.payloadData : "";
      const max = ctrl.config.maxWebSocketFrameBytes || 0;
      let truncated = false;
      if (max > 0 && payload && payload.length > max) {
        payload = payload.slice(0, max);
        truncated = true;
      }
      ctrl.emit(makeRecord({
        source: "cdp",
        type: "network.webSocketFrame",
        tsNative: params.timestamp,
        requestId: params.requestId,
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        payload: {
          direction: method.endsWith("Sent") ? "sent" : "received",
          opcode: params.response ? params.response.opcode : 0,
          data: payload,
          truncated,
        },
      }));
      break;
    }
  }
}

async function emitResponse(ctrl, s, entry, params, failed) {
  const resp = entry.response || {};
  const headers = resp.headers || {};
  let body = null;
  let bodyBase64 = false;

  if (!failed) {
    try {
      const r = await ctrl._send(s.target, "Network.getResponseBody", { requestId: entry.requestId });
      if (r) {
        body = r.body || "";
        bodyBase64 = !!r.base64Encoded;
      }
    } catch { /* body often unavailable (redirects, 204, websockets) */ }
  }

  const merged = ctrl_extraFor(s, entry.requestId);
  const payload = {
    url: entry.url,
    status: resp.status || 0,
    statusText: resp.statusText || "",
    mimeType: resp.mimeType || "",
    protocol: resp.protocol || "",
    remoteIPAddress: resp.remoteIPAddress || "",
    remotePort: resp.remotePort || 0,
    fromDiskCache: !!resp.fromDiskCache,
    encodedDataLength: entry.encodedDataLength || 0,
    resourceType: entry.type || null,
    responseHeaders: headers,
    timing: resp.timing || null,
    failed: !!failed,
    errorText: entry.errorText || null,
  };

  const secHeaders = pickSecurityHeaders(headers);
  if (secHeaders) payload.securityHeaders = secHeaders;
  if (merged.cookiesSent) payload.cookiesSent = merged.cookiesSent;
  if (merged.cookiesSet) payload.cookiesSet = merged.cookiesSet;
  if (body) {
    payload.body = body;
    payload.bodyBase64 = bodyBase64;
  }

  ctrl.emit(makeRecord({
    source: "cdp",
    type: failed ? "network.loadingFailed" : "network.responseReceived",
    tsNative: params.timestamp,
    frameId: entry.frameId,
    navigationId: ctrl.navIdForFrame(entry.frameId),
    requestId: entry.requestId,
    pageUrl: ctrl.topPageUrlForTab(s.tabId),
    payload,
  }));
}

function ctrl_extraFor(s, requestId) {
  return s.extraInfo.get(requestId) || {};
}

function stackFromInitiator(initiator) {
  if (!initiator || !initiator.stack) return null;
  const frames = [];
  let cs = initiator.stack;
  while (cs) {
    for (const f of cs.callFrames || []) {
      frames.push(`${f.url || "<anon>"}:${(f.lineNumber || 0) + 1}:${(f.columnNumber || 0) + 1}`);
    }
    cs = cs.parent;
  }
  return frames.length ? frames : null;
}
