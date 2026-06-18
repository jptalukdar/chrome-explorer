// cdp/storage.js — CDP DOMStorage + Storage domain handlers.
//
// DOMStorage gives the authoritative *fact* of every localStorage/sessionStorage
// change (the matching "who did it" comes from the MAIN-world hook). The Storage
// domain surfaces IndexedDB and CacheStorage list/content updates.

import { makeRecord } from "../events.js";

export async function handleStorageEvent(ctrl, source, method, params) {
  switch (method) {
    // -- DOMStorage: local / session ------------------------------------
    case "DOMStorage.domStorageItemAdded":
    case "DOMStorage.domStorageItemUpdated":
    case "DOMStorage.domStorageItemRemoved":
    case "DOMStorage.domStorageItemsCleared": {
      const id = params.storageId || {};
      const op = method === "DOMStorage.domStorageItemRemoved" ? "remove"
        : method === "DOMStorage.domStorageItemsCleared" ? "clear"
        : "set";
      ctrl.emit(makeRecord({
        source: "cdp",
        type: "dom.storageChange",
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        payload: {
          area: id.isLocalStorage ? "local" : "session",
          origin: id.securityOrigin || "",
          op,
          key: params.key !== undefined ? params.key : null,
          value: params.newValue !== undefined ? params.newValue : null,
          oldValue: params.oldValue !== undefined ? params.oldValue : null,
        },
      }));
      break;
    }

    // -- Storage: IndexedDB --------------------------------------------
    case "Storage.indexedDBListUpdated":
    case "Storage.indexedDBContentUpdated": {
      ctrl.emit(makeRecord({
        source: "cdp",
        type: "storage.indexedDBUpdated",
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        payload: {
          area: "indexeddb",
          origin: params.origin || "",
          databaseName: params.databaseName || null,
          objectStoreName: params.objectStoreName || null,
          list: method.endsWith("ListUpdated"),
        },
      }));
      break;
    }

    // -- Storage: CacheStorage -----------------------------------------
    case "Storage.cacheStorageListUpdated":
    case "Storage.cacheStorageContentUpdated": {
      ctrl.emit(makeRecord({
        source: "cdp",
        type: "storage.cacheStorageUpdated",
        pageUrl: ctrl.topPageUrlForTab(source.tabId),
        payload: {
          area: "cachestorage",
          origin: params.origin || "",
          cacheName: params.cacheName || null,
          list: method.endsWith("ListUpdated"),
        },
      }));
      break;
    }
  }
}
