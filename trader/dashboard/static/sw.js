// Minimal service worker so the dashboard can be installed as an app.
// It never caches account data and never touches page loads (so the sign-in prompt keeps working);
// it only keeps the icons and an offline notice available.
const CACHE = "trader-shell-v1";
const SHELL = ["/offline.html"];
self.addEventListener("install", e => { e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting())); });
self.addEventListener("activate", e => { e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))).then(() => self.clients.claim())); });
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.startsWith("/icons/") || url.pathname === "/offline.html") {
    e.respondWith(caches.match(e.request).then(hit => hit || fetch(e.request).then(r => {
      const copy = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copy)); return r; })));
  }
  // everything else (pages, /api/...) goes straight to the network, untouched
});
