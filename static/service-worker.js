// Handles app screens and the app's own files. Never store or replay account data or writes.
const ASSETS = 'assets-1';
const screens = new Set(['/', '/profile', '/flights', '/flights/upcoming', '/flights/completed', '/library', '/data-check', '/login']);
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));

// Files whose address names their version: libraries, and the app's own scripts and styles.
function isVersionedAsset(url) {
    return url.origin === self.location.origin && (url.pathname.startsWith('/static/vendor/')
        || (/^\/static\/(js|css)\//.test(url.pathname) && url.searchParams.has('v')));
}

async function download(request, url) {
    const response = await fetch(request);
    if (response.status === 200) {
        const copy = response.clone();
        try {
            const cache = await caches.open(ASSETS);
            // A new version replaces the old one.
            const old = (await cache.keys()).filter(key => {
                const stored = new URL(key.url);
                return stored.pathname === url.pathname && stored.search !== url.search;
            });
            await cache.put(request, copy);
            await Promise.all(old.map(key => cache.delete(key)));
        } catch (_) { /* Storage may be full or blocked. The page still gets its file. */ }
    }
    return response;
}

// Opens from the phone's copy at once. The app's own files are also refreshed for the next start.
function answerAsset(event, url) {
    const stored = caches.open(ASSETS).then(cache => cache.match(event.request)).catch(() => undefined);
    const fresh = stored.then(copy => copy && url.pathname.startsWith('/static/vendor/')
        ? copy.clone() : download(event.request, url));
    event.waitUntil(fresh.catch(() => {}));
    event.respondWith(stored.then(copy => copy || fresh));
}

self.addEventListener('fetch', event => {
    const request = event.request;
    if (request.method !== 'GET') return;
    const url = new URL(request.url);
    if (isVersionedAsset(url)) return answerAsset(event, url);
    if (request.mode !== 'navigate') return;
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
