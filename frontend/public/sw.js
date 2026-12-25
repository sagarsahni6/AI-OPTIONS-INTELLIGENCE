// Self-unregistering stub to clear stale service-worker registrations from prior builds.
self.addEventListener("install", () => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    self.registration
      .unregister()
      .then(() => self.clients.matchAll({ type: "window" }))
      .then((clients) => {
        for (const client of clients) {
          client.postMessage({ type: "SW_UNREGISTERED" });
        }
      })
      .catch(() => undefined)
  );
});
