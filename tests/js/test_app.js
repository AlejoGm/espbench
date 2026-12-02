// bench-master como app (D13/D14) en espbench.js: la base de las páginas de un bench, features de /api/version,
// el monitor adentro de la app, alertas y reservas por usuario. node --test tests/js/test_app.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');

const O = 'http://sensibox:8090';

test('basePath: las páginas de un bench en la app van a /bench/<n>/ (api, ws y el token de auth.js)', () => {
    assert.equal(EB.basePath('/benches/sensibox'), '/bench/sensibox/');
    assert.equal(EB.basePath('/benches/sensibox/'), '/bench/sensibox/');
    assert.equal(EB.basePath('/benches/lab%20ba/esp-slot1'), '/bench/lab%20ba/');
    // lo de antes no cambia: la Pi, el proxy y las páginas del master que no son de un bench
    assert.equal(EB.basePath('/'), '/');
    assert.equal(EB.basePath('/device.html'), '/');
    assert.equal(EB.basePath('/bench/pi1/device.html'), '/bench/pi1/');
    assert.equal(EB.basePath('/benches'), '/');
    assert.equal(EB.basePath('/benches/'), '/benches/');
    assert.equal(EB.basePath('/reservas'), '/');
});

test('wsUrl: el monitor en la app abre el WebSocket por el proxy del bench', () => {
    const loc = {protocol: 'http:', host: 'sensibox:8090', pathname: '/benches/sensibox/ttyUSB0'};
    assert.equal(EB.wsUrl(loc, 'ws/device/ttyUSB0'), 'ws://sensibox:8090/bench/sensibox/ws/device/ttyUSB0');
    assert.equal(EB.wsUrl({protocol: 'https:', host: 'pi', pathname: '/device.html'}, 'ws/x'), 'wss://pi/ws/x');
});

test('hasFeature: lo que dice /api/version; sin features (bench anterior), null', () => {
    const v = {version: '0.60.0', features: ['props', 'wifi']};
    assert.equal(EB.hasFeature(v, 'props'), true);
    assert.equal(EB.hasFeature(v, 'logcat'), false);
    assert.equal(EB.hasFeature({version: '0.50.0'}, 'props'), null);
    assert.equal(EB.hasFeature(null, 'props'), null);
    assert.equal(EB.hasFeature({features: 'props'}, 'props'), null);      // roto: como si no estuviera
});

test('metaSupported: features gana; sin features, lo de antes (404 del catálogo, device sin note/props)', () => {
    const d = {mac: 'AA', note: null, props: {}};
    assert.equal(EB.metaSupported(d, 200, {features: ['props']}), true);
    assert.equal(EB.metaSupported(d, 200, {features: ['wifi']}), false);
    assert.equal(EB.metaSupported({mac: 'AA'}, null, {features: ['props']}), true);
    assert.equal(EB.metaSupported(d, 404, {version: 'x'}), false);
    assert.equal(EB.metaSupported({mac: 'AA'}, 200), false);
    assert.equal(EB.metaSupported(d, null), null);
    assert.equal(EB.metaSupported(d, 200), true);
});

test('monitorNav en la app: vuelve a donde estabas, si no a Placas; los chips filtran en Placas', () => {
    const p = '/benches/sensibox/esp-slot1';
    assert.deepEqual(EB.monitorNav(p, '', O), {home: '/', href: '/', master: 'sensibox', app: true});
    assert.equal(EB.monitorNav(p, O + '/benches/sensibox?tab=placas&q=lte', O).href, '/benches/sensibox?tab=placas&q=lte');
    assert.equal(EB.monitorNav(p, O + '/reservas', O).href, '/reservas');
    assert.equal(EB.monitorNav(p, O + '/?group=bench', O).href, '/?group=bench');
    assert.equal(EB.monitorNav('/benches/lab%20ba/t', '', O).master, 'lab ba');
    // no cuenta: otro origen, el mismo monitor (recargar) o una URL del proxy
    assert.equal(EB.monitorNav(p, 'http://pi:8080/', O).href, '/');
    assert.equal(EB.monitorNav(p, O + p, O).href, '/');
    assert.equal(EB.monitorNav(p, O + '/bench/sensibox/device.html?tty=x', O).href, '/');
    assert.equal(EB.monitorNav(p, 'no es url', O).href, '/');
    assert.equal(EB.navFilterHref(EB.monitorNav(p, '', O), 'chip:esp32'), '/?q=chip%3Aesp32');
});

const NOW = new Date(2026, 11, 2, 15, 0, 0).getTime();
const sec = NOW / 1000;
const iso = (s) => EB.isoLocal(s);

test('masterAlerts: benches caídos, eventos de la actividad, placas sin log y tests con fallas; la más nueva primero', () => {
    const benches = [{name: 'pi1', online: true}, {name: 'pi2', online: false, last_seen: iso(sec - 600), url: 'http://pi2:8080'}];
    const extra = {pi1: {activity: {devices: {ttyUSB0: {key: 'lte-02', recent: [
        {ts: iso(sec - 60), type: 'panic', detail: {reason: 'LoadProhibited'}, cursor: 's:1'},
        {ts: iso(sec - 120), type: 'flash', detail: {user: 'alejo'}, cursor: 's:2'},
        {ts: iso(sec - 30), type: 'boot_loop', detail: {phase: 'end'}, cursor: 's:3'},     // el fin de un loop no
        {ts: iso(sec - 40), type: 'raro', detail: {}}                                      // un tipo desconocido no
    ]}}}}};
    const devices = [
        {bench: 'pi1', tty_name: 'ttyUSB1', device_key: 'mudo', status: 'RUNNING', state: 'monitoring', last_log_epoch: sec - 900},
        {bench: 'pi1', tty_name: 'ttyUSB2', device_key: 'tester', test: {run_id: 'r1', status: 'done', total: 4, passed: 3, failed: 1,
                                                                         ended: sec - 300, updated: sec - 300}}
    ];
    const href = (b, tty, ev) => `/benches/${b}/${tty}` + (ev ? '#' + ev.cursor : '');
    const a = EB.masterAlerts(benches, extra, devices, {href, benchHref: (b) => '/benches/' + b.name, now: NOW});
    assert.deepEqual(a.map(x => x.type), ['panic', 'flash', 'tests', 'down', 'silent']);
    assert.deepEqual(a[0], {id: 'pi1:ttyUSB0:' + iso(sec - 60) + ':panic', type: 'panic', who: 'lte-02', sub: 'pi1, LoadProhibited',
                            ts: iso(sec - 60), href: '/benches/pi1/ttyUSB0#s:1', bench: 'pi1', tty: 'ttyUSB0'});
    assert.equal(a[1].sub, 'pi1, alejo');
    assert.equal(a.find(x => x.type === 'down').href, '/benches/pi2');
    assert.equal(a.find(x => x.type === 'tests').sub, 'pi1, 1 de 4 fallaron');
    assert.equal(a.find(x => x.type === 'silent').href, '/benches/pi1/ttyUSB1');
    assert.deepEqual(EB.masterAlerts([], {}, []), []);
});

test('masterAlerts: una placa de un bench caído no está "sin log" (no se sabe)', () => {
    const d = {bench: 'pi2', tty_name: 't', status: 'RUNNING', state: 'monitoring', last_log_epoch: sec - 900, bench_online: false};
    assert.deepEqual(EB.masterAlerts([], {}, [d], {now: NOW}), []);
});

test('reservationsByUser: por usuario, con sus agentes anidados; locks del flash incluidos; vencidas no', () => {
    const until = (s) => ({lock_expires_epoch: sec + s});
    const devices = [
        {bench: 'pi1', tty_name: 'a', device_key: 'zeta', lock_user: 'alejo', ...until(600)},
        {bench: 'pi1', tty_name: 'b', device_key: 'alfa', lock_user: 'alejo/ota-pr123', ...until(600)},
        {bench: 'pi2', tty_name: 'c', device_key: 'beta', lock_user: 'alejo-ota', ...until(600)},     // convención vieja
        {bench: 'pi2', tty_name: 'd', device_key: 'gama', lock_user: 'alejo/ota-pr123', ...until(600)},
        {bench: 'pi1', tty_name: 'e', device_key: 'flash', lock_user: 'Ana'},                          // lock del flash
        {bench: 'pi1', tty_name: 'f', device_key: 'vieja', lock_user: 'juan', ...until(-10)},          // vencida
        {bench: 'pi1', tty_name: 'g', device_key: 'libre'}
    ];
    const r = EB.reservationsByUser(devices, NOW);
    assert.deepEqual(r.map(u => [u.owner, u.total]), [['alejo', 4], ['ana', 1]]);
    const alejo = r[0];
    assert.deepEqual(alejo.boards.map(x => x.d.device_key), ['zeta']);
    assert.deepEqual(alejo.agents.map(a => [a.agent, a.holder, a.boards.map(x => x.d.device_key)]),
                     [['ota', 'alejo-ota', ['beta']], ['ota-pr123', 'alejo/ota-pr123', ['alfa', 'gama']]]);
    assert.equal(alejo.boards[0].lock.reservation, true);
    assert.equal(r[1].boards[0].lock.reservation, false);
    assert.deepEqual(EB.reservationsByUser([], NOW), []);
});
