// Dashboard v3 (spec bench-v3 §7.2) en espbench.js: KPIs, matriz de disponibilidad, mapa de calor, tabla y vistas.
// node --test tests/js/test_dash.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');

const NOW = new Date(2026, 11, 2, 15, 0, 0).getTime();
const sec = NOW / 1000;
const base = {status: 'RUNNING', state: 'monitoring', health: {}};
const dev = (name, extra) => Object.assign({}, base, {tty_name: 'tty-' + name, device_key: name, mac: 'MAC-' + name}, extra);

const CATALOG = [
    {id: 'estado', values: [{id: 'no-tocar', exclude_pick: true}, {id: 'testeando'}]},
    {id: 'chip', values: [{id: 'esp32', label: 'ESP32'}, {id: 'esp32-s3', label: 'ESP32-S3'}]},
    {id: 'conectividad', multi: true, values: [{id: 'wifi', label: 'WiFi'}, {id: 'lte', label: 'LTE'}]}
];

const OK = dev('ok', {props: {chip: 'esp32-s3', conectividad: ['wifi', 'lte']}});
const PANIC = dev('panic', {health: {panics: 2}, props: {chip: 'esp32-s3', conectividad: ['lte']}});
const RESV = dev('resv', {lock_user: 'ana', lock_expires_epoch: sec + 600, props: {chip: 'esp32'}});
const FLASHLOCK = dev('flock', {lock_user: 'juan'});                              // lock del flash: no es reserva
const AVOID = dev('avoid', {props: {estado: 'no-tocar', chip: 'esp32'}});
const DOWN = dev('down', {bench: 'pi2', bench_online: false, props: {chip: 'esp32-s3', conectividad: ['wifi']}});
const ALL = [OK, PANIC, RESV, FLASHLOCK, AVOID, DOWN];
const CTX = {catalog: CATALOG, now: NOW};

test('boardKpis/kpiMatch: en línea, libres (el criterio de pick), reservadas, con problemas, no tocar, benches caídos', () => {
    const k = EB.boardKpis(ALL, CTX, [{name: 'pi1', online: true}, {name: 'pi2', online: false}]);
    assert.deepEqual(k, {total: 6, benches: 2, benchesDown: 1, online: 4, free: 1, reserved: 1, problems: 2, avoid: 1, down: 1});
    const ids = (id) => ALL.filter(d => EB.kpiMatch(d, id, CTX)).map(d => d.device_key);
    assert.deepEqual(ids('free'), ['ok']);
    assert.deepEqual(ids('problems'), ['panic', 'down']);
    assert.deepEqual(ids('online'), ['ok', 'resv', 'flock', 'avoid']);
    assert.deepEqual(ids(''), ALL.map(d => d.device_key));
    // en la Pi, sin la lista de benches
    assert.equal(EB.boardKpis(ALL, CTX).benches, null);
    // el catálogo puede ser por placa (bench-master): sin exclude_pick en ese bench, "no tocar" no excluye
    assert.equal(EB.kpiMatch(AVOID, 'avoid', {catalog: () => [{id: 'estado', values: [{id: 'no-tocar'}]}], now: NOW}), false);
});

test('pickKpi: solo los que existen', () => {
    assert.equal(EB.pickKpi('free'), 'free');
    assert.equal(EB.pickKpi('nada'), '');
    assert.equal(EB.pickKpi(null), '');
});

test('kpiStripHtml: el activo, colores, benches caídos solo en el master, no tocar solo si hay, TV sin botones', () => {
    const k = EB.boardKpis(ALL, CTX, [{online: true}, {online: false}]);
    const html = EB.kpiStripHtml(k, 'problems', {benches: true});
    assert.match(html, /<button class="kpi" data-kpi="online" aria-pressed="false"[^>]*>.*<b>4<small>\/6<\/small><\/b>/);
    assert.match(html, /class="kpi bad on" data-kpi="problems" aria-pressed="true"/);
    assert.match(html, /data-kpi="down"[^>]*>.*<b>1<small>\/2<\/small>/);
    assert.match(html, /data-kpi="avoid"/);
    assert.doesNotMatch(EB.kpiStripHtml(k, ''), /data-kpi="down"/);
    const sanas = EB.boardKpis([OK], CTX);
    assert.doesNotMatch(EB.kpiStripHtml(sanas, ''), /data-kpi="avoid"/);
    assert.match(EB.kpiStripHtml(EB.boardKpis([RESV], CTX), ''), /class="kpi warn" data-kpi="free"/);   // ninguna libre
    const tv = EB.kpiStripHtml(k, '', {tv: true});
    assert.doesNotMatch(tv, /<button|data-kpi/);
    assert.match(tv, /<div class="kpi/);
});

test('availabilityMatrix: libres/total por chip × conectividad; multi cuenta en cada celda; orden del catálogo, sin valor al final', () => {
    const m = EB.availabilityMatrix(ALL, CTX);
    assert.deepEqual(m.rows.map(r => r.label), ['ESP32', 'ESP32-S3', 'Sin chip']);
    assert.deepEqual(m.cols.map(c => c.label), ['WiFi', 'LTE', 'Sin conectividad']);
    assert.deepEqual(m.cells['esp32-s3'], {wifi: {free: 1, total: 2}, lte: {free: 1, total: 2}});   // OK en las dos; PANIC y DOWN no libres
    assert.deepEqual(m.cells.esp32, {'': {free: 0, total: 2}});                                       // reservada y no tocar
    assert.deepEqual(m.cells[''], {'': {free: 0, total: 1}});                                         // lock del flash
    // un valor fuera del catálogo va después de los del catálogo
    const raro = dev('raro', {props: {chip: 'esp32-c6'}});
    assert.deepEqual(EB.availabilityMatrix([raro, OK], CTX).rows.map(r => r.id), ['esp32-s3', 'esp32-c6']);
    // el orden con un catálogo por placa (master): ctx.order
    const m2 = EB.availabilityMatrix([OK], {catalog: () => CATALOG, order: CATALOG, now: NOW});
    assert.deepEqual(m2.cols.map(c => c.id), ['wifi', 'lte']);
    assert.deepEqual(EB.availabilityMatrix([], CTX), {rows: [], cols: [], cells: {}});
});

test('matrixLevel, matrixMatch y matrixHtml', () => {
    assert.equal(EB.matrixLevel(0, 3), 'bad');
    assert.equal(EB.matrixLevel(1, 3), 'warn');
    assert.equal(EB.matrixLevel(2, 4), 'ok');
    assert.equal(EB.matrixLevel(1, 1), 'ok');
    assert.equal(EB.matrixMatch(OK, 'esp32-s3|lte'), true);
    assert.equal(EB.matrixMatch(OK, 'esp32-s3|wifi'), true);
    assert.equal(EB.matrixMatch(PANIC, 'esp32-s3|wifi'), false);
    assert.equal(EB.matrixMatch(FLASHLOCK, '|'), true);
    assert.equal(EB.matrixMatch(RESV, 'esp32|'), true);
    assert.equal(EB.matrixMatch(OK, ''), true);
    const m = EB.availabilityMatrix(ALL, CTX);
    const html = EB.matrixHtml(m, 'esp32-s3|lte');
    assert.match(html, /<button class="mx ok on" data-cell="esp32-s3\|lte" title="ESP32-S3 × LTE: 1 libre de 2\nClick: sacar el filtro"><b>1<\/b>\/2<\/button>/);
    assert.match(html, /data-cell="esp32\|"/);
    assert.equal(EB.matrixCellLabel(m, 'esp32|'), 'ESP32 × Sin conectividad');
    assert.equal(EB.matrixHtml({rows: [], cols: [], cells: {}}), '');
});

const hour = (o) => Object.assign({boot: 0, panic: 0, flash: 0}, o);
function buckets(n, marks) {
    const out = [];
    for (let i = 0; i < n; i++) out.push(hour(marks[i] || {}));
    return out;
}

test('heatKind: el peor evento del bucket', () => {
    assert.equal(EB.heatKind({panic: 1, flash: 1, boot: 2}), 'panic');
    assert.equal(EB.heatKind({boot_loop: true}), 'panic');
    assert.equal(EB.heatKind({boot: 1, flash: 1}), 'boot');
    assert.equal(EB.heatKind({test: 3, test_fail: 1, flash: 1}), 'tfail');
    assert.equal(EB.heatKind({flash: 1, test: 2}), 'flash');
    assert.equal(EB.heatKind({test_boot: 1}), 'test');
    assert.equal(EB.heatKind({reserve: true}), '');
    assert.equal(EB.heatKind(null), '');
});

test('heatRows: ordenadas por problemas; las sanas aparte; lo de antes del ACK no cuenta; 7 d en columnas de 4 h', () => {
    const act = {
        ok: {buckets: buckets(24, {20: {flash: 1}, 21: {boot: 1}})},
        acked: {buckets: buckets(24, {2: {panic: 3}}), acked: 10},                    // panics de antes del ACK: sana
        loop: {buckets: buckets(24, {23: {panic: 5, boot_loop: true}})},
        boots: {buckets: buckets(24, {22: {boot: 1}})}
    };
    const devs = [dev('ok'), dev('acked'), dev('loop', {health: {boot_loop: true}}), dev('boots', {status: 'STOPPED'}), dev('nada')];
    const h = EB.heatRows(devs, {act: (d) => act[d.device_key], now: NOW});
    assert.deepEqual(h.rows.map(r => r.d.device_key), ['loop', 'boots']);
    assert.deepEqual(h.healthy.map(r => r.d.device_key), ['acked', 'nada', 'ok']);
    assert.equal(h.rows[0].status.cls, 'bad');
    assert.equal(h.rows[0].cells.length, 24);
    assert.equal(h.rows[0].cells[23].kind, 'panic');
    assert.match(h.rows[0].cells[23].title, /^Hace 1 h: 5 panics, boot loop$/);
    const acked = h.healthy.find(r => r.d.device_key === 'acked');
    assert.equal(acked.cells[2].acked, true);
    assert.equal(h.healthy.find(r => r.d.device_key === 'nada').cells.length, 0);
    assert.equal(h.hours, 24);
    const week = EB.heatRows([dev('ok')], {act: () => ({buckets: buckets(168, {167: {panic: 1}})}), now: NOW});
    assert.equal(week.rows[0].cells.length, 42);
    assert.equal(week.rows[0].cells[41].kind, 'panic');
    assert.equal(week.hours, 168);
});

test('heatmapHtml: filas link al monitor, "+N sanas", expandido y TV sin links', () => {
    const act = {loop: {buckets: buckets(24, {23: {panic: 1}})}, a: {buckets: buckets(24, {})}, b: {buckets: buckets(24, {})}};
    const h = EB.heatRows([dev('loop', {bench: 'pi1'}), dev('a'), dev('b')], {act: (d) => act[d.device_key], now: NOW});
    const href = (d) => '/benches/x/' + d.tty_name;
    const html = EB.heatmapHtml(h, {href, bench: true});
    assert.match(html, /<a class="hrow" href="\/benches\/x\/tty-loop" aria-label="Abrir el monitor de loop" data-tty="tty-loop" data-bench="pi1">/);
    assert.match(html, /<small>pi1<\/small>/);
    assert.match(html, /<button class="heat-more" data-act="heat-expand">\+2 sanas<\/button>/);
    assert.doesNotMatch(html, /tty-a/);
    const open = EB.heatmapHtml(h, {href, expanded: true});
    assert.match(open, /class="hrow sana"[^>]*data-tty="tty-a"/);
    assert.match(open, /data-act="heat-collapse"/);
    const tv = EB.heatmapHtml(h, {href, tv: true});
    assert.doesNotMatch(tv, /<a |<button|data-act/);
    assert.match(tv, /<div class="heat-more">\+2 sanas<\/div>/);
    // sin ninguna con problemas lo dice, y las sanas quedan colapsadas
    assert.match(EB.heatmapHtml({rows: [], healthy: h.healthy, hours: 24}, {href}), /class="heat-ok">Ninguna con problemas en el rango\.<\/div><button class="heat-more"/);
    // en TV sin problemas se ven todas
    assert.match(EB.heatmapHtml({rows: [], healthy: h.healthy, hours: 24}, {tv: true}), /hrow sana/);
});

test('sortBoards/tableValue: estado (lo peor arriba), números, texto; vacíos al final en los dos sentidos; empate por nombre', () => {
    const ctx = {catalog: CATALOG, now: NOW,
                 act: (d) => ({panic: {buckets: buckets(24, {1: {panic: 2}, 5: {panic: 1}})}})[d.device_key] || null};
    const names = (col, dir) => EB.sortBoards(ALL, col, dir, ctx).map(d => d.device_key);
    assert.deepEqual(names('status', 'asc'), ['panic', 'down', 'avoid', 'flock', 'ok', 'resv']);
    assert.deepEqual(names('panics', 'desc').slice(0, 1), ['panic']);
    assert.equal(EB.tableValue(PANIC, 'panics', ctx), 3);
    assert.equal(EB.tableValue(OK, 'panics', {}), 0);
    assert.equal(EB.tableValue(PANIC, 'panics', {}), 2);                // sin actividad: los de health
    assert.deepEqual(names('lock', 'asc'), ['ana', 'juan'].map(u => ALL.find(d => d.lock_user === u).device_key).concat(['avoid', 'down', 'ok', 'panic']));
    assert.deepEqual(names('lock', 'desc').slice(0, 2), ['flock', 'resv']);
    assert.deepEqual(names('chip', 'asc'), ['avoid', 'resv', 'down', 'ok', 'panic', 'flock']);
    const up = dev('up', {health: {last_reset: {ts: EB.isoLocal(sec - 3600)}}});
    assert.equal(Math.round(EB.tableValue(up, 'uptime', ctx)), 3600);
    assert.equal(EB.tableValue(dev('x', {state: 'flashing'}), 'uptime', ctx), null);
    const fl = dev('fl', {last_flash_ts: EB.isoLocal(sec - 60)});
    assert.deepEqual(EB.sortBoards([OK, fl], 'flash', 'desc', ctx).map(d => d.device_key), ['fl', 'ok']);
    assert.deepEqual(EB.sortBoards([OK, fl], 'flash', 'asc', ctx).map(d => d.device_key), ['fl', 'ok']);
    assert.notEqual(EB.sortBoards(ALL, 'name', 'asc', ctx), ALL);         // copia
});

test('sortToggle: la misma columna invierte; otra arranca en su sentido', () => {
    assert.deepEqual(EB.sortToggle({col: 'status', dir: 'asc'}, 'status'), {col: 'status', dir: 'desc'});
    assert.deepEqual(EB.sortToggle({col: 'status', dir: 'asc'}, 'panics'), {col: 'panics', dir: 'desc'});
    assert.deepEqual(EB.sortToggle({col: 'panics', dir: 'desc'}, 'name'), {col: 'name', dir: 'asc'});
    assert.deepEqual(EB.sortToggle(null, 'flash'), {col: 'flash', dir: 'desc'});
});

test('pickSort y pickView', () => {
    assert.deepEqual(EB.pickSort('panics', 'desc'), {col: 'panics', dir: 'desc'});
    assert.deepEqual(EB.pickSort('nada', 'x'), {col: 'status', dir: 'asc'});
    assert.deepEqual(EB.pickSort(), {col: 'status', dir: 'asc'});
    assert.equal(EB.pickView('table', 'heat'), 'table');
    assert.equal(EB.pickView(null, 'heat'), 'heat');
    assert.equal(EB.pickView('nada', null), 'cards');
});

test('boardTableHtml: columnas (bench solo en el master), orden marcado, link al monitor, lock con muñequito, escapado', () => {
    const d = dev('<x>', {bench: 'pi1', lock_user: 'alejo/ota', lock_expires_epoch: sec + 600, fw_version: '1.2.0', fw_project: 'medidor',
                         props: {chip: 'esp32-s3'}, last_flash_ts: EB.isoLocal(sec - 120), last_flash_ok: true, last_flash_user: 'alejo'});
    const html = EB.boardTableHtml([d], {master: true, sort: {col: 'panics', dir: 'desc'}, href: () => '/benches/pi1/tty', ctx: CTX});
    assert.match(html, /<th scope="col" aria-sort="descending"><button data-sort="panics" class="on">Panics<i class="ti ti-chevron-down"/);
    assert.match(html, /data-sort="bench"/);
    assert.match(html, /<a class="mon-link" href="\/benches\/pi1\/tty" title="Abrir el monitor \(log en vivo y consola\)"><i class="ti ti-terminal-2" aria-hidden="true"><\/i><b>&lt;x&gt;<\/b><\/a>/);
    assert.match(html, /<td class="c-chip">ESP32-S3<\/td>/);
    assert.match(html, /<td class="c-lock"><span class="lock"[^>]*><span class="uav[^"]* agent"/);
    assert.match(html, /<td class="c-flash"><span title="[^"]*"><span class="ok-mark">✓<\/span> hace 2 min /);
    assert.match(html, /<td class="c-panics"><span class="dim">0<\/span>/);
    assert.doesNotMatch(EB.boardTableHtml([d], {ctx: CTX}), /data-sort="bench"/);
    assert.match(EB.boardTableHtml([d], {ctx: CTX}), /aria-sort="ascending"><button data-sort="status"/);
});


test('se nota qué se puede tocar: fila de la tabla y del calor abren el monitor, KPIs filtran', () => {
    const d = {tty_name: 'tty', bench: 'pi1', device_key: 'x', state: 'monitoring', status: 'RUNNING'};
    const t = EB.boardTableHtml([d], {href: () => '/benches/pi1/tty'});
    assert.match(t, /<tr data-tty="tty" data-bench="pi1" data-href="\/benches\/pi1\/tty"/);
    assert.match(t, /class="mon-link"[^>]*><i class="ti ti-terminal-2"/);
    const k = EB.kpiStripHtml({online: 1, total: 1, free: 1, reserved: 0, problems: 0, avoid: 0}, 'free');
    assert.match(k, /data-kpi="free"[^>]*title="[^"]*Click: sacar el filtro"/);
    assert.match(k, /data-kpi="online"[^>]*title="[^"]*Click: filtrar"/);
    assert.match(k, /ti-filter-off kpi-f/);
    assert.doesNotMatch(EB.kpiStripHtml({online: 1, total: 1, free: 1, reserved: 0, problems: 0, avoid: 0}, '', {tv: true}), /kpi-f|Click/);
});
