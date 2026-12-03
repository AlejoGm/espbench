// Usuarios en el dashboard (F1, spec bench-v3 §4.9): login, EBAuth.fetch con usuario, ticket del WebSocket, muñequito
// y reglas de dueño del lado de la UI. node --test tests/js/test_auth.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');
const {makeAuth} = require('../../remote/dashboard/auth.js');

function storage(init) {
    const m = new Map(Object.entries(init || {}));
    return {getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)),
            removeItem: k => m.delete(k), map: m};
}

// Un bench falso: contesta 401 sin `Bearer alejo:k3y` (o el token) en lo que pide usuario.
function bench(version, opts) {
    opts = opts || {};
    const calls = [];
    const fetch = (url, o) => {
        const auth = ((o && o.headers) || {}).Authorization || null;
        calls.push({url, auth, method: (o && o.method) || 'GET'});
        const ok = auth === 'Bearer alejo:k3y' || (opts.token && auth === 'Bearer ' + opts.token);
        if (url === 'api/ws-ticket') return Promise.resolve(resp(ok ? 200 : 401, {ticket: 't/1'}));
        return Promise.resolve(resp(ok || opts.open ? 200 : 401, {ok: true}));
    };
    return {fetch, calls, version: () => Promise.resolve(version)};
}

function resp(status, body) {
    return {status, ok: status < 400, json: () => Promise.resolve(body)};
}

function auth(b, store, answers) {
    const asked = [];
    const a = makeAuth({EB, base: '/', fetch: b.fetch, storage: store, version: b.version,
                        ask: (kind) => { asked.push(kind); return Promise.resolve(answers.shift() || null); }});
    return {a, asked};
}

test('fetch manda Bearer usuario:clave con login guardado (eb.auth)', async () => {
    const b = bench({users: {mode: 'optional', version: 1}});
    const {a, asked} = auth(b, storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'k3y'})}), []);
    const r = await a.fetch('api/device/ttyUSB0/send', {method: 'POST', headers: {'Content-Type': 'application/json'}});
    assert.equal(r.status, 200);
    assert.equal(b.calls[0].auth, 'Bearer alejo:k3y');
    assert.equal(a.user(), 'alejo');
    assert.deepEqual(asked, []);
});

test('401 con usuarios en el bench: pide login (no el token), lo guarda y reintenta', async () => {
    const b = bench({users: {mode: 'optional', version: 1}});
    const store = storage();
    const {a, asked} = auth(b, store, [{user: 'alejo', key: 'k3y'}]);
    const r = await a.fetch('api/device/ttyUSB0/reserve', {method: 'POST'});
    assert.equal(r.status, 200);
    assert.deepEqual(asked, ['login']);
    assert.deepEqual(JSON.parse(store.map.get('eb.auth')), {user: 'alejo', key: 'k3y'});
    assert.deepEqual(b.calls.map(c => c.auth), [null, 'Bearer alejo:k3y']);
});

test('sin usuarios en el bench: el token de la API de siempre, por bench', async () => {
    const b = bench({users: null, auth: true}, {token: 's3cret'});
    const store = storage();
    const {a, asked} = auth(b, store, [{token: 's3cret'}]);
    const r = await a.fetch('api/update', {method: 'POST'});
    assert.equal(r.status, 200);
    assert.deepEqual(asked, ['token']);
    assert.equal(store.map.get('eb.apiToken'), 's3cret');
    assert.equal(a.header(), 'Bearer s3cret');
});

test('lecturas (passiveFetch): un 401 abre el login una vez; si se cancela no insiste', async () => {
    const b = bench({users: {mode: 'required', version: 1}});
    const {a, asked} = auth(b, storage(), [null]);
    assert.equal((await a.passiveFetch('api/devices')).status, 401);
    await new Promise(r => setTimeout(r, 0));
    assert.equal((await a.passiveFetch('api/devices')).status, 401);
    await new Promise(r => setTimeout(r, 0));
    assert.deepEqual(asked, ['login']);
});

test('un Authorization explícito (el token de un bench en el master) no se pisa', async () => {
    const b = bench({users: null}, {token: 'del-bench'});
    const {a} = auth(b, storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'k3y'})}), []);
    await a.passiveFetch('bench/pi1/api/update', {headers: {Authorization: 'Bearer del-bench'}});
    assert.equal(b.calls[0].auth, 'Bearer del-bench');
});

test('wsUrl: con mode required pide un ticket y lo agrega; si no, la URL tal cual', async () => {
    const store = storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'k3y'})});
    const req = bench({users: {mode: 'required', version: 2}});
    assert.equal(await auth(req, store, []).a.wsUrl('ws://pi:8080/ws/device/ttyUSB0'),
                 'ws://pi:8080/ws/device/ttyUSB0?ticket=t%2F1');
    assert.equal(req.calls[0].method, 'POST');
    const opt = bench({users: {mode: 'optional', version: 2}});
    assert.equal(await auth(opt, store, []).a.wsUrl('ws://pi:8080/ws/device/ttyUSB0'), 'ws://pi:8080/ws/device/ttyUSB0');
    assert.deepEqual(opt.calls, []);
    const master = bench({app: 'bench-master', users: null, login: true});      // el master con un bench required
    assert.match(await auth(master, store, []).a.wsUrl('ws://m/bench/pi1/ws/device/x'), /\?ticket=/);
});

test('logout borra el login', async () => {
    const store = storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'k3y'})});
    const {a} = auth(bench({users: {mode: 'optional'}}), store, []);
    a.logout();
    assert.equal(a.user(), '');
    assert.equal(store.map.has('eb.auth'), false);
});

test('authHeader, authMode, parseStoredAuth', () => {
    assert.equal(EB.authHeader({user: 'alejo', key: 'k'}, 'tok'), 'Bearer alejo:k');
    assert.equal(EB.authHeader(null, 'tok'), 'Bearer tok');
    assert.equal(EB.authHeader(null, ''), null);
    assert.deepEqual(EB.authMode({users: null}), {users: false, required: false});
    assert.deepEqual(EB.authMode({users: {mode: 'optional'}}), {users: true, required: false});
    assert.deepEqual(EB.authMode({users: {mode: 'required'}}), {users: true, required: true});
    assert.deepEqual(EB.authMode({users: null, login: true}), {users: true, required: true});
    assert.equal(EB.parseStoredAuth('{roto'), null);
    assert.equal(EB.parseStoredAuth(JSON.stringify({user: 'a'})), null);
});

test('principalRelation y Renovar: el dueño sobre su agente, el agente sobre su usuario, no los hermanos', () => {
    assert.equal(EB.principalRelation('alejo', 'alejo'), 'self');
    assert.equal(EB.principalRelation('alejo', 'alejo/ota'), 'owner');
    assert.equal(EB.principalRelation('alejo/ota', 'alejo'), 'agent');
    assert.equal(EB.principalRelation('alejo/a', 'alejo/b'), 'sibling');
    assert.equal(EB.principalRelation('facu', 'alejo'), 'other');
    assert.equal(EB.principalRelation('', 'alejo'), 'other');
    const lock = u => ({user: u, reservation: true});
    assert.equal(EB.reserveAction(lock('alejo/ota'), 'alejo').label, 'Renovar');
    assert.equal(EB.reserveAction(lock('alejo'), 'alejo/ota').label, 'Renovar');
    assert.equal(EB.reserveAction(lock('alejo/b'), 'alejo/a'), null);
    assert.equal(EB.reserveAction(lock('facu'), 'alejo'), null);
    assert.equal(EB.reserveAction(null, 'alejo').label, 'Reservar');
});

test('badge del principal: el muñequito del dueño con robot; con usuarios conocidos, avatar fijo y el guión no es agente', () => {
    EB.setKnownUsers(null);
    assert.equal(EB.userAvatar('juan-pablo').agent, 'pablo');          // sin usuarios: la convención de antes
    const info = EB.lockInfo({lock_user: 'alejo/ota-pr123'});
    assert.equal(info.user, 'alejo/ota-pr123');
    assert.match(EB.avatarHtml(info.user), /ti-robot/);
    EB.setKnownUsers({'juan-pablo': {role: 'user'}, alejo: {role: 'admin', avatar: {icon: 'cat', color: 2}}});
    try {
        assert.equal(EB.userAvatar('juan-pablo').agent, '');
        const a = EB.userAvatar('alejo/ota');
        assert.deepEqual([a.owner, a.agent, a.icon, a.color], ['alejo', 'ota', 'cat', 2]);
        assert.match(EB.avatarHtml('alejo'), /uav-c2/);
    } finally {
        EB.setKnownUsers(null);
    }
});

test('D15: sin login, la persona que reconoce el master por Tailscale es el usuario', async () => {
    const b = bench({users: {mode: 'optional', version: 1}});
    const {a} = auth(b, storage(), []);
    assert.equal(a.user(), '');
    assert.equal(a.setIdentity({principal: 'alejo', via: 'tailscale', tailscale: {login: 'alejo@x.com'}}).principal, 'alejo');
    assert.equal(a.user(), 'alejo');
    assert.equal(a.header(), null);                  // sin Bearer: el master habla por mí (On-Behalf)
    a.setIdentity({principal: 'alejo', via: 'key'});  // whoami con clave no cuenta como Tailscale
    assert.equal(a.user(), '');
    a.setIdentity({principal: null, tailscale: {login: 'x@y'}});
    assert.equal(a.user(), '');
    // un login guardado gana
    const {a: b2} = auth(b, storage({'eb.auth': JSON.stringify({user: 'facu', key: 'k'})}), []);
    b2.setIdentity({principal: 'alejo', via: 'tailscale'});
    assert.equal(b2.user(), 'facu');
});

test('setLogin: la clave nueva del mismo usuario (el perfil) reemplaza la guardada; otro usuario o sin login, nada', async () => {
    const store = storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'vieja'})});
    const {a} = auth(bench({users: {mode: 'optional', version: 1}}), store, []);
    assert.equal(a.setLogin('facu', 'k'), false);
    assert.equal(a.setLogin('alejo', ''), false);
    assert.equal(a.setLogin('alejo', 'k3y'), true);
    assert.deepEqual(JSON.parse(store.getItem('eb.auth')), {user: 'alejo', key: 'k3y'});
    assert.equal(a.header(), 'Bearer alejo:k3y');
    const empty = storage();
    assert.equal(auth(bench({users: {mode: 'optional', version: 1}}), empty, []).a.setLogin('alejo', 'k'), false);   // por Tailscale
    assert.equal(empty.getItem('eb.auth'), null);
});
