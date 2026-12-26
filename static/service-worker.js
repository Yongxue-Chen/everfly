// Only handle navigation to app screens. Never store or replay account data or writes.
const screens = new Set(['/', '/profile', '/flights', '/flights/upcoming', '/flights/completed', '/library', '/data-check', '/login']);
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
    const request = event.request;
    if (request.method !== 'GET' || request.mode !== 'navigate') return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin || !screens.has(url.pathname)) return;
    event.respondWith(fetch(request).catch(() => new Response(`<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="theme-color" content="#0d365f">
<title>Connection unavailable · everfly</title>
<style>
body {display:grid;place-items:center;margin:0;min-height:100dvh;background:#f4f8fc;color:#17314f;font:16px/1.5 system-ui}
main {max-width:340px;padding:26px}
strong {color:#075cae;font-size:21px}
h1 {font-size:26px;margin:28px 0 8px}
p {color:#526781;margin:0 0 24px}
button {width:100%;border:0;border-radius:12px;background:#075cae;color:white;padding:14px;font:inherit;font-weight:600}
</style>
<main><strong>everfly</strong><h1>Can’t connect</h1>
<p>Check your connection and try again to load your flight log.</p>
<button onclick="location.reload()">Try again</button></main>
</html>`, {status: 503, headers: {'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store'}})));
});
