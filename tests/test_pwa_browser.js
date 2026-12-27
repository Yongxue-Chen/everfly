// Run with Playwright Chromium. A loopback origin allows a real service worker.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const html = fs.readFileSync('templates/index.html', 'utf8')
    .replace('{{ user| tojson | safe }}', '{"id":1,"username":"Demo"}')
    .replace('{{ csrf_token() }}', 'test');
const requests = [];
const server = http.createServer((req, res) => {
    let pathname = new URL(req.url, 'http://localhost').pathname;
    res.setHeader('Cache-Control','no-cache');
    requests.push(req.url);
    if (pathname === '/service-worker.js') pathname = '/static/service-worker.js';
    if (/^\/static\/[\w./-]+$/.test(pathname) && !pathname.includes('..') && fs.existsSync('.'+pathname)) {
        const types = {js:'text/javascript',css:'text/css',png:'image/png',woff2:'font/woff2',webmanifest:'application/manifest+json'};
        res.setHeader('Content-Type',types[pathname.split('.').pop()]);
        return res.end(fs.readFileSync('.'+pathname));
    }
    if (pathname.startsWith('/api/')) {
        res.setHeader('Content-Type','application/json');
        if (pathname === '/api/slow') return setTimeout(()=>res.end('[]'),4800);
        return res.end('[]');
    }
    res.setHeader('Content-Type','text/html');
    res.end(html);
});

(async()=>{
    await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
    const origin = 'http://127.0.0.1:' + server.address().port;
    const browser = await chromium.launch({executablePath:process.env.CHROME,args:['--no-sandbox']});
    try {
        const page = await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        page.setDefaultTimeout(12000);
        await page.goto(origin+'/profile');
        await page.waitForFunction(()=>!!navigator.serviceWorker.controller && !!State.journeyFlights);
        // A later start takes the libraries and app files from the phone, even when the server is slow to send them.
        await page.reload();
        await page.waitForFunction(()=>!!State.journeyFlights);
        await page.evaluate(async()=>{
            const cache = await caches.open('assets-1');
            await cache.put('/static/js/app.js?v=old', new Response('old'));
        });
        requests.length = 0;
        await page.reload();
        await page.waitForFunction(()=>!!State.journeyFlights);
        assert.deepEqual(requests.filter(url=>url.startsWith('/static/vendor/')),[]);
        const sources = await page.evaluate(()=>performance.getEntriesByType('resource')
            .filter(entry=>/\/static\/(vendor|js|css)\//.test(entry.name)).map(entry=>entry.workerStart>0));
        assert.ok(sources.length>=8&&sources.every(Boolean));
        await page.waitForFunction(async()=>(await (await caches.open('assets-1')).keys())
            .filter(key=>key.url.includes('/js/app.js')).length===1);
        await page.click('#settings-menu-button');
        await page.evaluate(()=>window.dispatchEvent(Object.assign(new Event('beforeinstallprompt'),{
            prompt: async()=>{ window.promptCalled=true; }
        })));
        await page.click('#install-app');
        assert.ok(await page.evaluate(()=>window.promptCalled));
        await page.click('#settings-menu-button');
        await page.click('#install-app');
        await page.waitForSelector('.install-guide');
        assert.match(await page.innerText('.install-guide'), /Add to Home Screen/);
        assert.ok(await page.locator('.modal-body').evaluate(el=>el.scrollWidth<=el.clientWidth));
        if (process.env.UI_SCREENSHOT_DIR) await page.screenshot({path:process.env.UI_SCREENSHOT_DIR+'/app-guide.png'});
        await page.keyboard.press('Escape');
        await page.evaluate(()=>window.dispatchEvent(new Event('appinstalled')));
        assert.ok(await page.locator('#install-app').evaluate(button=>button.hidden));
        await page.evaluate(()=>{window.slowRequest=API.get('slow');});
        await page.waitForSelector('#connection-status');
        assert.match(await page.innerText('#connection-status'),/Still loading/);
        await page.evaluate(()=>window.slowRequest);
        assert.ok(await page.isHidden('#connection-status'));
        await page.context().setOffline(true);
        await page.waitForSelector('#connection-status');
        assert.match(await page.innerText('#connection-status'),/Offline/);
        const response = await page.goto(origin+'/flights/upcoming');
        assert.equal(response.status(),503);
        assert.ok(response.fromServiceWorker());
        assert.ok(await page.isVisible('button'));
        assert.ok(!(await page.content()).includes('Demo'));
        if (process.env.UI_SCREENSHOT_DIR) await page.screenshot({path:process.env.UI_SCREENSHOT_DIR+'/app-offline.png'});
        const stored = await page.evaluate(async()=>(await Promise.all((await caches.keys()).map(async name=>
            (await (await caches.open(name)).keys()).map(key=>new URL(key.url).pathname)))).flat());
        assert.ok(stored.every(name=>/^\/static\/(vendor|js|css)\//.test(name)),'Only app files are stored, never account data');
        for (const method of ['GET','POST']) {
            assert.equal(await page.evaluate(method=>fetch('/api/test',{method}).then(()=>true,()=>false),method),false);
        }
        await page.context().setOffline(false);
        await page.click('button');
        await page.waitForSelector('#settings-menu-button');
        assert.equal(page.url(),origin+'/flights/upcoming');
        assert.deepEqual(errors,[]);
        console.log('Install prompt, slow connection, offline navigation, API isolation and retry passed.');
    } finally { await browser.close(); }
})().catch(error=>{ console.error(error); process.exitCode=1; }).finally(()=>server.close());
