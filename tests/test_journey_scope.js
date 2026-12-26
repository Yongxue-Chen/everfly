const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const context = vm.createContext({});
vm.runInContext(fs.readFileSync('static/js/journey-stats.js', 'utf8'), context);
const flights = [
    { id: 1, date: '2024-01-01', origin_airport_id: 1, dest_airport_id: 2, origin_city_id: 1, dest_city_id: 2, origin_code: 'AAA', dest_code: 'BBB', distance: 1000, duration_actual: 0, duration_scheduled: 120, airline_id: 1, airline_name: 'Test', seat_number: '1A', seat_type: 'Aisle', std: '2024-01-01 10:00', atd: '2024-01-01 10:05', sta: '2024-01-01 12:00', ata: '2024-01-01 12:10' },
    { id: 2, date: '2025-01-01', origin_airport_id: 2, dest_airport_id: 3, origin_city_id: 2, dest_city_id: 3, origin_code: 'BBB', dest_code: 'CCC', distance: 8000, duration_scheduled: 600, seat_number: '2A' },
    { id: 3, date: '2099-01-01', distance: 99999, duration_scheduled: 9999 }
];
const cities = [{ id: 1, name: 'A', country: 'China', country_code: 'CN', continent: 'Asia' }, { id: 2, name: 'B', country: 'China', country_code: 'CN', continent: 'Asia' }, { id: 3, name: 'C', country: 'UK', country_code: 'GB', continent: 'Europe' }];
const completed = f => f.date < '2026-01-01';
const selected = context.selectJourneyFlights(flights, 'all', 'completed', completed);
assert.equal(selected.length, 2);
assert.equal(context.selectJourneyFlights(flights, '2099', 'completed', completed).length, 0);
assert.equal(context.selectJourneyFlights(flights, '2099', 'pending', completed).length, 1);
assert.equal(context.selectJourneyFlights(flights, 'all', 'all', completed).length, 3);
const before = JSON.stringify(flights);
const stats = context.aggregateJourneyStats(selected, cities);
assert.equal(stats.totals.distance, 9000);
assert.equal(stats.totals.duration, 600, 'Actual zero must not fall back to scheduled time');
assert.equal(stats.totals.airports, 3);
assert.equal(stats.totals.countries, 2);
assert.equal(stats.cumulative_airports_by_year[0].count, 2);
assert.equal(stats.cumulative_airports_by_year[1].count, 3);
assert.equal(stats.quality.on_time_performance.total_tracked, 1);
assert.equal(stats.quality.on_time_performance.on_time_rate, 100);
assert.equal(stats.distributions.route_distance_buckets.reduce((sum, b) => sum + b.count, 0), 2);
assert.equal(stats.records.longest_distance.id, 2);
assert.equal(context.journeySeatType(flights[0]), 'Aisle');
assert.equal(context.journeySeatType(flights[1]), 'Unknown', 'Do not infer placement from seat letters');
assert.equal(JSON.stringify(flights), before);
const arrival = (sta, ata) => ({ date: '2025-01-01', sta, ata });
const punctual = [
    arrival('2025-01-01 12:00', '2025-01-01 11:30'),
    arrival('2025-01-01 12:00:00', '2025-01-01 12:14:59'),
    arrival('2025-01-01 12:00', '2025-01-01 12:15'),
    arrival('2025-01-01 23:50', '2025-01-02 00:20'),
    // A late departure that still arrives on time is on time.
    { ...arrival('2025-01-01 12:00', '2025-01-01 12:05'), std: '2025-01-01 10:00', atd: '2025-01-01 10:40' },
    arrival('2025-01-01 12:00', null), arrival('2025-01-01 12:00', 'bad')
];
assert.equal(punctual.map(context.flightPunctuality).join(), 'onTime,onTime,delayed,delayed,onTime,,');
const otp = context.aggregateJourneyStats(punctual, []).quality.on_time_performance;
assert.deepEqual([otp.total_tracked, otp.on_time, otp.delayed, otp.on_time_rate], [5, 3, 2, 60]);
const mixed = [
    { id: 1, date: '2025-01-01', distance: 1000, duration_actual: 100, origin_code: 'AAA', dest_code: 'BBB' },
    { id: 2, date: '2025-02-01', distance: 0, distance_estimated: 300, duration_scheduled: 60 },
    { id: 3, date: '2099-01-01', distance_estimated: 9000, duration_planned: 700, origin_code: 'BBB', dest_code: 'CCC' }
];
const split = context.aggregateJourneyStats(mixed, [], completed);
assert.equal(split.totals.distance, 1300);
assert.equal(split.totals.duration, 160);
assert.equal(JSON.stringify(split.planned), '{"flights":1,"distance":9000,"duration":700}');
assert.equal(split.records.longest_distance.id, 1, 'A planned flight is not a record');
assert.equal(split.distance_by_year.find(y => y.year === 2099).distance, 9000);
assert.equal(split.distributions.route_distance_buckets.find(b => b.name === 'Unknown').count, 0);
assert.equal(context.aggregateJourneyStats([mixed[2]], [], completed).records.longest_distance.distance, 9000);
const empty = context.aggregateJourneyStats([], []);
assert.equal(empty.totals.flights, 0);
assert.equal(empty.quality.on_time_performance.on_time_rate, null);
assert.equal(empty.top.airports.length, 0);
const future = { date: '2099-01-01', flight_number: 'MH003' };
assert.equal(context.journeyMissingFields(future, () => false).length, 0);
assert.equal(context.journeyMissingFields({ ...future, flight_number: '' }, () => false)[0], 'flight_number');
assert.equal(context.journeyMissingFields({ ...future, date: '' }, () => false)[0], 'date');
assert.equal(context.journeyMissingFields({ ...future, date: '2026-02-30' }, () => false)[0], 'date');
assert.equal(context.journeyMissingFields(future, () => true).length, 4);
assert.equal(Object.keys(context.aggregateJourneyStats([future], [], () => false).quality).filter(k=>k.startsWith('missing_')).length, 0);
const app = fs.readFileSync('static/js/app.js', 'utf8');
context.State = { journeyYear: '2024' };
context.Date = class extends Date { constructor(...args) { super(...(args.length ? args : [2026, 9, 15])); } };
vm.runInContext(app.slice(app.indexOf('function parseLocalMonth('), app.indexOf('function isLowCostAirline(')), context);
assert.equal(context.buildRecentTwelveMonths([{ month: '2099-01', count: 9 }])[11].month, '2026-10');
assert.equal(context.buildRecentTwelveMonths([])[0].month, '2025-11');
assert.equal(context.buildContinuousYears({ flights_by_year: [{ year: 2024 }] }).length, 1);
console.log('Journey scope checks passed: filtering, aggregates, cumulative totals, empty states, seats and month range.');

const aircraft = [
    ['Airbus','319','100','319-111'], ['Airbus','A320','200','A320-214'],
    ['Airbus','321','200','321-251'], ['Airbus','330','300','330-343'],
    ['Boeing','737','800','737-8AS'], ['Boeing','737','800','737-89P'],
    ['Boeing','737','MAX 8','737-MAX 8-200'], ['Embraer','190','100','190-100']
].map(([manufacturer,aircraft_base_model,aircraft_series,name],i)=>({
    manufacturer, aircraft_base_model, aircraft_series, aircraft_model:manufacturer+' '+name, aircraft_model_id:i+1
}));
const families = context.aircraftRanking([...aircraft,{}],'family');
assert.equal(families.length,4);
assert.equal(families[0].name,'Airbus A320 Family');
assert.equal(families[0].count,3);
assert.equal(context.aircraftRanking(families[0].flights,'model').length,3);
const boeing = context.aircraftRanking(families[1].flights,'model');
assert.equal(boeing[0].name,'Boeing 737-800');
assert.equal(boeing[0].count,2);
assert.equal(boeing[1].name,'Boeing 737 MAX 8');
assert.equal(context.aircraftRanking(boeing[0].flights,'variant').length,2);
assert.equal(context.aircraftRanking(aircraft,'manufacturer')[0].count,4);
for (const model of ['318','A319','A320neo','321-251N','A321XLR']) {
    assert.equal(context.aircraftLabels({manufacturer:'Airbus',model}).family,'Airbus A320 Family');
}
assert.equal(context.aircraftLabels({manufacturer:'Airbus',model:'A220'}).family,'Airbus A220');
assert.equal(context.aircraftLabels({manufacturer:'Boeing',model:'737-800'}).family,'Boeing 737');
assert.equal(context.aircraftLabels({manufacturer:'Other',model:'319'}).family,'Other 319');

const visits = [
    {id:1,date:'2025-02-01',origin_city_id:1,dest_city_id:'1',airline_id:1},
    {id:2,date:'2025-01-01',origin_city_id:1,dest_city_id:2,airline_id:1},
    {id:3,date:'2099-05-01',origin_city_id:1,dest_city_id:2},
    {id:4,date:'2099-04-01',origin_city_id:1,dest_city_id:2}
];
const history = context.libraryFlightIndex(visits,'cities',completed);
assert.equal(history.get('1').past.length,2);
assert.equal(history.get('1').last,'2025-02-01');
assert.equal(history.get('1').next,'2099-04-01');
assert.equal(context.libraryFlightIndex(visits,'airlines',completed).size,1);
assert.equal(context.libraryFlightIndex(visits,'airports',completed).size,0);
