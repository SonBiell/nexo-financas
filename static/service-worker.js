const CACHE = 'nexo-shell-v3';
const ASSETS = ['/static/style.css', '/static/theme-refresh.css', '/static/auto-posto.css', '/static/security.js', '/static/notifications.js', '/static/icons/nexo.svg'];
self.addEventListener('install', (event) => event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(ASSETS))));
self.addEventListener('activate', (event) => event.waitUntil(Promise.all([
  self.clients.claim(),
  caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))),
])));
self.addEventListener('fetch', (event) => {
  if (event.request.method !== 'GET' || !new URL(event.request.url).pathname.startsWith('/static/')) return;
  event.respondWith(caches.match(event.request).then((cached) => cached || fetch(event.request)));
});

self.addEventListener('push', (event) => {
  let payload = {};
  try { payload = event.data?.json() || {}; } catch (_) { payload = { body: event.data?.text() }; }
  event.waitUntil(self.registration.showNotification(payload.title || 'Nexo', {
    body: payload.body || 'Confira suas finanças de hoje.',
    icon: '/static/icons/nexo.svg',
    badge: '/static/icons/nexo.svg',
    tag: payload.tag || 'nexo-daily',
    data: { url: payload.url || '/auto-posto' },
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = new URL(event.notification.data?.url || '/auto-posto', self.location.origin).href;
  event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(async (windows) => {
    for (const client of windows) {
      if ('navigate' in client) await client.navigate(target);
      if ('focus' in client) return client.focus();
    }
    return self.clients.openWindow(target);
  }));
});
