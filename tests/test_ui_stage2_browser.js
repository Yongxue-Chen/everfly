// PLAYWRIGHT_MODULE=/path/to/playwright node tests/test_ui_stage2_browser.js
// Synthetic fixtures only; no production account or database access.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const fixture = [
    { id: 1, date: '2024-01-01', flight_number: 'TEST1', origin_code: 'AAA', dest_code: 'BBB', origin_airport_id: 1, dest_airport_id: 2, origin_city_id: 1, dest_city_id: 2, distance: 1000, distance_source: 'direct', duration_scheduled: 120, seat_type: 'Window', flight_class: 'Economy', std: '2024-01-01 10:00', issues: [{level:'missing',code:'aircraft',text:'No aircraft'}], origin: {lat: 40,lon: 10}, dest: {lat: 50,lon: 20} },
    { id: 2, date: '2099-01-01', flight_number: 'TEST2', distance: 9000, seat_number: '1A', origin: {}, dest: {} }
];
(async () => {
    const browser = await chromium.launch({args:['--no-sandbox']});
    try {
        const page = await browser.newPage({isMobile:true,hasTouch:true,viewport:{width:390,height:844}});
        const errors = [];
        const nativeDialogs = [];
        page.on('pageerror', e => errors.push(e.message));
        page.on('dialog', dialog => { nativeDialogs.push({type:dialog.type(),message:dialog.message()}); dialog.dismiss(); });
        let empty = false;
        let estimated = false;
        let weatherRequests = 0;
        let libraryFixture = false;
        const checked = {flights:2,airports:2,cities:2,airlines:1,aircraft_models:3};
        let quality = {checked,records:[]};
        const template = fs.readFileSync(path.join(root,'templates/index.html'),'utf8').replace(/{{ user\| tojson \| safe }}/, '{"id":1,"username":"UI Test"}').replace('{{ csrf_token() }}','test');
        await page.route('http://ui.test/**', async route => {
            const pathname = new URL(route.request().url()).pathname;
            if (['/','/flights','/flights/upcoming','/flights/completed','/data-check'].includes(pathname)) return route.fulfill({contentType:'text/html',body:template});
            if (pathname.startsWith('/static/')) return route.fulfill({contentType:pathname.endsWith('.js')?'text/javascript':pathname.endsWith('.css')?'text/css':'image/png',body:fs.readFileSync(path.join(root,pathname))});
            let data = [];
            if (pathname === '/api/flights/1/track') data = estimated
                ? {status:'estimated',refresh_reason:'history_required',source:'great_circle',gaps:[],points:[{lat:40,lon:10},{lat:50,lon:20}]}
                : {status:'partial',can_refresh:true,metrics:{coverage_percent:9.1,covered_seconds:60,duration_seconds:660,sampled_km:171,bridged_km:255,track_km:426,direct_km:420},source:'aeroapi',gaps:[{index:2,seconds:600}],points:[
                    {lat:40,lon:179,altitude_m:0,speed_kmh:0,timestamp:'2024-01-01T00:00:00Z'},
                    {lat:40,lon:-179,altitude_m:1000,speed_kmh:400,timestamp:'2024-01-01T00:01:00Z'},
                    {lat:40,lon:-176,altitude_m:0,speed_kmh:0,timestamp:'2024-01-01T00:11:00Z'}
                ]};
            else if (pathname === '/api/flights/detailed' && libraryFixture) data = [
                {...fixture[0],aircraft_model_id:1},
                {...fixture[1],origin_city_id:2,aircraft_model_id:2}
            ];
            else if (pathname === '/api/flights/detailed') data = empty ? [] : fixture;
            else if (pathname === '/api/aircraft_models') data = [
                {id:1,manufacturer:'Airbus',model:'319',series:'100',name:'319-111'},
                {id:2,manufacturer:'Airbus',model:'321',series:'200',name:'321-251'},
                {id:3,manufacturer:'Boeing',model:'737',series:'800',name:'737-8AS'}
            ];
            else if (pathname === '/api/data-quality') data = quality;
            else if (pathname === '/api/cities') data = [{id:1,name:'A',country:'China',country_code:'CN'},{id:2,name:'B',country:'UK',country_code:'GB'}];
            else if (pathname === '/api/entities/flights/1') data = {type:'flights',entity:{...fixture[0],airline_id:1,airline_name:'Test Air',
                origin_icao:'TSTX',origin_name:'Long International Airport Name',registration:'N123AA',
                std:'2024-01-01 23:55',atd:'2024-01-02 00:10',sta:'2024-01-02 03:00'},stats:{},related:{}};
            else if (pathname === '/api/weather/metar/TSTX') { weatherRequests++; data = {error:'Unavailable'}; }
            else if (pathname === '/api/entities/airports/1') data = {type:'airports',entity:{id:1,name:'Alpha Airport',iata_code:'AAA',icao_code:'AAAA',city_id:1,country:'China',timezone:'Asia/Shanghai',lat:40,lon:10},stats:{flights:1},related:{flights:[]}};
            assert.equal(route.request().method(),'GET','UI tests must not write data');
            return route.fulfill({contentType:'application/json',body:JSON.stringify(data)});
        });
        await page.goto('http://ui.test/',{waitUntil:'networkidle'});
        await page.waitForFunction(()=>State.journeyFlights?.length===2);
        const cdp = await page.context().newCDPSession(page);
        await cdp.send('Input.synthesizePinchGesture',{x:120,y:300,scaleFactor:2,gestureSourceType:'touch'});
        assert.equal(await page.evaluate(()=>visualViewport.scale),1);
        assert.equal(await page.inputValue('#year-filter'),'all');
        assert.equal(await page.inputValue('#journey-status-filter'),'all');
        assert.equal(await page.locator('.journey-toolbar #year-filter').count(),1);
        assert.equal(await page.locator('.journey-toolbar #journey-status-filter').count(),1);
        assert.equal(await page.locator('#journey-hero .journey-filters').count(),0);
        assert.equal(await page.locator('.journey-toolbar').evaluate(element => getComputedStyle(element).position),'static');
        await page.evaluate(()=>window.scrollTo(0,220));
        await page.waitForFunction(()=>document.querySelector('.mobile-bottom-nav').classList.contains('is-retracted'));
        assert.ok(await page.locator('.journey-toolbar').evaluate(el=>el.getBoundingClientRect().bottom<=0));
        await page.evaluate(()=>window.scrollTo(0,182));
        await page.waitForFunction(()=>!document.querySelector('.mobile-bottom-nav').classList.contains('is-retracted'));
        await page.evaluate(()=>window.scrollTo(0,0));
        assert.equal(await page.locator('.nav-item[data-view-nav="profile"]').getAttribute('href'),'/profile');
        assert.equal(await page.locator('.nav-item[data-view-nav="flights"]').getAttribute('href'),'/flights');
        assert.equal(await page.locator('.nav-item[data-view-nav="datasets"]').getAttribute('href'),'/library');
        assert.equal(await page.locator('.mobile-nav-item[data-mobile-view="flights"]').getAttribute('href'),'/flights');
        await page.locator('#settings-menu-button').click();
        assert.equal(await page.locator('#settings-menu-button').getAttribute('aria-expanded'),'true');
        assert.equal(await page.locator('#settings-menu [role="menuitem"]:visible').count(),3);
        assert.ok(await page.isHidden('#install-app'),'No install control on an insecure origin');
        assert.equal(await page.locator('#settings-menu').getByText('Library',{exact:true}).count(),0);
        assert.equal(await page.locator('[role="dialog"]:not(#entity-panel)').count(),0,'Account button must not open profile modal');
        await page.keyboard.press('Escape');
        assert.equal(await page.locator('#settings-menu-button').getAttribute('aria-expanded'),'false');
        assert.equal(await page.evaluate(()=>document.activeElement?.id),'settings-menu-button');
        assert.equal(await page.locator('[data-map-layer="map"]').getAttribute('aria-pressed'),'true');
        await page.evaluate(()=>setMapLayer('satellite'));
        assert.equal(await page.locator('[data-map-layer="satellite"]').getAttribute('aria-pressed'),'true');
        assert.equal(await page.locator('[data-map-layer="map"]').getAttribute('aria-pressed'),'false');
        await page.evaluate(()=>setMapLayer('map'));
        await page.locator('#settings-menu-button').click();
        await page.locator('#settings-menu').getByText('Edit Profile',{exact:true}).click();
        const profileDialog = page.locator('[role="dialog"]:not(#entity-panel)');
        await profileDialog.waitFor();
        assert.equal(await profileDialog.locator('label[for="profile-username"]').count(),1);
        assert.equal(await profileDialog.locator('#profile-username').getAttribute('autocomplete'),'username');
        assert.equal(await profileDialog.locator('#profile-password').getAttribute('autocomplete'),'new-password');
        if (process.env.UI_SCREENSHOT_DIR) {
            fs.mkdirSync(process.env.UI_SCREENSHOT_DIR,{recursive:true});
            for (const width of [1440,390]) {
                await page.setViewportSize({width,height:900});
                await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,`profile-form-stage7-${width}.png`),fullPage:false});
            }
        }
        await profileDialog.locator('#profile-password').fill('first-password');
        await profileDialog.locator('#profile-confirm-password').fill('different-password');
        await profileDialog.locator('.modal-footer .btn-primary').click();
        assert.equal(await profileDialog.locator('.modal-message').textContent(),'The new passwords do not match.');
        await page.evaluate(()=>closeModal({force:true}));
        await page.evaluate(()=>{ window.navigationSentinel = true; });
        await page.locator('.mobile-nav-item[data-mobile-view="flights"]').click();
        await page.waitForFunction(()=>State.currentView==='flights');
        assert.equal(new URL(page.url()).pathname,'/flights');
        assert.equal(await page.locator('.mobile-nav-item[data-mobile-view="flights"]').getAttribute('aria-current'),'page');
        assert.equal(await page.evaluate(()=>window.navigationSentinel),true,'Internal navigation must not reload the page');
        await page.goBack();
        await page.waitForFunction(()=>State.currentView==='profile');
        assert.equal(await page.locator('.mobile-nav-item[data-mobile-view="profile"]').getAttribute('aria-current'),'page');
        assert.equal(await page.locator('#journey-hero .journey-eyebrow').first().textContent(),'Flight overview');
        assert.equal(await page.locator('#journey-metrics').count(),0);
        assert.equal(await page.locator('#journey-hero .journey-overview-records #journey-highlights').count(),1);
        assert.deepEqual(await page.locator('#journey-highlights .journey-highlight-card > div > span').allTextContents(),['Total distance','Total flight time','Countries & airports']);
        assert.equal(await page.locator('#journey-highlights .journey-highlight-card').count(),3);
        assert.equal(await page.locator('#journey-highlights .journey-highlight-record').count(),3);
        await page.setViewportSize({width:1440,height:844});
        assert.equal(new Set(await page.locator('#journey-highlights .journey-highlight-card').evaluateAll(cards=>cards.map(card=>Math.round(card.getBoundingClientRect().y)))).size,1,'Overview cards must share one row');
        if (process.env.UI_SCREENSHOT_DIR) await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,'overview-merged-1440.png'),fullPage:false});
        await page.setViewportSize({width:390,height:844});
        if (process.env.UI_SCREENSHOT_DIR) await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,'overview-merged-390.png'),fullPage:true});
        assert.equal(await page.locator('.journey-trends-panel').isVisible(),false);
        assert.equal(await page.locator('.journey-recent-flight').count(),1);
        assert.match(await page.innerText('.journey-next-ticket'),/TEST2/);
        assert.match(await page.innerText('.next-heading'),/Upcoming \/ ongoing/);
        await page.selectOption('#year-filter','2024');
        assert.ok(await page.isHidden('#journey-next'));
        await page.selectOption('#year-filter','all');
        await page.selectOption('#journey-status-filter','completed');
        assert.ok(await page.isHidden('#journey-next'));
        await page.selectOption('#journey-status-filter','all');
        await page.evaluate(()=>{
            const first = {...State.cache.flights[1],flight_number:'SOON',departure_utc:new Date(Date.now()+5400000).toISOString()};
            const later = {...first,flight_number:'LATER',departure_utc:new Date(Date.now()+9000000).toISOString()};
            renderJourneyRecent([later, first], new Date());
            renderJourneyNext(State.nextFlight,new Date());
        });
        assert.match(await page.innerText('.next-airline'),/SOON/);
        assert.match(await page.innerText('.next-heading'),/In 1h 30m/);
        assert.match(await page.innerText('.next-footer'),/Confirm departure terminal/);
        assert.match(await page.innerText('.journey-recent-flight'),/LATER/);
        // Status and order follow real time, and an open list moves a flight on once it lands.
        const stages = await page.evaluate(()=>{
            const saved = State.cache.flights, view = State.currentView, flightPage = State.flightPage;
            const at = minutes => new Date(Date.now()+minutes*60000).toISOString();
            const base = {...saved[1],date:at(0).slice(0,10),atd:null,ata:null};
            State.cache.flights = [
                {...base,id:91,flight_number:'WAIT',departure_utc:at(-300),sort_utc:at(-300),completes_utc:at(-5)},
                {...base,id:92,flight_number:'AIR',atd:'2099-01-01 01:00',std:'2099-01-01 01:00',departure_utc:at(-60),sort_utc:at(-60),completes_utc:at(60)},
                {...base,id:93,flight_number:'NEXT',std:'2098-01-01 01:00',departure_utc:at(90),sort_utc:at(90),completes_utc:at(300)}];
            State.currentView = 'flights'; State.flightPage = 'all'; renderFlights();
            const read = () => [...document.querySelectorAll('#flights-table .flight-card-head')].map(e=>e.textContent.replace(/^.*?(WAIT|AIR|NEXT)/,'$1 '));
            const all = read();
            State.flightPage = 'upcoming'; renderFlights();
            const before = read();
            State.cache.flights[1].completes_utc = at(-1); refreshJourneyClock();
            const after = read();
            State.cache.flights = saved; State.currentView = view; State.flightPage = flightPage; renderFlights();
            return {all,before,after};
        });
        assert.deepEqual(stages.all,['NEXT In 1h 30m','AIR Departed','WAIT Arrival not confirmed']);
        assert.deepEqual(stages.before,['AIR Departed','NEXT In 1h 30m']);
        assert.deepEqual(stages.after,['NEXT In 1h 30m']);
        await page.evaluate(()=>updateJourneyScope());
        await page.locator('[data-journey-tab="statistics"]').click();
        assert.ok(await page.isHidden('#journey-next'));
        const trendSnapshot = () => page.evaluate(() => JSON.stringify({
            charts: ['yearComboChart','footprintGrowthChart','monthlyChart'].map(id => Chart.getChart(id).data),
            months: document.querySelector('.month-of-year-grid').innerHTML,
            heatmap: document.querySelector('.journey-heatmap-row > article').innerHTML
        }));
        const allTrends = await trendSnapshot();
        for (const year of ['all','2024','2099']) {
            await page.selectOption('#year-filter',year);
            for (const status of ['all','completed','pending']) {
                await page.selectOption('#journey-status-filter',status);
                assert.equal(await trendSnapshot(),allTrends,'All five trends must ignore year/status filters');
                assert.equal(await page.evaluate(()=>filterFlightsForInsight('year',2024,'all').length),1);
                assert.equal(await page.evaluate(()=>filterFlightsForInsight('month','2099-01','all').length),1);
                assert.equal(await page.evaluate(()=>filterFlightsForInsight('monthOfYear',1,'all').length),2);
            }
        }
        await page.selectOption('#year-filter','all');
        await page.selectOption('#journey-status-filter','all');
        assert.deepEqual(await page.locator('#journey-trends .stats-header').allTextContents(),[
            'Yearly rhythm', 'Footprint collection timeline',
            'Monthly flight heatmap (Contribution Graph)', 'Last twelve months', 'Month pattern'
        ]);
        assert.deepEqual(await page.locator('.journey-summary-panel > .journey-section-heading h2').allTextContents(),['Your flight profile']);
        assert.deepEqual(await page.locator('.journey-summary-panel .journey-summary-card > .stats-header').allTextContents(),[
            'Your aviation world', 'Flight Profile Insights'
        ]);
        assert.equal(await page.locator('.journey-summary-panel .journey-summary-card').count(),2);
        assert.equal(await page.locator('.journey-summary-panel #journey-highlights').count(),0);
        assert.equal(await page.locator('.journey-summary-panel #profile-stats-dashboard').count(),1);
        assert.equal(await page.locator('.journey-summary-panel #journey-profile-insights').count(),1);
        assert.equal(await page.locator('#journey-trends [data-journey-profile-card]').count(),0);
        assert.equal(await page.locator('#journey-profile-insights [data-journey-profile-card]').count(),0);
        assert.equal(await page.locator('#journey-profile-insights .preference-donut-box').count(),1);
        assert.equal(await page.locator('#journey-profile-insights .punctuality-summary').count(),1);
        await page.evaluate(()=>{
            State.cache.flights.forEach((f,i)=>Object.assign(f,{
                manufacturer:'Airbus',aircraft_model_id:i+1,aircraft_base_model:i?'321':'319',
                aircraft_model:i?'Airbus 321-251':'Airbus 319-111'
            }));
            updateJourneyScope();
        });
        const makers = page.locator('.aviation-world-rose [data-manufacturer]');
        const ranked = page.locator('.aircraft-ranking .aviation-world-rank');
        assert.equal(await makers.locator('strong').innerText(),'Airbus');
        assert.equal(await makers.locator('em').innerText(),'2');
        await page.click('.aviation-world-rose .aviation-world-topline');
        assert.equal(await ranked.locator('strong').innerText(),'Airbus A320 Family');
        assert.equal(await ranked.locator('em').innerText(),'2');
        await page.keyboard.press('Escape');
        await makers.click();
        assert.equal(await ranked.locator('strong').innerText(),'Airbus A320 Family');
        await ranked.click();
        assert.deepEqual(await ranked.locator('strong').allTextContents(),['Airbus A319','Airbus A321']);
        await ranked.first().click();
        assert.equal(await ranked.locator('strong').innerText(),'Airbus A319-111');
        await page.click('.aircraft-ranking .btn-secondary');
        assert.deepEqual(await page.locator('.aircraft-switch button').allTextContents(),['Family','Model','Variant']);
        assert.equal(await page.innerText('.modal-header h3'),'Airbus rankings');
        await page.click('.aircraft-switch [data-level="family"]');
        assert.equal(await ranked.locator('em').innerText(),'2');
        await page.keyboard.press('Escape');
        await page.selectOption('#year-filter','2024');
        assert.equal(await makers.locator('em').innerText(),'1');
        await page.click('.aircraft-all');
        await page.click('.aircraft-switch [data-level="variant"]');
        await ranked.click();
        assert.equal(await page.locator('.flight-list-row strong').first().innerText(),'TEST1');
        await page.keyboard.press('Escape');
        await page.selectOption('#year-filter','all');
        await page.evaluate(()=>loadProfile());
        assert.ok(await page.evaluate(()=>Boolean(document.querySelector('.journey-summary-panel').compareDocumentPosition(document.querySelector('.journey-trends-panel')) & Node.DOCUMENT_POSITION_FOLLOWING)));
        for (const width of [1440,1024,768,576,390,320]) {
            await page.setViewportSize({width,height:844});
            await page.waitForTimeout(200);
            const overflow = await page.evaluate(() => ({
                page: document.documentElement.scrollWidth,
                viewport: innerWidth,
                elements: [...document.querySelectorAll('body *')].filter(element => {
                    const rect = element.getBoundingClientRect();
                    return rect.width > 0 && (rect.right > innerWidth + 1 || rect.left < -1);
                }).slice(0, 8).map(element => ({ className: element.className, id: element.id, left: element.getBoundingClientRect().left, right: element.getBoundingClientRect().right }))
            }));
            assert.ok(overflow.page<=overflow.viewport,`Overflow at ${width}: ${JSON.stringify(overflow.elements)}`);
            assert.deepEqual(await page.locator('.map-controls').evaluate(el => {
                const s = getComputedStyle(el); return [s.backgroundColor,s.padding,s.boxShadow];
            }), ['rgba(0, 0, 0, 0)','0px','none']);
            assert.ok(await page.evaluate(()=>Chart.getChart('classDonutChart').width>0));
            const filterStyles = await page.evaluate(() => ['year-filter', 'journey-status-filter'].map(id => {
                const element = document.getElementById(id);
                const style = getComputedStyle(element);
                const option = getComputedStyle(element.options[0]);
                return {font: style.font, color: style.color, padding: style.padding, height: element.getBoundingClientRect().height, optionFont: option.font};
            }));
            assert.deepEqual(filterStyles[0], filterStyles[1], `Filter typography must match at ${width}px`);
            if (width <= 768) assert.ok(filterStyles[0].font.includes('16px'), 'Mobile selects need 16px text');
            const monthLayout = await page.evaluate(() => {
                const grid = document.querySelector('.month-of-year-grid');
                const original = grid.innerHTML;
                grid.outerHTML = renderMonthOfYearStats([{month:'2024-01',count:100}, {month:'2024-02',count:25}, {month:'2024-07',count:100}]);
                const updated = document.querySelector('.month-of-year-grid');
                const rect = el => { const r = el.getBoundingClientRect(); return {top:r.top,bottom:r.bottom}; };
                const result = [...updated.children].map(el => ({item:rect(el),bar:rect(el.querySelector('i')),count:rect(el.querySelector('strong')),label:rect(el.querySelector('.month-of-year-label'))}));
                updated.innerHTML = original;
                return result;
            });
            monthLayout.forEach(({item,bar,count,label}) => {
                assert.ok(count.bottom < bar.top, 'Count sits above its bar');
                assert.ok(count.top >= item.top, 'Maximum count fits inside chart');
                assert.ok(label.top > bar.bottom, 'Month sits below its bar');
            });
            assert.ok(monthLayout[0].count.top < monthLayout[1].count.top, 'Count follows bar height');
            if (width <= 768) assert.ok(monthLayout[6].item.top - monthLayout[0].item.bottom >= 28, 'Mobile rows have breathing room');
            if (width >= 1024) assert.ok(await page.evaluate(()=>document.querySelector('.journey-filters').getBoundingClientRect().x > document.querySelector('.journey-view-switch').getBoundingClientRect().x));
        }
        await page.selectOption('#journey-status-filter','pending');
        assert.equal(await page.evaluate(()=>filterFlightsForInsight('missing','health').length),0);
        assert.equal(await page.locator('#journey-highlights .journey-highlight-card').count(),3);
        await page.selectOption('#journey-status-filter','all');
        assert.equal(await page.evaluate(()=>State.cache.stats.totals.flights),2);
        await page.selectOption('#year-filter','2099');
        assert.equal(await page.evaluate(()=>filterFlightsForInsight('all').length),1);
        assert.equal(await page.evaluate(()=>Chart.getChart('seatDonutChart').data.datasets[0].data[3]),0);
        assert.equal(await page.evaluate(()=>filterFlightsForInsight('seat','Unknown').length + filterFlightsForInsight('cabin','Unknown').length),0,'Upcoming flights are not unknown');
        await page.selectOption('#journey-status-filter','completed');
        assert.equal(await page.evaluate(()=>State.cache.stats.totals.flights),0);
        assert.equal(await page.locator('.donut-sample-count').first().textContent(),'No data available');
        await page.evaluate(()=>{
            window.originalFootprint = Chart.getChart('footprintGrowthChart');
            window.originalFootprintData = JSON.stringify(window.originalFootprint.data);
            window.originalFootprint.setDatasetVisibility(1,false);
            window.originalFootprint.update('none');
        });
        await page.selectOption('#journey-year-metric','distance');
        assert.ok(await page.evaluate(()=>Chart.getChart('footprintGrowthChart')===window.originalFootprint));
        assert.ok(await page.evaluate(()=>JSON.stringify(Chart.getChart('footprintGrowthChart').data)===window.originalFootprintData));
        assert.equal(await page.evaluate(()=>Chart.getChart('footprintGrowthChart').isDatasetVisible(1)),false);
        assert.equal(await page.evaluate(()=>Chart.getChart('yearComboChart').data.datasets[0].label),'Distance (km)');
        await page.locator('[data-journey-tab="overview"]').click();
        assert.equal(await page.evaluate(()=>State.profileMapFlights.length),0);
        await page.locator('[data-journey-tab="statistics"]').click();
        assert.equal(await page.inputValue('#year-filter'),'2099');
        assert.equal(await page.inputValue('#journey-year-metric'),'distance');
        await page.evaluate(()=>navigateTo('flights'));
        await page.waitForFunction(()=>document.querySelectorAll('#flights-table tbody .flight-row').length===2 && document.querySelector('#flight-results-status').textContent==='2 flights');
        assert.equal(await page.locator('#flight-results-status').textContent(),'2 flights');
        assert.deepEqual(await page.locator('.flight-month-row th > span').allTextContents(),['January 2099','January 2024']);
        await page.selectOption('#flight-sort-select','flight_number:asc');
        assert.equal(await page.locator('.flight-month-row').count(),0,'Month headings only make sense in date order');
        await page.selectOption('#flight-sort-select','date:desc');
        assert.deepEqual(await page.evaluate(()=>[
            nativeCityLabel('Taiyuan (太原)'), nativeCityLabel('Milan'), nativeAirportName('Taiyuan Wusu Airport (太原武宿)'), nativeAirportName('Manchester'), nativeAirportName('Dubai International Airport'), nativeAirportName(null),
            dayShift('2026-12-31','2027-01-01 12:29'), dayShift('2026-12-20','2026-12-20 23:59'), dayShift('2026-12-20',null),
            formatFlightDuration(545), formatFlightDuration(60), formatFlightDuration(45),
            flightCardDay('2026-12-20 20:15').weekday, flightCardDay('').day
        ]),['Taiyuan 太原','Milan','太原武宿','Manchester Airport','Dubai International Airport','',1,0,0,'9h 5m','1h','45m','Sun','—']);
        for (const width of [1440,320]) {
            await page.setViewportSize({width,height:844});
            await page.click('[data-flight-page="upcoming"]');
            assert.equal(new URL(page.url()).pathname,'/flights/upcoming');
            assert.equal(await page.inputValue('#flight-sort-select'),'date:asc');
            assert.deepEqual(await page.locator('.flight-summary-number').allTextContents(),['TEST2']);
            assert.equal(await page.locator('#flight-health-filter').getAttribute('title'),'Open Data check');
            await page.click('[data-flight-page="completed"]');
            assert.equal(new URL(page.url()).pathname,'/flights/completed');
            assert.equal(await page.inputValue('#flight-sort-select'),'date:desc');
            assert.deepEqual(await page.locator('.flight-summary-number').allTextContents(),['TEST1']);
            await page.goBack();
            await page.waitForSelector('[data-flight-page="upcoming"][aria-current="page"]');
            await page.goForward();
            await page.waitForSelector('[data-flight-page="completed"][aria-current="page"]');
            await page.click('[data-flight-page="all"]');
            assert.equal(await page.locator('#flights-table tbody .flight-row').count(),2);
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
        }
        await page.locator('#flight-search').fill('BBB');
        assert.equal(await page.locator('#flights-table tbody .flight-row').count(),1);
        assert.ok((await page.locator('#flights-table tbody .flight-row').textContent()).includes('TEST1'));
        assert.equal(await page.locator('#flight-results-status').textContent(),'1 of 2 flights');
        await page.locator('#flight-filter-reset').click();
        assert.equal(await page.locator('#flights-table tbody .flight-row').count(),2);
        await page.locator('.mobile-nav-primary').focus();
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='flights');
        assert.equal(await page.locator('#entity-panel').getAttribute('role'),'dialog');
        assert.equal(await page.locator('#entity-panel').getAttribute('aria-modal'),'true');
        assert.equal(await page.locator('#entity-panel-back').isDisabled(),true);
        assert.equal(await page.evaluate(()=>document.activeElement?.id),'entity-panel');
        assert.ok(await page.locator('body').evaluate(element=>element.classList.contains('entity-panel-open')));
        assert.equal(await page.locator('.flight-hero-actions .action-label').textContent(),'Delete');
        assert.ok(await page.locator('#entity-panel-body').evaluate(el=>el.scrollWidth<=el.clientWidth));
        await page.evaluate(()=>openEntityPanel('airports',1));
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='airports');
        assert.equal(await page.locator('#entity-panel-back').isEnabled(),true);
        assert.equal(await page.locator('.entity-field > span',{hasText:/^id$/i}).count(),0);
        const panelFocusable = page.locator('#entity-panel button:not([disabled]), #entity-panel a[href]');
        await panelFocusable.last().focus();
        await page.keyboard.press('Tab');
        assert.equal(await page.evaluate(()=>document.activeElement?.id),'entity-panel-back');
        if (process.env.UI_SCREENSHOT_DIR) {
            fs.mkdirSync(process.env.UI_SCREENSHOT_DIR,{recursive:true});
            for (const width of [1440,390]) {
                await page.setViewportSize({width,height:900});
                await page.evaluate(()=>document.querySelector('#entity-panel-body').scrollTop=0);
                assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Entity panel overflow at ${width}`);
                await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,`entity-panel-stage6-${width}.png`),fullPage:false});
            }
        }
        await page.keyboard.press('Escape');
        assert.equal(await page.locator('#entity-panel').isHidden(),true);
        assert.ok(await page.evaluate(()=>document.activeElement?.classList.contains('mobile-nav-primary')));
        await page.selectOption('#flight-sort-select','date:asc');
        assert.ok((await page.locator('#flights-table tbody .flight-row').first().textContent()).includes('TEST1'));
        await page.locator('.mobile-nav-primary').click();
        const dialog = page.locator('[role="dialog"]:not(#entity-panel)');
        assert.equal(await dialog.getAttribute('aria-modal'),'true');
        assert.equal(await dialog.locator('.modal-footer button').count(),2);
        await page.waitForFunction(()=>document.activeElement?.classList.contains('modal'));
        assert.ok(await dialog.locator('input:visible').evaluateAll(inputs=>inputs.every(el=>parseFloat(getComputedStyle(el).fontSize)>=16)));
        assert.equal(await dialog.locator('[name="flight_number"]').getAttribute('required'),'');
        assert.equal(await dialog.locator('[name="date"]').getAttribute('required'),'');
        await page.keyboard.press('Escape');
        assert.equal(await page.locator('[role="dialog"]:not(#entity-panel)').count(),0);
        assert.ok(await page.locator('.mobile-nav-primary').evaluate(element => element === document.activeElement));
        if (process.env.UI_SCREENSHOT_DIR) {
            fs.mkdirSync(process.env.UI_SCREENSHOT_DIR,{recursive:true});
            for (const width of [1440,390]) {
                await page.setViewportSize({width,height:900});
                await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,`flights-stage4-${width}.png`),fullPage:true});
            }
        }
        assert.equal(await page.locator('#flight-health-filter span').textContent(),'Needs attention · 1');
        assert.equal(await page.locator('#flights-table tbody .flight-row-needs-attention').count(),1);
        assert.equal(await page.locator('#flights-table tbody .flight-health-warning').count(),1);
        await page.locator('#flight-health-filter').click();
        assert.equal(await page.locator('#flight-health-filter').getAttribute('aria-pressed'),'true');
        assert.equal(await page.locator('#flights-table tbody .flight-row').count(),1);
        assert.ok((await page.locator('#flights-table tbody .flight-row').textContent()).includes('TEST1'));
        await page.locator('#flight-health-filter').click();
        assert.equal(await page.locator('#flights-table tbody .flight-row').count(),2);
        // Back closes one layer at a time and stays on the page.
        await page.evaluate(()=>navigateTo('flights'));
        await page.waitForFunction(()=>!history.state?.overlay);
        const steps = await page.evaluate(()=>history.length);
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='flights'&&history.state?.overlay);
        await page.evaluate(()=>openEntityPanel('airports',1));
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='airports');
        await page.evaluate(()=>openAddFlightModal());
        await page.waitForTimeout(50);
        assert.ok(await page.evaluate(n=>history.length<=n+1,steps),'Layers share one history step');
        await page.goBack();
        await page.waitForFunction(()=>!modalStack.length&&history.state?.overlay);
        assert.equal(await page.locator('#entity-panel').isVisible(),true);
        await page.goBack();
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='flights'&&history.state?.overlay);
        await page.goBack();
        await page.waitForFunction(()=>document.getElementById('entity-panel').hidden&&!history.state?.overlay);
        assert.equal(new URL(page.url()).pathname,'/flights');
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForFunction(()=>history.state?.overlay);
        await page.evaluate(()=>closeEntityPanel());
        await page.waitForFunction(()=>!history.state?.overlay&&!removingOverlayStep);
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForFunction(()=>history.state?.overlay);
        await page.evaluate(()=>{closeEntityPanel();navigateTo('datasets');});
        await page.waitForTimeout(50);
        assert.equal(new URL(page.url()).pathname,'/library');
        await page.goBack();
        await page.waitForFunction(()=>location.pathname==='/flights'&&State.currentView==='flights');
        // Forms: one editor per tap, stored values survive, dates follow the user's clock.
        assert.deepEqual(await page.evaluate(()=>{
            const select=document.createElement('select'); select.add(new Option('T1','T1')); keepStoredOption(select,'T9'); keepStoredOption(select,'');
            return [select.value,select.options.length,
                changedFields({a:'1',b:'2',flight_number:'X'},{a:'1',b:'',flight_number:'X'}),
                changedFields({codeshare_flight_numbers:'',flight_number:'X'},{codeshare_flight_numbers:'Y',flight_number:'X'})];
        }),['T9',2,{b:''},{codeshare_flight_numbers:'Y',flight_number:'X'}]);
        assert.equal(await page.evaluate(()=>{
            const early=new Date('2026-12-26T20:00:00Z'); early.getTimezoneOffset=()=>-480; return localToday(early);
        }),'2026-12-27');
        await page.evaluate(()=>{const flight={...State.cache.flights[0]};openEditFlightModal(flight);openEditFlightModal(flight);});
        await page.waitForSelector('.modal [name="std"]');
        assert.equal(await page.locator('.modal').count(),1);
        await page.fill('.modal [name="std"]','2024-01-02T09:00');
        assert.equal(await page.inputValue('.modal [name="date"]'),'2024-01-02');
        await page.fill('.modal [name="date"]','2024-01-05');
        await page.fill('.modal [name="std"]','2024-01-03T09:00');
        assert.equal(await page.inputValue('.modal [name="date"]'),'2024-01-05','A date set by hand is kept');
        const saved = await page.evaluate(async()=>{
            const put=API.put; let sent; API.put=async(_,id,data)=>{sent=data;return {id};};
            document.querySelector('.modal-footer .btn-primary').click();
            await new Promise(r=>setTimeout(r,50)); API.put=put; return sent;
        });
        assert.deepEqual(saved,{date:'2024-01-05',std:'2024-01-03T09:00'});
        await page.waitForFunction(()=>!modalStack.length&&!history.state?.overlay);
        await page.evaluate(()=>document.querySelectorAll('.app-toast').forEach(toast=>toast.remove()));
        // The Journey map opens in full screen and returns to its place, on Back as well.
        await page.setViewportSize({width:390,height:844});
        await page.evaluate(()=>navigateTo('profile'));
        await page.click('[data-journey-tab="overview"]');
        await page.waitForSelector('.map-expand');
        const mapSize = () => page.evaluate(()=>{const b=document.getElementById('flight-map').getBoundingClientRect();return [b.width,b.height];});
        const small = await mapSize();
        for (const leave of ['button','back','escape']) {
            await page.click('.map-expand');
            const [width,height] = await mapSize();
            assert.ok(width===390&&height>740,`Map fills the screen: ${width}x${height}`);
            await page.waitForFunction(()=>State.map.getSize().y>740&&history.state?.overlay);
            await page.click('.map-viewer [data-map-layer="satellite"]');
            assert.equal(await page.evaluate(()=>State.profileMapType),'satellite');
            await page.evaluate(()=>showToast('Seen in full screen'));
            assert.ok(await page.locator('.map-viewer .app-toast').isVisible());
            await page.click('.map-viewer [data-map-layer="map"]');
            await page.setViewportSize({width:844,height:390});
            await page.waitForFunction(()=>State.map.getSize().x===844&&State.map.getSize().y<350);
            await page.setViewportSize({width:390,height:844});
            if (leave==='button') await page.click('.map-viewer [data-close]');
            else if (leave==='back') await page.goBack();
            else await page.keyboard.press('Escape');
            await page.waitForFunction(()=>!document.querySelector('.map-viewer')&&!history.state?.overlay&&!removingOverlayStep);
            assert.deepEqual(await mapSize(),small);
            assert.ok(await page.isVisible('.journey-map-panel .route-status-legend'));
            assert.equal(await page.evaluate(()=>location.pathname+' '+document.activeElement.className),'/profile track-expand map-expand');
        }
        // Data check: levels, grouping, escaping, details and refresh after closing them.
        quality = {checked,records:[
            {type:'flights',id:1,title:'TEST1',detail:'2024-01-01 · AAA → BBB',issues:[{level:'problem',code:'x',text:'Wrong <b>order</b>'},{level:'optional',code:'seat',text:'No seat'}]},
            {type:'airports',id:1,title:'Alpha Airport',detail:'AAA',issues:[{level:'problem',code:'y',text:'The timezone does not fit the coordinates'}]}]};
        await page.click('#settings-menu-button');
        await page.click('#settings-menu [data-route-view="quality"]');
        await page.waitForSelector('.quality-row');
        assert.equal(new URL(page.url()).pathname,'/data-check');
        assert.deepEqual(await page.locator('.quality-level b').allTextContents(),['2','0','1']);
        assert.equal(await page.locator('.quality-level[aria-pressed="true"]').getAttribute('data-quality-level'),'problem');
        assert.deepEqual(await page.locator('.quality-group h3').allTextContents(),['Flights 1','Airports 1']);
        assert.equal(await page.locator('.quality-issues b').count(),0);
        assert.match(await page.innerText('#quality-status'),/2 flights, 2 airports, 2 cities, 1 airlines, 3 aircraft/);
        for (const width of [1440,390,320]) {
            await page.setViewportSize({width,height:844});
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Data check overflow at ${width}`);
        }
        await page.click('[data-quality-level="missing"]');
        assert.match(await page.innerText('#quality-results'),/Nothing is missing/);
        await page.click('[data-quality-level="problem"]');
        await page.click('[data-quality-record="airports-1"]');
        await page.waitForFunction(()=>State.entityPanelCurrent?.type==='airports');
        quality = {checked,records:quality.records.slice(0,1)};
        await page.keyboard.press('Escape');
        await page.waitForFunction(()=>document.querySelectorAll('.quality-row').length===1);
        quality = {error:'Down <i>now</i>'};
        await page.evaluate(()=>loadDataQuality());
        assert.match(await page.innerText('#quality-results'),/Down <i>now<\/i>/);
        quality = {checked,records:[]};
        await page.click('#quality-results button');
        await page.waitForFunction(()=>/No problems found/.test(document.querySelector('#quality-results').textContent));
        libraryFixture = true;
        await page.evaluate(()=>navigateTo('datasets'));
        await page.waitForFunction(()=>document.querySelectorAll('.library-overview-card').length===4);
        assert.equal(await page.locator('#view-datasets .tabs').count(),0);
        assert.equal(await page.locator('#view-datasets button:disabled').count(),0);
        assert.equal(await page.locator('#dataset-results-status').textContent(),'2 records');
        assert.equal(await page.locator('.library-overview-card[aria-pressed="true"]').count(),1);
        assert.deepEqual(await page.locator('#library-collection b').allTextContents(),['2','2','1','0']);
        await page.selectOption('#dataset-sort','next:asc');
        assert.ok((await page.locator('#dataset-table tbody tr').first().textContent()).startsWith('B'));
        await page.click('[data-collection="upcoming"]');
        assert.equal(await page.locator('#dataset-table tbody tr').count(),1);
        await page.click('.library-history .upcoming');
        assert.match(await page.innerText('.flight-list-row'),/TEST2/);
        await page.keyboard.press('Escape');
        await page.click('[data-collection="unused"]');
        assert.ok(await page.isVisible('#dataset-empty-state'));
        await page.click('#dataset-filter-reset');
        await page.selectOption('#dataset-sort','');
        await page.locator('#dataset-search').fill('UK');
        assert.equal(await page.locator('#dataset-results-status').textContent(),'1 of 2 records');
        assert.equal(await page.locator('#dataset-table tbody tr').count(),1);
        await page.locator('#dataset-filter-reset').click();
        assert.equal(await page.locator('#dataset-table tbody tr').count(),2);
        await page.setViewportSize({width:320,height:740});
        assert.ok(await page.locator('#dataset-filters-bar').isHidden());
        await page.click('#dataset-filter-toggle');
        await page.selectOption('#filter-city-country','UK');
        assert.equal(await page.locator('#dataset-table tbody tr').count(),1);
        await page.click('#dataset-filter-reset');
        await page.click('#dataset-filter-toggle');
        await page.selectOption('#dataset-sort','name:desc');
        assert.ok((await page.locator('#dataset-table tbody tr').first().textContent()).startsWith('B'));
        await page.locator('.record-more').first().click();
        assert.ok(await page.locator('.data-actions .action-edit').first().isVisible());
        await page.click('#btn-view-card');
        assert.ok((await page.locator('.library-card-title').first().textContent()).startsWith('B'));
        await page.selectOption('#dataset-sort','name:asc');
        assert.ok((await page.locator('.library-card-title').first().textContent()).startsWith('A'));
        await page.selectOption('#dataset-sort','');
        await page.click('#btn-view-table');
        assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth));
        await page.setViewportSize({width:1024,height:900});
        await page.locator('#dataset-table .data-sort-button').first().click();
        assert.equal(await page.locator('#dataset-table th').first().getAttribute('aria-sort'),'ascending');
        await page.locator('#btn-view-card').click();
        assert.equal(await page.locator('#btn-view-card').getAttribute('aria-pressed'),'true');
        assert.equal(await page.locator('#dataset-cards .library-card').count(),2);
        await page.locator('#dataset-add-button').click();
        assert.equal(await page.locator('[role="dialog"]:not(#entity-panel) form.form-grid').count(),1);
        const cityName = page.locator('[role="dialog"]:not(#entity-panel) [name="name"]');
        assert.equal(await cityName.getAttribute('id'),await page.locator('[role="dialog"]:not(#entity-panel) label').first().getAttribute('for'));
        await page.keyboard.press('Escape');
        await page.evaluate(()=>showToast('Library feedback ready'));
        assert.equal(await page.locator('.app-toast').textContent(),'Library feedback ready');
        await page.locator('.library-overview-card[data-dataset-key="aircraft_models"]').click();
        await page.waitForSelector('#filter-aircraft-family',{state:'attached'});
        assert.deepEqual(await page.locator('#library-collection b').allTextContents(),['3','1','1','1']);
        await page.click('[data-collection="past"]');
        assert.equal(await page.locator('.library-card').count(),1);
        assert.match(await page.innerText('.library-card .library-history'),/Last 2024-01-01/);
        await page.click('[data-collection=""]');
        libraryFixture = false;
        await page.setViewportSize({width:320,height:740});
        await page.click('#dataset-filter-toggle');
        await page.selectOption('#filter-aircraft-family','Airbus A320 Family');
        assert.equal(await page.locator('.library-card').count(),2);
        assert.match(await page.locator('.library-card').first().innerText(),/Airbus A320 Family/);
        await page.click('#dataset-filter-reset');
        await page.click('#btn-view-table');
        await page.selectOption('#dataset-sort','family:desc');
        assert.match(await page.locator('#dataset-table .record-summary').first().innerText(),/Boeing 737/);
        await page.fill('#dataset-search','A320 Family');
        assert.equal(await page.locator('#dataset-table tbody tr').count(),2);
        await page.click('#dataset-add-button');
        await dialog.locator('[name="manufacturer"]').selectOption('Airbus');
        await dialog.locator('[name="model"]').fill('319');
        assert.match(await dialog.locator('output').innerText(),/Airbus A320 Family/);
        await dialog.locator('[name="model"]').fill('350');
        assert.match(await dialog.locator('output').innerText(),/Airbus A350/);
        assert.ok(await dialog.locator('form').evaluate(form=>!new FormData(form).has('family')));
        await page.evaluate(()=>closeModal({force:true}));
        await page.click('#btn-view-card');
        await page.setViewportSize({width:1024,height:900});
        await page.locator('.library-overview-card[data-dataset-key="airports"]').click();
        await page.waitForFunction(()=>State.currentDataset==='airports' && document.querySelector('#dataset-table').getAttribute('aria-busy')==='false' && document.querySelector('#dataset-results-status').textContent==='0 records');
        const emptyLibrary = await page.evaluate(()=>({heading:document.querySelector('#dataset-empty-state h3').textContent,filter:State.filter,filters:State.libraryFilters,total:State.cache.airports.length}));
        assert.equal(emptyLibrary.heading,'No records yet',JSON.stringify(emptyLibrary));
        assert.equal(await page.locator('#dataset-add-button span').textContent(),'Add airport');
        await page.locator('.library-overview-card[data-dataset-key="cities"]').click();
        await page.waitForFunction(()=>State.currentDataset==='cities' && document.querySelector('#dataset-table').getAttribute('aria-busy')==='false');
        await page.evaluate(()=>document.querySelector('#toast-region')?.replaceChildren());
        if (process.env.UI_SCREENSHOT_DIR) fs.mkdirSync(process.env.UI_SCREENSHOT_DIR,{recursive:true});
        for (const width of [1440,390]) {
            await page.setViewportSize({width,height:900});
            await page.waitForTimeout(150);
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),`Library overflow at ${width}`);
            if (width === 390) assert.equal(await page.locator('.library-card-actions').first().evaluate(element=>getComputedStyle(element).opacity),'1');
            if (process.env.UI_SCREENSHOT_DIR) {
                await page.screenshot({path:path.join(process.env.UI_SCREENSHOT_DIR,`library-stage5-${width}.png`),fullPage:true});
            }
        }
        await page.evaluate(()=>{ navigateTo('profile', false); history.replaceState({}, '', '/'); });
        await page.waitForFunction(()=>State.cache.stats?.totals.flights===0);
        empty = true;
        await page.reload({waitUntil:'networkidle'});
        await page.waitForFunction(()=>State.cache.stats?.totals.flights===0);
        await page.locator('[data-journey-tab="statistics"]').click();
        assert.equal(await page.locator('.donut-sample-count').last().textContent(),'No data available');
        await page.goto('http://ui.test/flights/completed',{waitUntil:'networkidle'});
        assert.equal(await page.locator('#flights-empty-state h3').textContent(),'No completed flights');
        empty = false;
        await page.reload({waitUntil:'networkidle'});
        assert.deepEqual(await page.locator('.flight-summary-number').allTextContents(),['TEST1']);
        await page.click('[data-flight-page="upcoming"]');
        await page.reload({waitUntil:'networkidle'});
        assert.deepEqual(await page.locator('.flight-summary-number').allTextContents(),['TEST2']);
        await page.setViewportSize({width:320,height:740});
        await page.evaluate(()=>navigateTo('profile'));
        await page.click('[data-journey-tab="statistics"]');
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForSelector('.flight-track-controls [data-play]');
        assert.equal(await page.textContent('.flight-track-header h3'),'Partial track');
        const refreshButton = page.getByRole('button',{name:'Refresh via AeroAPI'});
        assert.ok(await refreshButton.isVisible());
        assert.ok(await refreshButton.evaluate(el=>el.offsetHeight >= 44 && el.offsetWidth >= el.parentElement.clientWidth - 40
            && getComputedStyle(el).borderStyle === 'solid' && getComputedStyle(el).backgroundColor !== 'rgba(0, 0, 0, 0)'));
        const rate = page.locator('.flight-track-section .track-speed-select');
        assert.equal(await rate.inputValue(),'30');
        assert.equal(await page.evaluate(()=>defaultPlaybackSpeed(12*3600000)),900);
        await rate.selectOption('3600');
        assert.ok(await rate.evaluate(el=>el.closest('.track-controls-row').offsetHeight <= 48));
        const seek = value => page.locator('.flight-track-section input[type="range"]').evaluate((slider,v)=>{
            slider.value = v;
            slider.dispatchEvent(new Event('input'));
        },value);
        await seek(30000);
        assert.equal(await page.textContent('[data-alt]'),'500 m');
        assert.equal(await page.textContent('[data-speed]'),'200 km/h');
        await page.click('.flight-track-section .track-expand');
        const viewer = page.locator('.track-viewer[open]');
        assert.equal(await viewer.locator('.track-plot').count(),2);
        assert.equal(await viewer.locator('.track-speed-select').inputValue(),'3600');
        assert.equal(await viewer.locator('.track-metrics strong').first().textContent(),'9.1%');
        assert.equal(await viewer.locator('.track-metrics strong').nth(1).textContent(),'≈ 426 km');
        assert.equal(await viewer.locator('input[type=range]').inputValue(),'30000');
        await viewer.locator('[data-map-only]').click();
        assert.ok(await viewer.locator('.flight-track-controls').isHidden());
        await viewer.locator('[data-map-only]').click();
        await page.setViewportSize({width:844,height:390});
        assert.ok(await viewer.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
        await page.keyboard.press('Escape');
        await viewer.waitFor({state:'hidden'});
        await page.setViewportSize({width:320,height:740});
        await seek(330000);
        assert.ok(await page.isVisible('[data-gap]'));
        assert.equal(await page.textContent('[data-alt]'),'— m');
        assert.equal(await page.locator('.track-plane').evaluate(el=>el.style.opacity),'0');
        await page.click('[data-skip]');
        assert.equal(await page.locator('.flight-track-section input[type=range]').inputValue(),'660000');
        await page.click('[data-focus]');
        await page.waitForSelector('.track-focused [data-play]');
        assert.ok(await page.isVisible('#flight-map'));
        assert.ok((await page.textContent('.track-focus-heading')).includes('TEST1'));
        assert.ok(await page.evaluate(()=>State.map.getBounds().getEast()-State.map.getBounds().getWest()<60));
        await page.click('.track-focused .track-expand:visible');
        await viewer.locator('[data-close]').click();
        await page.click('.track-focused [data-play]');
        await page.click('.track-focus-heading button');
        assert.equal(await page.locator('.track-focused').count(),0);
        estimated = true;
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForSelector('[data-status="estimated"]');
        assert.match(await page.textContent('.flight-track-section [data-description]'),/10-day/);
        assert.ok(await page.isHidden('.flight-track-section [data-refresh]'));
        assert.ok(await page.isHidden('.flight-track-controls'));
        await page.click('[data-focus]');
        assert.ok(await page.isHidden('.track-focused .flight-track-controls'));
        assert.equal(await page.locator('.track-plane').count(),0);
        await page.click('.track-focus-heading button');
        await page.setViewportSize({width:390,height:844});
        await page.evaluate(()=>openEntityPanel('flights',1));
        await page.waitForSelector('.flight-mini-map.leaflet-container');
        assert.deepEqual(await page.locator('.ticket-date > div').allTextContents(),['2024-01-02','2024-01-02']);
        assert.deepEqual(await page.locator('.ticket-label > div').allTextContents(),['Actual','Scheduled']);
        assert.match(await page.innerText('.ticket-plan'),/2024-01-01 23:55/);
        assert.doesNotMatch(await page.innerText('.flight-facts'),/B-N123AA/);
        const preview = await page.locator('.flight-mini-map').boundingBox();
        assert.ok(preview.y + preview.height < 844);
        const swipeDetail = async (x,y,dx,dy) => {
            const touch = (type,touchPoints) => cdp.send('Input.dispatchTouchEvent',{type,touchPoints});
            await touch('touchStart',[{x,y}]);
            for (let i=1;i<=6;i++) await touch('touchMove',[{x:x+dx*i/6,y:y+dy*i/6}]);
            await touch('touchEnd',[]);
        };
        await swipeDetail(180,preview.y+100,0,-160);
        await page.waitForFunction(()=>document.querySelector('#entity-panel-body').scrollTop>30);
        assert.equal(weatherRequests,0);
        await Promise.all([page.waitForResponse(r=>r.url().endsWith('/metar/TSTX')),page.click('[data-weather] summary')]);
        assert.equal(weatherRequests,1);
        await page.evaluate(()=>openEntityPanel('airports',1));
        await swipeDetail(105,28,145,0);
        await page.waitForSelector('.flight-ticket');
        assert.equal(await page.locator('#entity-panel-body').evaluate(el=>el.scrollTop),0);
        await swipeDetail(170,28,0,130);
        assert.ok(await page.isHidden('#entity-panel'));
        await page.click('.journey-next-all');
        assert.equal(new URL(page.url()).pathname,'/flights/upcoming');
        assert.deepEqual(nativeDialogs,[],'Routine interactions must not use blocking browser dialogs');
        assert.deepEqual(errors,[]);
        console.log('Stage 2 browser checks passed: six widths, tabs, scope, charts, map, metric switch, empty data.');
    } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1)});
