// Admin de un bench desde la UI (bench.js, auth.js): forzar el update o la limpieza con placas en uso, y el aviso de un
// bench anterior a la identidad por Tailscale (D15) en vez de la barra de clave. node --test tests/js/test_bench_admin.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');
const {makeAuth} = require('../../remote/dashboard/auth.js');

const BUSY = {detail: {error: 'busy', message: 'bench ocupado: ttyUSB2 reservada por facundo-pr134 (force: true para actualizar igual)'}};
const RUNNING = {detail: {error: 'busy', message: 'ya hay un update corriendo (bajando 0.63.0)'}};
const boards = [{name: 'lte-02', why: 'reservada por facundo-pr134'}, {name: 'wifi-01', why: 'flasheando'}];

test('canForceBench: admin por whoami; sin usuarios, el del token (o todos si el bench no tiene ni token)', () => {
    const users = {users: {mode: 'optional', version: 3}, auth: true};
    assert.equal(EB.canForceBench({role: 'admin', auth: 'user'}, users), true);
    assert.equal(EB.canForceBench({role: 'user', auth: 'user'}, users), false);
    assert.equal(EB.canForceBench({role: null, auth: null}, users), false);
    assert.equal(EB.canForceBench(null, users), false);
    assert.equal(EB.canForceBench({auth: 'token'}, {users: null, auth: true}), true);
    assert.equal(EB.canForceBench({auth: null}, {users: null, auth: true}), false);
    assert.equal(EB.canForceBench({auth: null}, {users: null, auth: false}), true);       // bench sin token ni usuarios: todo abierto
    assert.equal(EB.canForceBench(null, null), false);
});

test('forceableBusy: el 409 "bench ocupado" sí; el de un update corriendo, otro error o un 409 sin busy, no', () => {
    assert.equal(EB.forceableBusy(409, BUSY), true);
    assert.equal(EB.forceableBusy(409, RUNNING), false);
    assert.equal(EB.forceableBusy(409, {detail: {error: 'locked', message: 'force'}}), false);
    assert.equal(EB.forceableBusy(403, BUSY), false);
    assert.equal(EB.forceableBusy(409, null), false);
});

test('forceView: el interruptor solo a un admin con placas en uso (o si el bench dijo ocupado); force solo prendido', () => {
    assert.deepEqual(EB.forceView({admin: false, busy: boards, checked: true, body: {ref: 'main'}}),
                     {offer: false, on: false, body: {ref: 'main'}, confirm: null});
    assert.deepEqual(EB.forceView({admin: true, busy: [], body: {}}), {offer: false, on: false, body: {}, confirm: null});
    const off = EB.forceView({admin: true, busy: boards, checked: false, body: {}});
    assert.deepEqual([off.offer, off.on, off.body, off.confirm], [true, false, {}, null]);
    const on = EB.forceView({admin: true, busy: boards, checked: true, body: {ref: 'v0.63.0'}});
    assert.deepEqual(on.body, {ref: 'v0.63.0', force: true});
    assert.equal(on.confirm, 'Se cortan las sesiones de lte-02 (reservada por facundo-pr134), wifi-01 (flasheando). ¿Forzar igual?');
    // el bench contestó ocupado sin que la UI lo supiera (la limpieza): se ofrece igual
    const late = EB.forceView({admin: true, busy: [], busyError: 'bench ocupado', checked: true, body: {days: 14}});
    assert.deepEqual([late.offer, late.body], [true, {days: 14, force: true}]);
    assert.match(late.confirm, /las placas en uso/);
    assert.deepEqual(EB.forceView().body, {});
});

test('preIdentityBench / blockedWriteNotice: con usuarios y anterior a D15 (0.62.0, o sin el feature tailscale)', () => {
    const europa = {name: 'europa', version: '0.61.1', users: {mode: 'optional', version: 12}, features: ['users', 'sessions']};
    assert.equal(EB.preIdentityBench(europa), true);
    const n = EB.blockedWriteNotice(europa);
    assert.equal(n.name, 'europa');
    assert.equal(n.version, '0.61.1');
    assert.match(n.text, /^Este bench es anterior a la identidad por Tailscale: el master no puede escribirle\. Actualizalo una vez por ssh \(sudo espbench-update --release\) e importá el users\.json del master\.$/);
    assert.match(n.href, /PI_CHECKLIST\.md#p9/);
    // D15 sin el feature (0.62.x), con el feature, o una rama ("dev"): no
    assert.equal(EB.preIdentityBench(Object.assign({}, europa, {version: '0.62.1'})), false);
    assert.equal(EB.preIdentityBench(Object.assign({}, europa, {features: ['users', 'tailscale']})), false);
    assert.equal(EB.preIdentityBench(Object.assign({}, europa, {version: 'dev'})), false);
    // sin usuarios (solo el token de la API): la barra del token sigue sirviendo
    assert.equal(EB.preIdentityBench({version: '0.50.0', users: null, auth: true}), false);
    assert.equal(EB.blockedWriteNotice({version: '0.50.0'}), null);
    assert.equal(EB.blockedWriteNotice(null), null);
});

test('versionAtLeast', () => {
    assert.equal(EB.versionAtLeast('0.61.1', '0.62.0'), false);
    assert.equal(EB.versionAtLeast('0.62.0', '0.62.0'), true);
    assert.equal(EB.versionAtLeast('1.0.0', '0.62.0'), true);
    assert.equal(EB.versionAtLeast('0.9.10', '0.10.0'), false);
    assert.equal(EB.versionAtLeast('feat/x', '0.62.0'), true);
});

function store() {
    const m = new Map();
    return {getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k)};
}
const resp = (status) => ({status, ok: status < 400, json: () => Promise.resolve({}), url: 'http://m/bench/europa/api/x'});

test('auth.js: un 401/403 de un bench anterior a D15 muestra el aviso y no la barra; otro bench, la barra que corresponde', async () => {
    const old = {name: 'europa', version: '0.61.1', users: {mode: 'optional', version: 12}};
    const run = async (version, status) => {
        const asked = [], notices = [];
        const a = makeAuth({EB, base: '/bench/europa/', fetch: () => Promise.resolve(resp(status)), storage: store(),
                            version: () => Promise.resolve(version),
                            ask: (k) => { asked.push(k); return Promise.resolve(null); },
                            blocked: (v) => { const n = EB.blockedWriteNotice(v); if (n) notices.push(n); return n; }});
        const r = await a.fetch('api/devices/x', {method: 'PATCH'});
        return {status: r.status, asked, notices};
    };
    let x = await run(old, 401);
    assert.deepEqual([x.status, x.asked.length, x.notices.length], [401, 0, 1]);
    x = await run(old, 403);
    assert.deepEqual([x.status, x.asked.length, x.notices.length], [403, 0, 1]);
    x = await run(Object.assign({}, old, {version: '0.63.0'}), 401);       // con usuarios: la barra de Tailscale
    assert.deepEqual([x.asked, x.notices.length], [['tailscale'], 0]);
    x = await run({version: '0.50.0', auth: true}, 401);                   // solo token: la barra del token
    assert.deepEqual([x.asked, x.notices.length], [['token'], 0]);
});
