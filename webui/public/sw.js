// Older WebUI builds registered a Workbox service worker that serves a
// precached copy of the app. This replacement unregisters it, drops its
// caches and reloads open tabs, so those browsers load the current build.
self.addEventListener('install', () => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      await self.registration.unregister();
      const names = await self.caches.keys();
      await Promise.all(names.map((name) => self.caches.delete(name)));
      const clients = await self.clients.matchAll({ type: 'window' });
      for (const client of clients) client.navigate(client.url);
    })()
  );
});
