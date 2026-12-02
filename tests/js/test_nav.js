// Navegación de la app de bench-master (D14, nav.js): rutas, hrefs, migas y menú. node --test tests/js/test_nav.js
const test = require('node:test');
const assert = require('node:assert/strict');
const N = require('../../remote/dashboard/nav.js');

test('route: las páginas de la app', () => {
    assert.deepEqual(N.route('/'), {page: 'placas', item: 'placas', bench: null, tty: null});
    assert.equal(N.route('/index.html').page, 'placas');
    assert.deepEqual(N.route('/benches'), {page: 'benches', item: 'benches', bench: null, tty: null});
    assert.equal(N.route('/benches/').page, 'benches');
    assert.deepEqual(N.route('/benches/sensibox'), {page: 'bench', item: 'benches', bench: 'sensibox', tty: null});
    assert.equal(N.route('/benches/sensibox/').page, 'bench');
    assert.deepEqual(N.route('/benches/lab%20ba/esp-slot1'), {page: 'monitor', item: 'benches', bench: 'lab ba', tty: 'esp-slot1'});
    for (const p of ['reservas', 'alertas', 'ajustes']) assert.deepEqual(N.route('/' + p), {page: p, item: p, bench: null, tty: null});
});

test('route: lo que no es de la app (la Pi, el proxy) da null', () => {
    for (const p of ['/device.html', '/bench/pi1/device.html', '/bench/pi1/', '/benches/a/b/c', '/otra', '', null]) {
        assert.equal(N.route(p), null, p);
    }
});

test('benchHref y monitorHref: escapados, con pestaña y con el evento', () => {
    assert.equal(N.benchHref('sensibox'), '/benches/sensibox');
    assert.equal(N.benchHref('sensibox', 'resumen'), '/benches/sensibox');
    assert.equal(N.benchHref('lab ba', 'placas'), '/benches/lab%20ba?tab=placas');
    assert.equal(N.monitorHref('lab ba', 'ttyUSB0'), '/benches/lab%20ba/ttyUSB0');
    assert.equal(N.monitorHref('b', 'esp-slot1', {cursor: 's1:120', type: 'panic'}), '/benches/b/esp-slot1?at=s1%3A120&ev=panic');
    assert.equal(N.monitorHref('b', 't', {type: 'panic'}), '/benches/b/t');                // sin cursor no hay visor
    assert.equal(N.monitorHref('b', 't', {cursor: 'c', type: 'x"><y'}), '/benches/b/t?at=c&ev=xy');
    // la ruta de un monitorHref se lee de vuelta
    assert.deepEqual(N.route(N.monitorHref('lab ba', 'tty USB')), {page: 'monitor', item: 'benches', bench: 'lab ba', tty: 'tty USB'});
});

test('benchTab: ?tab= válido o Resumen', () => {
    assert.equal(N.benchTab('?tab=wifi'), 'wifi');
    assert.equal(N.benchTab('?q=x&tab=mantenimiento'), 'mantenimiento');
    assert.equal(N.benchTab('?tab=nada'), 'resumen');
    assert.equal(N.benchTab(''), 'resumen');
    assert.deepEqual(N.BENCH_TABS.map(t => t[0]), ['resumen', 'placas', 'wifi', 'propiedades', 'mantenimiento']);
});

test('crumbs: Benches › bench › placa', () => {
    assert.deepEqual(N.crumbs(N.route('/benches/sensibox/esp-slot2'), 'lte-02'),
        [{label: 'Benches', href: '/benches'}, {label: 'sensibox', href: '/benches/sensibox?tab=placas'}, {label: 'lte-02', href: null}]);
    assert.equal(N.crumbs(N.route('/benches/sensibox/esp-slot2'))[2].label, 'esp-slot2');   // sin nombre: el tty
    assert.deepEqual(N.crumbs(N.route('/benches/sensibox')), [{label: 'Benches', href: '/benches'}, {label: 'sensibox', href: null}]);
    assert.deepEqual(N.crumbs(N.route('/reservas')), [{label: 'Reservas', href: null}]);
    assert.deepEqual(N.crumbs(null), []);
});

test('crumbsHtml: links, separadores y la última sin link (escapada)', () => {
    const html = N.crumbsHtml(N.crumbs(N.route('/benches/a%3Cb/t'), '<x>'));
    assert.match(html, /<a href="\/benches">Benches<\/a><i class="ti ti-chevron-right"/);
    assert.match(html, /<a href="\/benches\/a%3Cb\?tab=placas">a&lt;b<\/a>/);
    assert.match(html, /<span class="cur" aria-current="page">&lt;x&gt;<\/span><\/nav>$/);
    assert.ok(!html.includes('<x>'));
});

test('sidebarHtml: la página activa, los badges y el tema', () => {
    const html = N.sidebarHtml('alertas', {alertas: 3});
    assert.equal((html.match(/class="nav-item/g) || []).length, 5);
    assert.match(html, /class="nav-item on" href="\/alertas" aria-current="page"/);
    assert.match(html, /data-nav="alertas"><i class="ti ti-bell"[^]*?<b class="nav-badge">3<\/b>/);
    assert.match(html, /data-nav="placas"><i class="ti ti-cpu"[^]*?<b class="nav-badge"><\/b>/);
    assert.match(N.sidebarHtml('placas', {alertas: 250}), /99\+/);
    assert.match(html, /data-theme-toggle/);
});

test('mount/setBadge sin DOM no rompen (node)', () => {
    assert.equal(N.mount(N.route('/')), null);
    N.setBadge('alertas', 2);
});
