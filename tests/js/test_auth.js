// Usuarios en el dashboard (F1 y D15, spec bench-v3 §4.9 y §10): la persona por Tailscale (sin clave), el token de un
// bench sin usuarios, ticket del WebSocket, muñequito y reglas de dueño del lado de la UI.
// node --test tests/js/test_auth.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');
const {makeAuth} = require('../../remote/dashboard/auth.js');

function storage(init) {
    const m = new Map(Object.entries(init || {}));
    return {getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)),
            removeItem: k => m.delete(k), map: m};
}

// Un bench falso: contesta 401 en lo que pide usuario salvo que me reconozca por Tailscale (opts.tailscale) o venga el
// token. Un Bearer usuario:clave no vale nunca.
function bench(version, opts) {
    opts = opts || {};
    const calls = [];
    const fetch = (url, o) => {
        const auth = ((o && o.headers) || {}).Authorization || null;
        calls.push({url, auth, method: (o && o.method) || 'GET'});
        const ok = (opts.tailscale && !auth) || (opts.token && auth === 'Bearer ' + opts.token);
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

test('una clave guardada de antes (eb.auth) se borra al cargar, con un aviso, y no se manda', async () => {
    const b = bench({users: {mode: 'optional', version: 1}}, {tailscale: true});
    const store = storage({'eb.auth': JSON.stringify({user: 'alejo', key: 'k3y'})});
    const notices = [];
    const a = makeAuth({EB, base: '/', fetch: b.fetch, storage: store, version: b.version, ask: () => Promise.resolve(null),
                        notice: (t) => notices.push(t)});
    assert.equal(store.map.has('eb.auth'), false);
    assert.match(notices[0], /clave guardada de alejo.*Tailscale/);
    const r = await a.fetch('api/device/ttyUSB0/send', {method: 'POST'});
    assert.equal(r.status, 200);
    assert.equal(b.calls[0].auth, null);
    assert.equal(a.user(), '');                     // quién soy lo dice whoami (Tailscale), no la clave
});

test('401 con usuarios en el bench: la barra explica que es por Tailscale, no pide clave ni reintenta', async () => {
    const b = bench({users: {mode: 'optional', version: 1}});
    const store = storage();
    const {a, asked} = auth(b, store, [{user: 'alejo', key: 'k3y'}]);
    const r = await a.fetch('api/device/ttyUSB0/reserve', {method: 'POST'});
    assert.equal(r.status, 401);
    assert.deepEqual(asked, ['tailscale']);
    assert.equal(store.map.has('eb.auth'), false);
    assert.deepEqual(b.calls.map(c => c.auth), [null]);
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

test('lecturas (passiveFetch): un 401 abre la barra una vez; si se cierra no insiste', async () => {
    const b = bench({users: {mode: 'required', version: 1}});
    const {a, asked} = auth(b, storage(), [null]);
    assert.equal((await a.passiveFetch('api/devices')).status, 401);
    await new Promise(r => setTimeout(r, 0));
    assert.equal((await a.passiveFetch('api/devices')).status, 401);
    await new Promise(r => setTimeout(r, 0));
    assert.deepEqual(asked, ['tailscale']);
});

test('un Authorization explícito (el token de un bench en el master) no se pisa', async () => {
    const b = bench({users: null}, {token: 'del-bench'});
    const {a} = auth(b, storage(), []);
    await a.passiveFetch('bench/pi1/api/update', {headers: {Authorization: 'Bearer del-bench'}});
    assert.equal(b.calls[0].auth, 'Bearer del-bench');
});

test('wsUrl: con mode required pide un ticket y lo agrega; si no, la URL tal cual', async () => {
    const store = storage();
    const req = bench({users: {mode: 'required', version: 2}}, {tailscale: true});
    assert.equal(await auth(req, store, []).a.wsUrl('ws://pi:8080/ws/device/ttyUSB0'),
                 'ws://pi:8080/ws/device/ttyUSB0?ticket=t%2F1');
    assert.equal(req.calls[0].method, 'POST');
    const opt = bench({users: {mode: 'optional', version: 2}}, {tailscale: true});
    assert.equal(await auth(opt, store, []).a.wsUrl('ws://pi:8080/ws/device/ttyUSB0'), 'ws://pi:8080/ws/device/ttyUSB0');
    assert.deepEqual(opt.calls, []);
    const master = bench({app: 'bench-master', users: null, login: true}, {tailscale: true});   // con un bench required
    assert.match(await auth(master, store, []).a.wsUrl('ws://m/bench/pi1/ws/device/x'), /\?ticket=/);
});

test('authHeader, authMode, parseStoredAuth', () => {
    assert.equal(EB.authHeader('tok'), 'Bearer tok');           // solo el token: las personas, por Tailscale
    assert.equal(EB.authHeader(''), null);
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
});

test('whoami va sin Authorization (con usuarios): el que contesta es el de Tailscale', async () => {
    const calls = [];
    const a = makeAuth({EB, base: '/', storage: storage(), version: () => Promise.resolve({}), ask: () => Promise.resolve(null),
                        fetch: (u, o) => { calls.push(o.headers.Authorization || null); return Promise.resolve(resp(200, {ok: true, user: 'alejo', role: 'admin', via: 'tailscale'})); }});
    assert.equal((await a.whoami()).role, 'admin');
    assert.deepEqual(calls, [null]);
    const bad = makeAuth({EB, base: '/', storage: storage(), version: () => Promise.resolve({}), ask: () => Promise.resolve(null),
                          fetch: () => Promise.resolve({status: 401, ok: false, json: () => Promise.resolve({detail: {error: 'auth'}})})});
    assert.deepEqual(await bad.whoami(), {error: 401, detail: {error: 'auth'}});
});

test('lecturas de fondo: con identidad por Tailscale, o de un bench por el proxy, un 401 no abre la barra', async () => {
    // Europa (users.json viejo, no conoce al master) le contesta 401 a api/sessions y api/users cada 30 s: la barra
    // aparecía todo el tiempo aunque el master ya sabía quién era.
    const b = bench({users: {mode: 'optional', version: 1}});
    const asked = [];
    const a = makeAuth({EB, base: '/', fetch: b.fetch, storage: storage(), version: b.version,
                        ask: (k) => { asked.push(k); return Promise.resolve(null); },
                        isBenchUrl: (u) => String(u).startsWith('/bench/')});
    a.setIdentity({principal: 'alejo', user: 'alejo', via: 'tailscale'});
    await a.passiveFetch('api/sessions');
    a.setIdentity(null);
    await a.passiveFetch('/bench/Europa/api/users');
    await new Promise(r => setTimeout(r, 0));
    assert.deepEqual(asked, []);
    await a.passiveFetch('api/devices');                  // nadie me reconoce y es de la página: ahí sí
    await new Promise(r => setTimeout(r, 0));
    assert.deepEqual(asked, ['tailscale']);
});
