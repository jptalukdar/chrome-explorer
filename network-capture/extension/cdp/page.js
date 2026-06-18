// cdp/page.js — CDP Page domain handlers.
//
// Frame navigations define the navigation epochs that anchor "relative to page
// load" reasoning. Every navigated frame gets a fresh navigation_id, recorded in
// the controller so subsequent network/storage records can be tagged with it.

import { makeRecord } from "../events.js";

export async function handlePageEvent(ctrl, source, method, params) {
  switch (method) {
    case "Page.frameNavigated": {
      const frame = params.frame || {};
      const frameId = frame.id || null;
      const navigationId = ctrl.newNavigationId();
      if (frameId) ctrl.setNavigation(frameId, navigationId, frame.url);

      // A top-frame navigation defines the tab's current page; file this and
      // subsequent events (incl. subframes / third parties) under it.
      const isTopFrame = !frame.parentId;
      if (isTopFrame) ctrl.setTopPage(source.tabId, frame.url);

      // Begin tracking IndexedDB/CacheStorage for this frame's origin.
      const origin = frame.securityOrigin || originOf(frame.url);
      if (origin) {
        const s = ctrl.getSession(source);
        ctrl._trackStorageForFrame(s.target, origin).catch(() => {});
      }

      ctrl.emit(makeRecord({
        source: "cdp",
        type: "page.frameNavigated",
        frameId,
        navigationId,
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        payload: {
          url: frame.url,
          securityOrigin: frame.securityOrigin || null,
          mimeType: frame.mimeType || null,
          parentId: frame.parentId || null,
          isTopFrame,
        },
      }));
      break;
    }
  }
}

function originOf(url) {
  try {
    return new URL(url).origin;
  } catch {
    return null;
  }
}
