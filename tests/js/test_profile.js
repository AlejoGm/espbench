// Perfil de usuario en bench-master (espbench.js + nav.js): avatar elegido (override y users.json), la grilla para
// elegirlo, preferencias (merge con defaults, localStorage) y qué avisos se mandan. node --test tests/js/test_profile.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');
const N = require('../../remote/dashboard/nav.js');

test('userAvatar: users.json fija el avatar; el override del editor gana; null vuelve al automático; el agente lleva el robot', () => {
    EB.setKnownUsers(null);
    const auto = EB.userAvatar('alejo');
    try {
        EB.setKnownUsers({alejo: {role: 'admin', avatar: {icon: 'ufo', color: 6}, name: 'Alejo G.'}, facu: {role: 'user'}});
        assert.deepEqual([EB.userAvatar('alejo').icon, EB.userAvatar('alejo').color], ['ufo', 6]);
        const ag = EB.userAvatar('alejo/ota-pr123');
        assert.deepEqual([ag.icon, ag.color, ag.agent, ag.owner], ['ufo', 6, 'ota-pr123', 'alejo']);
        assert.match(EB.avatarHtml('alejo/ota'), /uav uav-c6 agent.*ti-ufo.*ti-robot uav-bot/);
        // el editor: lo elegido sin guardar, y "volver al automático"
        assert.deepEqual([EB.userAvatar('alejo', {icon: 'paw', color: 1}).icon, EB.userAvatar('alejo', {icon: 'paw', color: 1}).color], ['paw', 1]);
        assert.deepEqual([EB.userAvatar('alejo', null).icon, EB.userAvatar('alejo', null).color], [auto.icon, auto.color]);
        assert.match(EB.avatarHtml('alejo/x', {icon: 'dice', color: 2}), /uav-c2 agent.*ti-dice.*ti-robot/);
        // sin avatar en users.json: el del hash, igual que antes
        assert.equal(EB.userAvatar('facu').icon, (EB.setKnownUsers(null), EB.userAvatar('facu')).icon);
        EB.setKnownUsers({alejo: {role: 'admin', name: 'Alejo G.'}, x: {name: ''}});
        assert.equal(EB.userDisplayName('alejo/ota'), 'Alejo G.');
        assert.equal(EB.userDisplayName('x'), null);
        assert.equal(EB.userDisplayName('nadie'), null);
    } finally {
        EB.setKnownUsers(null);
    }
});

test('AVATAR_CHOICES: los del automático primero (no cambian), más los nuevos, sin el robot ni repetidos', () => {
    assert.deepEqual(EB.AVATAR_CHOICES.slice(0, EB.AVATAR_ICONS.length), EB.AVATAR_ICONS);
    assert.equal(EB.AVATAR_ICONS.length, 22);
    assert.ok(EB.AVATAR_CHOICES.length >= 40);
    assert.ok(!EB.AVATAR_CHOICES.includes('robot'));
    assert.equal(new Set(EB.AVATAR_CHOICES).size, EB.AVATAR_CHOICES.length);
});

test('avatarPickerHtml: un botón por ícono en el color elegido y los 8 colores con el ícono elegido', () => {
    const html = EB.avatarPickerHtml({icon: 'ufo', color: 5});
    assert.equal((html.match(/data-icon="/g) || []).length, EB.AVATAR_CHOICES.length);
    assert.equal((html.match(/data-color="/g) || []).length, 8);
    assert.match(html, /class="av-pick uav uav-c5 on" data-icon="ufo" role="option" aria-selected="true"/);
    assert.match(html, /class="av-pick uav uav-c5 on" data-color="5"[^>]*><i class="ti ti-ufo"/);
    assert.match(html, /class="av-pick uav uav-c5" data-icon="cat" role="option" aria-selected="false"/);
    assert.match(html, /data-color="0"[^>]*><i class="ti ti-ufo"/);
});

test('prefsMerge: sobre los defaults; lo que no vale se ignora; notify se mezcla de a una clave', () => {
    assert.deepEqual(EB.prefsMerge(null, {}), EB.PREF_DEFAULTS);
    const p = EB.prefsMerge(null, {theme: 'dark', view: 'heat', range: 168, group: 'chip', notify: {on: true, mine: true}});
    assert.deepEqual([p.theme, p.view, p.range, p.group], ['dark', 'heat', 168, 'chip']);
    assert.deepEqual(p.notify, Object.assign({}, EB.PREF_DEFAULTS.notify, {on: true, mine: true}));
    const q = EB.prefsMerge(p, {view: 'lista', range: '168', theme: 'violeta', notify: {panic: 'no', silent: false, flash: true}, x: 1});
    assert.deepEqual([q.view, q.range, q.theme, q.notify.panic, q.notify.silent, q.notify.on], ['heat', 168, 'dark', true, false, true]);
    assert.ok(!('flash' in q.notify) && !('x' in q));
    assert.equal(EB.PREF_DEFAULTS.view, 'cards');                 // no se tocó
});

test('prefsFromLocal / prefsLocalPairs: las claves de siempre de localStorage, ida y vuelta', () => {
    const store = {'eb.theme': 'light', 'eb.view': 'table', 'eb.range': '168', 'eb.group.master': 'bench', 'eb.notify': '1',
                   'eb.notifyTypes': JSON.stringify({boot_loop: false, mine: true})};
    const get = (k) => store[k] || '';
    const p = EB.prefsMerge(null, EB.prefsFromLocal(get));
    assert.deepEqual([p.theme, p.view, p.range, p.group, p.notify.on, p.notify.boot_loop, p.notify.mine, p.notify.panic],
                     ['light', 'table', 168, 'bench', true, false, true, true]);
    const pairs = Object.fromEntries(EB.prefsLocalPairs(p));
    assert.deepEqual(pairs, {'eb.theme': 'light', 'eb.view': 'table', 'eb.range': '168', 'eb.group.master': 'bench', 'eb.notify': '1',
                             'eb.notifyTypes': JSON.stringify({panic: true, boot_loop: false, tests: true, silent: true, down: true, mine: true})});
    // localStorage vacío: los defaults (cards no se escribe: es lo que se usa sin nada)
    const empty = EB.prefsMerge(null, EB.prefsFromLocal(() => ''));
    assert.deepEqual(empty, EB.PREF_DEFAULTS);
    assert.equal(Object.fromEntries(EB.prefsLocalPairs(empty))['eb.view'], '');
    assert.equal(EB.prefsFromLocal((k) => (k === 'eb.notifyTypes' ? '{roto' : '')).notify.on, false);
});

test('alertWanted: por tipo, nunca un flash, "solo mis placas" (yo y mis agentes), los benches caídos aparte', () => {
    const devices = [{bench: 'pi1', tty_name: 'a', lock_user: 'alejo'}, {bench: 'pi1', tty_name: 'b', lock_user: 'alejo/ota'},
                     {bench: 'pi1', tty_name: 'c', lock_user: 'facu'}, {bench: 'pi1', tty_name: 'd'}];
    const al = (type, tty) => ({type: type, bench: 'pi1', tty: tty});
    const all = EB.PREF_DEFAULTS.notify;
    assert.equal(EB.alertWanted(al('panic', 'd'), all, 'alejo', devices), true);
    assert.equal(EB.alertWanted(al('flash', 'a'), all, 'alejo', devices), false);
    assert.equal(EB.alertWanted(al('panic', 'd'), Object.assign({}, all, {panic: false}), 'alejo', devices), false);
    assert.equal(EB.alertWanted(al('boot_loop', 'd'), null, null, devices), true);          // sin prefs: los defaults
    const mine = Object.assign({}, all, {mine: true});
    assert.deepEqual(['a', 'b', 'c', 'd'].map(t => EB.alertWanted(al('tests', t), mine, 'alejo', devices)), [true, true, false, false]);
    assert.equal(EB.alertWanted(al('silent', 'a'), mine, '', devices), false);                // sin usuario no hay "mías"
    assert.equal(EB.alertWanted({type: 'down', bench: 'pi2', tty: null}, mine, 'alejo', devices), true);
    assert.equal(EB.alertWanted({type: 'down', bench: 'pi2'}, Object.assign({}, mine, {down: false}), 'alejo', devices), false);
});

test('nav: /perfil es una página de la app, con su miga', () => {
    assert.deepEqual(N.route('/perfil'), {page: 'perfil', item: 'perfil', bench: null, tty: null});
    assert.deepEqual(N.crumbs(N.route('/perfil/')), [{label: 'Perfil', href: null}]);
    assert.ok(!N.ITEMS.some(i => i.id === 'perfil'));          // se llega por el chip de usuario, no por el menú
});
