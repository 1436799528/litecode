/* LiteCode service worker: keeps the app installable while staying a
   pure network passthrough — the UI needs the live local server for
   chat, files, approvals and model catalogs, so nothing is cached. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", (e) => { e.respondWith(fetch(e.request)); });
