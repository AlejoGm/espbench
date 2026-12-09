// D15 en espbench.js: el panel de "pedir acceso" (de /api/whoami del master), las instrucciones para guardar una
// clave y las filas de Ajustes → Usuarios. node --test tests/js/test_people.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');

const TS = {login: 'alejo.gm@sensify.com', name: 'Alejo', via: 'serve'};

test('accessView: con usuario entra solo; sin Tailscale, login con clave; si no, pedir / pendiente / rechazado', () => {
    assert.deepEqual(EB.accessView({user: 'alejo', role: 'admin', via: 'tailscale', tailscale: TS}).state, 'user');
    assert.equal(EB.accessView({}).state, 'anon');
    const v = EB.accessView({tailscale: TS});
    assert.equal(v.state, 'request');
    assert.equal(v.suggested, 'alejo-gm');            // la parte local del login, como el master
    assert.equal(v.name, 'Alejo');
    assert.equal(EB.accessView({tailscale: TS, request: {state: 'pending', user: 'alejogm'}}).suggested, 'alejogm');
    assert.equal(EB.accessView({tailscale: TS, request: {state: 'pending', user: 'x'}}).state, 'pending');
    assert.equal(EB.accessView({tailscale: TS, request: {state: 'rejected', user: 'x'}}).state, 'rejected');
});

test('accessPanelHtml: el saludo, el formulario y el pendiente; nada con usuario o sin Tailscale', () => {
    const form = EB.accessPanelHtml(EB.accessView({tailscale: TS}));
    assert.match(form, /Hola, Alejo/);
    assert.match(form, /alejo\.gm@sensify\.com/);
    assert.match(form, /value="alejo-gm"/);
    assert.match(form, /Pedir acceso/);
    const pend = EB.accessPanelHtml(EB.accessView({tailscale: TS, request: {state: 'pending', user: 'alejo-gm'}}));
    assert.match(pend, /pendiente de aprobación/);
    assert.doesNotMatch(pend, /<form/);
    assert.match(EB.accessPanelHtml(EB.accessView({tailscale: TS, request: {state: 'rejected', user: 'a'}})), /rechazó/);
    assert.equal(EB.accessPanelHtml(EB.accessView({user: 'a'})), '');
    assert.equal(EB.accessPanelHtml(EB.accessView({})), '');
    assert.doesNotMatch(EB.accessPanelHtml(EB.accessView({tailscale: {login: '<x>@y', name: '<b>'}})), /<b>&/);
});

test('keySaveInstructions: espbench login y a mano en Mac, Windows y Linux', () => {
    const i = EB.keySaveInstructions('alejo', 'K3y_-x');
    assert.equal(i.cli, 'espbench login alejo');
    assert.equal(i.mac, 'security add-generic-password -U -s espbench -a alejo -w');      // la pide: no queda en el historial
    assert.equal(i.windows, 'cmdkey /generic:espbench /user:alejo /pass');
    assert.match(i.linux, /secret-tool store .* service espbench username alejo$/);
    assert.doesNotMatch(i.mac + i.windows + i.linux, /K3y/);
    assert.match(i.env, /ESPBENCH_KEY=K3y_-x/);
});

test('usersAdminRows: usuarios ordenados con sus logins; pendientes por antigüedad; el master marcado', () => {
    const doc = {users: {facu: {role: 'user', tailscale: ['facu@x.com']}, alejo: {role: 'admin', name: 'Alejo'},
                         benchmaster: {role: 'master'}}};
    const reqs = [{id: 'b', state: 'pending', created: 2}, {id: 'a', state: 'pending', created: 1}, {id: 'c', state: 'rejected'}];
    const r = EB.usersAdminRows(doc, reqs, 'alejo');
    assert.deepEqual(r.users.map(u => [u.name, u.me, u.system, u.logins.length]),
                     [['alejo', true, false, 0], ['benchmaster', false, true, 0], ['facu', false, false, 1]]);
    assert.deepEqual(r.pending.map(x => x.id), ['a', 'b']);
});
