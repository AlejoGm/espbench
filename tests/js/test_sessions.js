// F2 del lado de la UI (espbench.js): tipos de lock (flash que vence, hold), sesiones de agente en Reservas, el
// traspaso de la nota al liberar y el aviso de 5 min de "Mis placas". node --test tests/js/test_sessions.js
const test = require('node:test');
const assert = require('node:assert/strict');
const EB = require('../../remote/dashboard/espbench.js');

const NOW = new Date(2026, 11, 2, 15, 0, 0).getTime();
const sec = NOW / 1000;

test('lockInfo: el lock del flash de D7 vence pero no es una reserva; el hold sí bloquea (en espera)', () => {
    const flash = EB.lockInfo({lock_user: 'alejo', lock_kind: 'flash', lock_expires_epoch: sec + 3600}, NOW);
    assert.equal(flash.reservation, false);
    assert.equal(flash.kind, 'flash');
    assert.match(flash.title, /no bloquea la consola/);
    const hold = EB.lockInfo({lock_user: 'alejo/ci', lock_kind: 'hold', lock_expires_epoch: sec + 300}, NOW);
    assert.equal(hold.reservation, true);
    assert.equal(hold.hold, true);
    assert.match(hold.title, /En espera para alejo\/ci/);
    const resv = EB.lockInfo({lock_user: 'alejo/ota', lock_kind: 'reservation', lock_expires_epoch: sec + 600,
                              lock_session: 'sess-1'}, NOW);
    assert.equal(resv.session, 'sess-1');
    assert.match(resv.title, /sesión de agente/);
    // bench anterior (sin lock_kind): como antes
    assert.equal(EB.lockInfo({lock_user: 'a', lock_expires_epoch: sec + 60}, NOW).reservation, true);
    assert.equal(EB.lockInfo({lock_user: 'a'}, NOW).reservation, false);
    assert.equal(EB.lockInfo({lock_user: 'a', lock_kind: 'flash', lock_expires_epoch: sec - 1}, NOW), null);
});

test('sessionView: vivo, o sin señal hace N y se suelta en M (D6)', () => {
    assert.deepEqual([EB.sessionView({status: 'alive', silent_s: 30}).text, EB.sessionView({status: 'alive'}).stale],
                     ['vivo', false]);
    const v = EB.sessionView({status: 'stale', silent_s: 960, expires_in: 240});
    assert.equal(v.text, 'sin señal hace 16 min · se suelta en 4 min');
    assert.equal(v.stale, true);
    assert.equal(EB.sessionView(null), null);
});

test('reservationsByUser con sesiones: cada agente lleva las suyas; uno con sesión y sin placas también aparece', () => {
    const devices = [{bench: 'pi1', tty_name: 'a', device_key: 'alfa', lock_user: 'alejo/ota', lock_expires_epoch: sec + 600}];
    const sessions = [{id: 's1', principal: 'alejo/ota', status: 'alive', bench: 'pi1'},
                      {id: 's2', principal: 'alejo/ci', status: 'stale', bench: 'pi2'},
                      {id: 's3', principal: 'facu/x', status: 'alive', bench: 'pi1'},
                      {id: 's4', principal: 'sinagente', status: 'alive'}];
    const r = EB.reservationsByUser(devices, NOW, sessions);
    assert.deepEqual(r.map(u => u.owner), ['alejo', 'facu']);
    assert.deepEqual(r[0].agents.map(a => [a.agent, a.boards.length, a.sessions.map(s => s.id)]),
                     [['ci', 0, ['s2']], ['ota', 1, ['s1']]]);
    assert.equal(r[0].total, 1);
});

test('handoffDefault: la nota del que libera (o de su usuario) se borra por defecto; la de otro se deja', () => {
    assert.equal(EB.handoffDefault('alejo', 'alejo'), 'clear');
    assert.equal(EB.handoffDefault('alejo/ota', 'alejo'), 'clear');
    assert.equal(EB.handoffDefault('facu', 'alejo'), 'keep');
    assert.equal(EB.handoffDefault(null, 'alejo'), 'keep');
});

test('expiringMine: lo mío y de mis agentes que vence en menos de 5 min; no lo de otros, ni el flash, ni un hold', () => {
    const d = (u, s, kind) => ({bench: 'pi1', tty_name: u + s, lock_user: u, lock_kind: kind || 'reservation',
                                lock_expires_epoch: sec + s});
    const devices = [d('alejo', 200), d('alejo/ota', 100), d('alejo', 900), d('facu', 100), d('alejo', 100, 'flash'),
                     d('alejo', 100, 'hold')];
    assert.deepEqual(EB.expiringMine(devices, 'alejo', sec).map(x => x.tty_name), ['alejo200', 'alejo/ota100']);
    assert.deepEqual(EB.expiringMine(devices, '', sec), []);
});

test('nota: cuánto dura (hasta liberar, vence, siempre), opciones del editor y "Dejar la nota" al liberar', () => {
    const now = Date.parse('2026-12-09T10:00:00-03:00');
    const base = {note: 'probando', note_by: 'alejo', note_at: '2026-12-09T09:55:00-03:00'};
    assert.equal(EB.noteLifeText({...base, note_on_release: true}, now), 'hasta liberar');
    assert.match(EB.noteLifeText({...base, note_expires: '2026-12-09T12:00:00-03:00'}, now), /^vence en 2 h/);
    assert.equal(EB.noteLifeText(base, now), '');
    assert.match(EB.noteHtml({...base, note_on_release: true}, now), /— alejo · hace 5 min · hasta liberar/);
    // editor: con reserva, "hasta liberar" por defecto; libre, siempre; un hold no ata
    let o = EB.noteLifeOptions({lock_user: 'alejo', lock_kind: 'reservation'}, now);
    assert.equal(o.def, 'release');
    assert.deepEqual(o.options.map(x => x.id), ['release', 'ttl:3600', 'ttl:28800', 'ttl:86400', 'ttl:604800', 'keep']);
    assert.equal(EB.noteLifeOptions({}, now).def, 'keep');
    assert.equal(EB.noteLifeOptions({lock_user: 'master', lock_kind: 'hold'}, now).def, 'keep');
    o = EB.noteLifeOptions({...base, note_expires: '2026-12-09T12:00:00-03:00'}, now);
    assert.equal(o.def, 'cur');
    assert.deepEqual(EB.noteLifeBody('keep'), {note_keep: true});
    assert.deepEqual(EB.noteLifeBody('ttl:3600'), {note_ttl_s: 3600});
    assert.deepEqual(EB.noteLifeBody('release'), {});
    // traspaso: la atada a la reserva se manda para que quede; la otra sin cambios no se toca
    assert.equal(EB.handoffKeep({...base, note_on_release: true}, 'probando'), 'probando');
    assert.equal(EB.handoffKeep(base, 'probando'), undefined);
    assert.equal(EB.handoffKeep(base, 'otra'), 'otra');
    // eventos
    const ev = (detail) => EB.eventView({type: 'note', ts: '2026-12-09T10:00:00-03:00', detail}).detail;
    assert.equal(ev({text: null, reason: 'released', was: 'x'}), 'borrada (se liberó la placa)');
    assert.equal(ev({text: null, reason: 'expired'}), 'borrada (venció)');
    assert.equal(ev({text: 'hola', until: 'release'}), '"hola" · hasta liberar');
});
