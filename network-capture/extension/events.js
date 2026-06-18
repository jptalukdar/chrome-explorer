// events.js — builds the unified event record shared by every capture source.
//
// The record shape (per the architecture doc); seq / session_id / recv_ts /
// body_hash are filled in server-side, so they are intentionally absent here.
//
//   { source, type, ts_native, frame_id, navigation_id, request_id,
//     stack, payload }

export function makeRecord({
  source,
  type,
  tsNative = null,
  frameId = null,
  navigationId = null,
  requestId = null,
  stack = null,
  pageUrl = null,
  payload = {},
}) {
  const rec = { source, type, payload };
  if (tsNative != null) rec.ts_native = tsNative;
  if (frameId != null) rec.frame_id = frameId;
  if (navigationId != null) rec.navigation_id = navigationId;
  if (requestId != null) rec.request_id = requestId;
  if (stack != null) rec.stack = stack;
  // Top-level page URL the event belongs to; the backend routes by origin+path.
  if (pageUrl != null) rec.page_url = pageUrl;
  return rec;
}
