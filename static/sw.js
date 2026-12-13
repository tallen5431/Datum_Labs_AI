// Minimal service worker: makes the app installable on phones.
// Pages are always fetched live — the inbox must never show stale mail.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
