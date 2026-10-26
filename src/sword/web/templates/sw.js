// S.W.O.R.D. service worker: caches only the app shell. Pages, SSE, API/POST responses and downloads stay network-only.
const CACHE = "sword-shell-{{ version }}";
const PRECACHE = [
{% for p in precache %}  "{{ p }}",
{% endfor %}];

self.addEventListener("install", (event) => {
  // no skipWaiting(): a new worker takes over on the next load
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k.startsWith("sword-shell-") && k !== CACHE).map((k) => caches.delete(k)))
    )
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.endsWith("/events")) return; // run event streams
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(caches.match(req).then((hit) => hit || fetch(req)));
    return;
  }
  if (req.mode === "navigate") {
    event.respondWith(fetch(req).catch(() => caches.match("/offline")));
  }
});
