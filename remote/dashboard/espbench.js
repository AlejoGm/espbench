/*
 * espbench.js — lógica del dashboard sin DOM: formato, salud del device,
 * clasificación de líneas del log, el buffer incremental de la terminal,
 * reservas ("vence en") y eventos (filas, contexto, marcas en el vivo).
 *
 * Se carga en el navegador como window.EB y en node con require() para los
 * tests (tests/js/test_espbench.js). Nada de acá toca el DOM.
 */
(function (root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.EB = factory();
})(this, function () {
    'use strict';

    function escapeHtml(s) {
        return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
                        .replace(/"/g, '&quot;');
    }

    // ── Tiempo y tamaños ──────────────────────────────────────────────────

    // Los timestamps del server son hora local sin zona ("2026-10-05T16:00:00"),
    // salvo los que traen offset (lock_expires: "...-03:00" o "Z"), que se
    // respetan aunque el navegador esté en otra zona que la Pi.
    function parseLocal(iso) {
        if (!iso) return null;
        var m = /^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?$/.exec(iso) ||
                /^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)/.exec(iso);
        if (!m) return null;
        if (!m[7]) return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]);
        var off = 0;
        if (m[7] !== 'Z') {
            var z = m[7].replace(':', '');
            off = (z.charAt(0) === '-' ? -1 : 1) * (+z.slice(1, 3) * 60 + +z.slice(3, 5));
        }
        return new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) - off * 60000);
    }

    function relTime(iso, now) {
        var d = parseLocal(iso);
        if (!d) return null;
        var s = Math.round(((now === undefined ? Date.now() : now) - d.getTime()) / 1000);
        if (s < 45) return 'recién';
        var m = Math.round(s / 60);
        if (m < 60) return 'hace ' + m + ' min';
        var h = Math.round(m / 60);
        if (h < 24) return 'hace ' + h + ' h';
        var days = Math.round(h / 24);
        if (days < 30) return 'hace ' + days + ' d';
        return iso.slice(0, 10);
    }

    function pad2(n) { return n < 10 ? '0' + n : '' + n; }

    // Epoch en segundos → "YYYY-MM-DDTHH:MM:SS" en hora local (como los del server).
    function isoLocal(epochSec) {
        var d = new Date(epochSec * 1000);
        return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + 'T' +
               pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
    }

    // output_<YYYYMMDD_HHMMSS_pid>.log (u output_<id>_<n>.log, un segmento cerrado) → inicio de esa sesión
    // (ISO local), o null. El id lo arma device_log.make_session_id y el nombre lo valida history.SESSION_RE:
    // tests/test_contract_parity.py. Los logs viejos (output_<ts>.log, sin pid) llevaban la hora de rotación: null.
    function sessionStart(name) {
        var m = /^output_(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)_\d+(?:_\d+)?\.log$/.exec(name);
        return m ? m[1] + '-' + m[2] + '-' + m[3] + 'T' + m[4] + ':' + m[5] + ':' + m[6] : null;
    }

    function fmtBytes(n) {
        if (n < 1024) return n + ' B';
        if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
        if (n < 1024 * 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + ' MB';
        return (n / 1024 / 1024 / 1024).toFixed(1) + ' GB';
    }

    // ── Salud del device (SerialWatch → run/<tty>.json → /api/devices) ────

    var PANIC_KINDS = {
        guru: 'Guru Meditation', abort: 'abort()', brownout: 'brownout',
        task_wdt: 'task watchdog', stack_overflow: 'stack overflow', assert: 'assert'
    };

    // acked (/api/devices `acked`): {panic, reset} = el último panic / reset anormal es de antes del ACK.
    function panicActive(h, acked) { return h.panics > 0 && !(acked && acked.panic); }
    function resetActive(h, acked) { return !!(h.last_reset && h.last_reset.abnormal) && !(acked && acked.reset); }

    // Lista de badges {cls, text, title}, de más grave a menos. Vacía = todo bien. Lo cubierto por el ACK no va.
    function healthBadges(h, acked) {
        var out = [];
        if (!h) return out;
        if (h.boot_loop) {
            out.push({cls: 'hb-loop', text: 'BOOT LOOP',
                      title: 'Reinicia en loop: ' + h.boots + ' arranques en poco tiempo'});
        }
        if (panicActive(h, acked)) {
            var p = h.last_panic || {};
            var what = (PANIC_KINDS[p.kind] || p.kind || 'panic') + (p.detail ? ' (' + p.detail + ')' : '');
            out.push({cls: 'hb-panic', text: '⚠ ' + h.panics + (h.panics === 1 ? ' panic' : ' panics'),
                      title: 'Último: ' + what + (p.ts ? ' — ' + p.ts.replace('T', ' ') : '')});
        }
        var r = h.last_reset;
        if (resetActive(h, acked) && !h.boot_loop) {
            out.push({cls: 'hb-warn', text: '↯ ' + r.reason,
                      title: 'Último reset anormal' + (r.ts ? ' — ' + r.ts.replace('T', ' ') : '')});
        }
        if (h.boots > 1 && !h.boot_loop) {
            out.push({cls: 'hb-info', text: '↻ ' + (h.boots - 1),
                      title: (h.boots - 1) + ' reinicios desde ' + (h.since || '').replace('T', ' ')});
        }
        return out;
    }

    // Peor nivel de salud: 'bad' | 'warn' | 'ok'. Para el color de la card.
    function healthLevel(h, acked) {
        if (!h) return 'ok';
        if (h.boot_loop || panicActive(h, acked)) return 'bad';
        if (resetActive(h, acked)) return 'warn';
        return 'ok';
    }

    // ── Líneas del log ────────────────────────────────────────────────────

    var ANSI_RE = /\x1b\[[0-9;]*[A-Za-z]/g;

    function stripAnsi(s) { return s.replace(ANSI_RE, ''); }

    // Prefijo que pone DeviceLog a cada línea del archivo:
    // "2026-10-05 16:02:03.123 > " — origen: > serial, | taglog, ↪ continuación
    // de una línea serial que salió partida. Los logs viejos no lo tienen. Copia de
    // logrange._PREFIX_RE: tests/test_contract_parity.py.
    var PREFIX_RE = /^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d\.\d{3}) ([>|\u21aa]) /;

    // {date, time, origin, prefix, body}. Sin prefijo: date/time/origin null, body = línea.
    function splitPrefix(line) {
        var m = PREFIX_RE.exec(line);
        if (!m) return {date: null, time: null, origin: null, prefix: '', body: line};
        return {date: m[1], time: m[2], origin: m[3], prefix: m[0], body: line.slice(m[0].length)};
    }

    // Taglog con prefijo: el cuerpo es "WARN  | protocol       | msg".
    var TAGLOG_BODY_RE = /^(INFO|WARN|ERROR|DEBUG)\s*\| /;
    // Taglog de un log viejo (taglog.format_line): "2026-10-05 16:00:00 | WARN  | protocol       | msg"
    var TAGLOG_RE = /^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| (INFO|WARN|ERROR|DEBUG)\s*\| /;
    var PANIC_RE = new RegExp([
        'Guru Meditation Error', 'abort\\(\\) was called', 'Brownout detector was triggered',
        'Task watchdog got triggered', 'stack overflow in task', 'assert failed:',
        '^Backtrace:', 'Rebooting\\.\\.\\.$', '^rst:0x[0-9a-f]+ \\((?:[A-Z0-9_]*(?:WDT|BROWN|PANIC)[A-Z0-9_]*)\\)'
    ].join('|'));
    var RESET_RE = /^rst:0x[0-9a-f]+ \(/;
    var ESP_LEVEL_RE = /^([EW]) \(\d+\) /;   // ESP_LOGE / ESP_LOGW

    // Clase CSS de una línea (ya sin ANSI, con o sin prefijo), o '' si no lleva.
    // Las regex de abajo están ancladas con ^: se aplican al cuerpo.
    function lineClass(plain) {
        var p = splitPrefix(plain);
        var body = p.body;
        var m = p.origin === '|' ? TAGLOG_BODY_RE.exec(body) : p.origin === null ? TAGLOG_RE.exec(body) : null;
        if (m) return 'ln-tl ln-tl-' + m[1].toLowerCase();
        if (PANIC_RE.test(body)) return 'ln-panic';
        if (RESET_RE.test(body)) return 'ln-reset';
        var e = ESP_LEVEL_RE.exec(body);
        if (e) return e[1] === 'E' ? 'ln-esp-e' : 'ln-esp-w';
        return '';
    }

    // Líneas que muestra el filtro "solo problemas".
    var PROBLEM_RE = /\b(ln-panic|ln-reset|ln-tl-warn|ln-tl-error|ln-esp-e|ln-esp-w)\b/;
    function isProblem(cls) { return PROBLEM_RE.test(cls); }

    var ANSI_COLORS = {
        30: '#555555', 31: '#f85149', 32: '#3fb950', 33: '#d29922',
        34: '#388bfd', 35: '#bc8cff', 36: '#39c5cf', 37: '#b1bac4',
        90: '#6e7681', 91: '#ff7b72', 92: '#56d364', 93: '#e3b341',
        94: '#79c0ff', 95: '#d2a8ff', 96: '#56d4dd', 97: '#f0f6fc'
    };

    // Una línea con colores SGR → HTML. ESP-IDF resetea el color al final de
    // cada línea, así que se convierte línea por línea sin arrastrar estado.
    function ansiLineToHtml(line) {
        var out = '', open = false;
        var parts = line.split(/\x1b\[([0-9;]*)m/);
        for (var i = 0; i < parts.length; i++) {
            if (i % 2 === 0) {
                out += escapeHtml(stripAnsi(parts[i]));
                continue;
            }
            if (open) { out += '</span>'; open = false; }
            var codes = parts[i] === '' ? [0] : parts[i].split(';').map(Number);
            var style = '';
            for (var j = 0; j < codes.length; j++) {
                var c = codes[j];
                if (c === 0) style = '';
                else if (c === 1) style += 'font-weight:600;';
                else if (ANSI_COLORS[c]) style += 'color:' + ANSI_COLORS[c] + ';';
            }
            if (style) { out += '<span style="' + style + '">'; open = true; }
        }
        if (open) out += '</span>';
        return out;
    }

    // \r suelto = sobrescribir la línea (barras de progreso): queda lo último.
    // Se aplica al cuerpo: el prefijo de la línea se conserva.
    function overwrite(line) {
        var p = splitPrefix(line);
        var i = p.body.lastIndexOf('\r');
        return i >= 0 ? p.prefix + p.body.slice(i + 1) : line;
    }

    /*
     * Buffer incremental de la terminal. push(texto) devuelve las líneas que se
     * completaron con ese chunk; `partial` es la línea en curso (sin \n todavía).
     * Antes se re-renderizaba el log entero en cada mensaje del WebSocket: O(n²)
     * y la página se colgaba con sesiones largas.
     */
    function LineBuffer() {
        this.partial = '';
        this._held = '';      // \r al final de un chunk: puede ser la mitad de un \r\n
    }

    LineBuffer.prototype.push = function (text) {
        var buf = this.partial + this._held + text;
        this._held = '';
        if (buf.charAt(buf.length - 1) === '\r') {
            var k = buf.length;
            while (k > 0 && buf.charAt(k - 1) === '\r') k--;
            this._held = buf.slice(k);
            buf = buf.slice(0, k);
        }
        buf = buf.replace(/\r+\n/g, '\n');
        var parts = buf.split('\n');
        this.partial = parts.pop();
        return parts.map(overwrite);
    };

    // Lo que se muestra de la línea en curso.
    LineBuffer.prototype.partialView = function () { return overwrite(this.partial); };

    // ── Errores del API ───────────────────────────────────────────────────

    // Texto de un error de FastAPI: {detail: "texto"} o {detail: {error, message}}.
    function errorText(body, status) {
        var d = body && body.detail;
        if (typeof d === 'string') return d;
        if (d && (d.message || d.error)) return d.message || d.error;
        if (body && body.error) return body.message || body.error;
        return 'HTTP ' + status;
    }

    // Código estable del error ({detail: {error}}), o null.
    function errorCode(body) {
        var d = body && body.detail;
        return d && typeof d === 'object' && d.error ? d.error : null;
    }

    // Opciones de fetch con `Authorization: Bearer <token>` (sin token, igual).
    function withToken(opts, token) {
        var out = Object.assign({}, opts || {});
        if (!token) return out;
        out.headers = Object.assign({}, out.headers || {}, {'Authorization': 'Bearer ' + token});
        return out;
    }

    // ── Reservas y locks (/api/devices: lock_user, lock_expires) ──────────

    // Duración corta: "45 s", "20 min", "2 h 5 min", "3 d 4 h".
    function fmtDur(sec) {
        sec = Math.max(0, Math.round(sec));
        if (sec < 60) return sec + ' s';
        var m = Math.floor(sec / 60);
        if (m < 60) return m + ' min';
        var h = Math.floor(m / 60);
        if (h < 24) return h + ' h' + (m % 60 ? ' ' + (m % 60) + ' min' : '');
        var d = Math.floor(h / 24);
        return d + ' d' + (h % 24 ? ' ' + (h % 24) + ' h' : '');
    }

    // Segundos hasta un ISO local del server (negativo si ya pasó), o null.
    function secondsUntil(iso, now) {
        var d = parseLocal(iso);
        if (!d) return null;
        return (d.getTime() - (now === undefined ? Date.now() : now)) / 1000;
    }

    // "vence en 20 min", o null si ya venció (vencida = inexistente, como en el server).
    function expiresText(iso, now) {
        var s = secondsUntil(iso, now);
        return s === null || s <= 0 ? null : 'vence en ' + fmtDur(s);
    }

    /*
     * Lock de un device para mostrar, o null si no hay (o la reserva ya venció:
     * el server la ignora, el dashboard también aunque todavía no haya repolleado).
     * reservation: tiene vencimiento (reserve); si no, es el lock del flash.
     */
    // lock_kind (F2): reservation | flash (D7: el del flash vence a las 4 h, pero no bloquea la consola) | hold (la
    // cola de bench-master retiene la placa para alguien, D11). Sin lock_kind (bench anterior): con vencimiento es
    // una reserva; sin, el lock del flash. session: la sesión de agente que lo tiene.
    function lockInfo(d, now) {
        if (!d || !d.lock_user) return null;
        var kind = d.lock_kind || (d.lock_expires || d.lock_expires_epoch ? 'reservation' : 'flash');
        if (!d.lock_expires && !d.lock_expires_epoch) {
            return {user: d.lock_user, reservation: false, kind: 'flash', expires: null, until: null,
                    text: 'sin vencimiento', session: d.lock_session || null,
                    title: 'Lock del flash de ' + d.lock_user + ' (sin vencimiento; no bloquea la consola)'};
        }
        // epoch si está (no depende de zonas); si no, el ISO (con offset o local)
        var expires = d.lock_expires_epoch ? isoLocal(d.lock_expires_epoch) : d.lock_expires;
        var text = expiresText(expires, now);
        if (!text) return null;
        var until = isoLocal(parseLocal(expires).getTime() / 1000);   // hora del navegador
        var title = kind === 'flash' ? 'Lock del flash de ' + d.lock_user + ' hasta ' + until.replace('T', ' ') +
                                       ' (no bloquea la consola; volver a flashear lo renueva)'
                  : kind === 'hold' ? 'En espera para ' + d.lock_user + ' (cola de bench-master) hasta ' + until.replace('T', ' ')
                  : 'Reservada por ' + d.lock_user + ' hasta ' + until.replace('T', ' ');
        return {user: d.lock_user, reservation: kind !== 'flash', kind: kind, hold: kind === 'hold', expires: expires,
                until: until, text: text, session: d.lock_session || null,
                title: title + (d.lock_session ? ' · sesión de agente' : '')};
    }

    // ── Sesiones de agente (F2, spec bench-v3 §5) ─────────────────────────

    // Una sesión de GET api/sessions → cómo mostrarla: vivo, o sin señal hace N y se suelta en M (D6).
    function sessionView(s) {
        if (!s) return null;
        var min = function (x) { return Math.max(0, Math.round((x || 0) / 60)); };
        if (s.status === 'alive') return {cls: 'ok', text: 'vivo', stale: false, title: 'Sesión viva (última señal hace ' + min(s.silent_s) + ' min)'};
        return {cls: 'warn', stale: true, text: 'sin señal hace ' + min(s.silent_s) + ' min · se suelta en ' + min(s.expires_in) + ' min',
                title: 'Si no da señales, en ' + min(s.expires_in) + ' min se sueltan sus placas. "Mantener" la renueva.'};
    }

    // ── Personas por Tailscale (D15) ──────────────────────────────────────

    // De /api/whoami del master: en qué está esta persona. user: ya tiene usuario (entra solo); anon: no la vemos por
    // Tailscale (login con clave); request: la vemos y no tiene usuario (puede pedir acceso); pending / rejected: ya
    // pidió.
    function accessView(w) {
        w = w || {};
        var ts = w.tailscale || null;
        if (w.user) return {state: 'user', user: w.user, role: w.role, via: w.via, tailscale: ts};
        if (!ts) return {state: 'anon'};
        var req = w.request || null;
        var local = String(ts.login || '').split('@')[0].toLowerCase().replace(/[^a-z0-9]+/g, '-')
            .replace(/^[^a-z]+/, '').replace(/-+$/, '').slice(0, 28);
        var st = req && req.state === 'pending' ? 'pending' : req && req.state === 'rejected' ? 'rejected' : 'request';
        return {state: st, tailscale: ts, name: ts.name || ts.login, suggested: (req && req.user) || local || '',
                request: req};
    }

    function accessPanelHtml(v) {
        if (!v || v.state === 'user' || v.state === 'anon') return '';
        var hi = '<div><b>Hola, ' + escapeHtml(v.name) + '</b> — te vemos por Tailscale como <code>' +
                 escapeHtml(v.tailscale.login) + '</code>.</div>';
        if (v.state === 'pending') {
            return '<div class="access-panel pending"><i class="ti ti-hourglass" aria-hidden="true"></i><div>' + hi +
                   '<div>Pediste acceso como <b>' + escapeHtml(v.suggested) + '</b>: pendiente de aprobación. ' +
                   'Esta página entra sola apenas un admin lo apruebe.</div></div></div>';
        }
        return '<form class="access-panel" data-access><i class="ti ti-user-plus" aria-hidden="true"></i><div>' + hi +
               (v.state === 'rejected' ? '<div class="bad">Un admin rechazó el pedido anterior. Podés pedir de nuevo.</div>' : '') +
               '<div>Para usar los benches con tu nombre (reservar, flashear), pedí un usuario:</div>' +
               '<div class="access-row"><label>Usuario <input name="user" value="' + escapeHtml(v.suggested) +
               '" pattern="[a-z][a-z0-9-]{1,31}" autocomplete="off" autocapitalize="off" required></label>' +
               '<button type="submit" class="pill"><i class="ti ti-send" aria-hidden="true"></i>Pedir acceso</button></div>' +
               '<div class="access-err"></div></div></form>';
    }

    // Instrucciones para guardar una clave recién generada (se muestra una sola vez): `espbench login`, o a mano en el
    // almacén de cada sistema (Llavero, Administrador de credenciales, Secret Service: donde la busca keyring).
    function keySaveInstructions(user, key) {
        var u = String(user), k = String(key);
        return {
            cli: 'espbench login ' + u,
            // Lo mismo que hace `espbench login` con keyring; cada uno pide la clave (no queda en el historial).
            mac: 'security add-generic-password -U -s espbench -a ' + u + ' -w',
            windows: 'cmdkey /generic:espbench /user:' + u + ' /pass',
            linux: "secret-tool store --label='espbench " + u + "' service espbench username " + u,
            env: 'export ESPBENCH_USER=' + u + ' ESPBENCH_KEY=' + k
        };
    }

    // Ajustes → Usuarios (admin): filas de usuarios (con sus logins y si tienen clave) y de pedidos pendientes.
    function usersAdminRows(doc, requests, me) {
        var users = (doc && doc.users) || {};
        return {
            users: Object.keys(users).sort().map(function (n) {
                var u = users[n];
                return {name: n, role: u.role, display: u.name || '', logins: u.tailscale || [], disabled: !!u.disabled,
                        me: n === me, system: u.role === 'master'};
            }),
            pending: (requests || []).filter(function (r) { return r.state === 'pending'; })
                .sort(function (a, b) { return (a.created || 0) - (b.created || 0); })
        };
    }

    // Traspaso al liberar (§5.5): si la nota es del que libera (o de su usuario), por defecto se borra; si es de otro,
    // se deja.
    function handoffDefault(noteBy, me) {
        if (!noteBy || !me) return 'keep';
        return String(noteBy).split('/')[0] === String(me).split('/')[0] ? 'clear' : 'keep';
    }

    // Lo mío (yo y mis agentes) que vence en menos de `within` segundos: el aviso de 5 min de "Mis placas".
    function expiringMine(devices, me, now, within) {
        within = within == null ? 300 : within;
        now = now || Date.now() / 1000;
        if (!me) return [];
        return (devices || []).filter(function (d) {
            var l = lockInfo(d, now * 1000);
            if (!l || !l.reservation || l.hold || ['self', 'owner', 'agent'].indexOf(principalRelation(me, l.user)) < 0) return false;
            var exp = d.lock_expires_epoch || (parseLocal(l.expires).getTime() / 1000);
            return exp - now <= within && exp > now;
        });
    }

    // Texto del confirm antes de forzar (escritura con 423, o "forzar" la reserva).
    function forceConfirmText(lock, action, fallback) {
        var who;
        if (!lock) who = fallback || 'La placa está reservada por otro usuario.';
        else if (lock.reservation) who = 'La placa está reservada por ' + lock.user + ' (' + lock.text +
                                         ', hasta ' + lock.until.slice(11, 19) + ').';
        else who = 'La placa tiene el lock del flash de ' + lock.user + ' (sin vencimiento).';
        return who + '\n¿' + action + ' igual? Queda registrado como forzado.';
    }

    // Búsqueda de la home: texto libre (nombre, SN, firmware, nota...), "@usuario"
    // (solo el usuario del lock; "@" solo = cualquier placa con lock), "lock:reserva" /
    // "lock:flash" (los contadores del header) y propiedades "cat:valor" (el click en un
    // chip; "cat:" = con cualquier valor), combinables con texto: "chip:esp32-s3 lte".
    // lockKind: 'reserva' | 'flash' | ''. props: {cat: valor | [valores]}.
    function searchMatch(q, text, lockUser, lockKind, props) {
        q = (q || '').trim().toLowerCase();
        if (!q) return true;
        if (q === 'lock:reserva' || q === 'lock:flash') return lockKind === q.slice(5);
        if (q.charAt(0) === '@') return !!lockUser && lockUser.toLowerCase().indexOf(q.slice(1)) >= 0;
        var rest = [];
        var ok = q.split(/\s+/).every(function (tok) {
            var m = /^([a-z_]+):(.*)$/.exec(tok);
            // Solo una categoría de propiedades: "aa:bb:cc..." (una MAC) o "10:30" son texto.
            if (!m || PROP_CATEGORIES.indexOf(m[1]) < 0) { rest.push(tok); return true; }
            var have = propValues((props || {})[m[1]]);
            return m[2] ? have.indexOf(m[2]) >= 0 : have.length > 0;
        });
        return ok && (text || '').indexOf(rest.join(' ')) >= 0;
    }

    // ── Nota y propiedades de la placa (/api/devices: note*, props; /api/properties) ──

    // Las categorías son fijas, en el código del server (board_meta.CATEGORIES): copia a propósito
    // (searchMatch la necesita sin pedir el catálogo); tests/test_contract_parity.py compara las dos.
    var PROP_CATEGORIES = ['estado', 'uso', 'chip', 'conectividad'];
    // Sin catálogo (bench viejo, o todavía no llegó): los valores que excluyen de pick.
    var DEFAULT_EXCLUDE = {estado: ['no-tocar', 'roto']};

    function propValues(v) { return Array.isArray(v) ? v : (v ? [v] : []); }

    // La propiedad que excluye a la placa de pick (estado no-tocar / roto: exclude_pick), o null:
    // {cat, value, label} (label del catálogo si está; si no, el id con espacios: "no tocar").
    function avoidedBy(device, catalog) {
        var props = (device && device.props) || {};
        var excl = DEFAULT_EXCLUDE;
        if (catalog && catalog.length) {
            excl = {};
            catalog.forEach(function (c) {
                excl[c.id] = (c.values || []).filter(function (v) { return v.exclude_pick; }).map(function (v) { return v.id; });
            });
        }
        var cats = Object.keys(props);
        for (var i = 0; i < cats.length; i++) {
            var vals = propValues(props[cats[i]]);
            for (var j = 0; j < vals.length; j++) {
                if ((excl[cats[i]] || []).indexOf(vals[j]) < 0) continue;
                var f = findValue(catalog, cats[i], vals[j]);
                return {cat: cats[i], value: vals[j], label: f.value && f.value.label ? f.value.label : vals[j].replace(/-/g, ' ')};
            }
        }
        return null;
    }

    function avoided(device, catalog) { return !!avoidedBy(device, catalog); }

    // Nota para mostrar, o null: {text, by, ago, title}. note_at viene con la zona de la Pi.
    function noteInfo(d, now) {
        if (!d || !d.note) return null;
        var ago = d.note_at ? relTime(d.note_at, now) : null;
        var at = d.note_at ? d.note_at.replace('T', ' ').slice(0, 16) : '';
        var life = noteLifeText(d, now);
        return {text: d.note, by: d.note_by || '', ago: ago || '', life: life,
                title: 'Nota' + (d.note_by ? ' de ' + d.note_by : '') + (at ? ' · ' + at : '') +
                       (life ? ' · ' + life : '') + '\n' + d.note};
    }

    // Cuánto vive la nota (notes.py del server): "hasta liberar" (atada a la reserva con la que se escribió),
    // "vence en 2 h" (note_expires) o '' (para siempre).
    function noteLifeText(d, now) {
        if (!d || !d.note) return '';
        if (d.note_expires) return expiresText(d.note_expires, now) || 'vencida';
        return d.note_on_release ? 'hasta liberar' : '';
    }

    // Opciones de duración del editor de la nota. 'release' solo con un lock que la ate (no un hold); 'cur' = la
    // que tiene (un vencimiento): guardar sin tocarla no la cambia. def: la que va elegida.
    var NOTE_TTLS = [[3600, '1 h'], [8 * 3600, '8 h'], [86400, '1 día'], [7 * 86400, '1 semana']];

    function noteLifeOptions(d, now) {
        var opts = [], locked = !!(d && d.lock_user && d.lock_kind !== 'hold');
        if (locked || (d && d.note && d.note_on_release)) opts.push({id: 'release', label: 'hasta liberar'});
        if (d && d.note && d.note_expires) opts.push({id: 'cur', label: noteLifeText(d, now) || 'vencida'});
        NOTE_TTLS.forEach(function (t) { opts.push({id: 'ttl:' + t[0], label: t[1]}); });
        opts.push({id: 'keep', label: 'siempre'});
        var def = d && d.note ? (d.note_on_release ? 'release' : d.note_expires ? 'cur' : 'keep')
                              : (locked ? 'release' : 'keep');
        return {options: opts, def: def};
    }

    // Lo que va en el PATCH con la nota para la duración elegida ('release' y 'cur': nada, el server decide).
    function noteLifeBody(id) {
        if (id === 'keep') return {note_keep: true};
        var m = /^ttl:(\d+)$/.exec(id || '');
        return m ? {note_ttl_s: +m[1]} : {};
    }

    // handoff_note al liberar con "Dejar la nota": undefined (no tocarla) salvo que cambie el texto o que esté
    // atada a la reserva (se iría con ella).
    function handoffKeep(d, text) {
        return text !== d.note || d.note_on_release ? text : undefined;
    }

    // Línea de la nota (card y header): "✎ texto — juan · hace 5 min". Todo escapado.
    function noteHtml(d, now) {
        var n = noteInfo(d, now);
        if (!n) return '';
        var meta = [n.by, n.ago, n.life].filter(Boolean).join(' · ');
        return '<span class="note-text">' + escapeHtml(n.text) + '</span>' +
               (meta ? ' <span class="note-meta">— ' + escapeHtml(meta) + '</span>' : '');
    }

    var NOTE_MAX = 200;

    // Validación de la nota antes de mandarla (la misma regla que board_meta.clean_note).
    function noteCheck(text) {
        var t = String(text == null ? '' : text).trim();
        if (t.length > NOTE_MAX) return {ok: false, text: t, error: 'más de ' + NOTE_MAX + ' caracteres'};
        if (/[\u0000-\u001f\u007f-\u009f]/.test(t)) return {ok: false, text: t, error: 'sin saltos de línea ni tabs'};
        return {ok: true, text: t, error: null};
    }

    // Unión de catálogos (bench-master: benches con valores distintos). Mismo formato que /api/properties.
    function mergeCatalogs(lists) {
        var out = [], idx = {};
        (lists || []).forEach(function (cats) {
            (cats || []).forEach(function (c) {
                if (!idx[c.id]) { idx[c.id] = {id: c.id, label: c.label, multi: c.multi, values: []}; out.push(idx[c.id]); }
                var have = idx[c.id].values.map(function (v) { return v.id; });
                (c.values || []).forEach(function (v) { if (have.indexOf(v.id) < 0) idx[c.id].values.push(v); });
            });
        });
        return out;
    }

    function findValue(catalog, cat, id) {
        var c = (catalog || []).filter(function (x) { return x.id === cat; })[0];
        var v = c ? (c.values || []).filter(function (x) { return x.id === id; })[0] : null;
        return {cat: c || null, value: v || null};
    }

    // Chips de las propiedades, en el orden de las categorías del catálogo (las que no
    // están, al final): [{cat, value, text, warn, filter, title, unknown}].
    function propChips(props, catalog) {
        props = props || {};
        var order = (catalog || []).map(function (c) { return c.id; });
        var cats = Object.keys(props).sort(function (a, b) {
            var ia = order.indexOf(a), ib = order.indexOf(b);
            return (ia < 0 ? 1e9 : ia) - (ib < 0 ? 1e9 : ib);
        });
        var out = [];
        cats.forEach(function (cat) {
            propValues(props[cat]).forEach(function (val) {
                var f = findValue(catalog, cat, val);
                var label = f.value ? f.value.label || val : val;
                out.push({cat: cat, value: val, label: label, text: (f.cat ? f.cat.label : cat) + ': ' + label,
                          warn: !!(f.value && (f.value.warn || f.value.exclude_pick)), filter: cat + ':' + val,
                          unknown: !!catalog && !f.value,
                          title: (f.value && f.value.desc ? f.value.desc + '\n' : '') + 'click: filtrar ' + cat + ':' + val});
            });
        });
        return out;
    }

    function propChipsHtml(props, catalog) {
        return propChips(props, catalog).map(function (p) {
            return '<span class="prop-chip' + (p.warn ? ' prop-warn' : '') + (p.unknown ? ' prop-unknown' : '') +
                   '" data-filter="' + escapeHtml(p.filter) + '" title="' + escapeHtml(p.title + '\nClick: filtrar por ' + p.filter) + '">' +
                   escapeHtml(p.text) + '</span>';
        }).join('');
    }

    // Texto para el data-search de la card: "chip:esp32-s3 conectividad:lte ...".
    function propsSearchText(props) {
        return Object.keys(props || {}).map(function (cat) {
            return propValues(props[cat]).map(function (v) { return cat + ':' + v; }).join(' ');
        }).join(' ');
    }

    // Lo que necesita el editor: cada categoría con sus valores y cuáles tiene la placa
    // (un valor que la placa tiene y ya no está en el catálogo aparece igual, para poder quitarlo).
    function propsEditModel(props, catalog) {
        props = props || {};
        return (catalog || []).map(function (c) {
            var have = propValues(props[c.id]);
            var values = (c.values || []).map(function (v) {
                return {id: v.id, label: v.label || v.id, desc: v.desc || '', warn: !!(v.warn || v.exclude_pick),
                        checked: have.indexOf(v.id) >= 0};
            });
            have.forEach(function (id) {
                if (!values.some(function (v) { return v.id === id; })) {
                    values.push({id: id, label: id + ' (fuera del catálogo)', desc: '', warn: false, checked: true});
                }
            });
            return {id: c.id, label: c.label || c.id, multi: !!c.multi, values: values};
        });
    }

    // Cambios para PATCH {props: ...}: solo las categorías que cambiaron. selection: {cat: [ids]}.
    // Una categoría sin valores va como null (quitarla); las de un valor, como string.
    function propsPatch(before, selection, catalog) {
        var multi = {};
        (catalog || []).forEach(function (c) { multi[c.id] = !!c.multi; });
        var out = {}, n = 0;
        Object.keys(selection || {}).forEach(function (cat) {
            var now = selection[cat] || [];
            var was = propValues((before || {})[cat]);
            var same = now.length === was.length && now.every(function (v) { return was.indexOf(v) >= 0; });
            if (same) return;
            out[cat] = now.length ? (multi[cat] ? now.slice() : now[0]) : null;
            n++;
        });
        return n ? out : null;
    }

    // Slug de un valor nuevo (la regla de board_meta.VALUE_RE): null si no sirve.
    function propValueId(text) {
        var t = String(text || '').trim().toLowerCase().replace(/\s+/g, '-');
        return /^[a-z0-9][a-z0-9._-]*$/.test(t) && t.length <= 24 ? t : null;
    }

    // ── Eventos (/api/board/{key}/events) ─────────────────────────────────

    var EVENT_TYPES = {
        panic:     {icon: '⚠', label: 'panic'},
        boot_loop: {icon: '∞', label: 'boot loop'},
        boot:      {icon: '↻', label: 'boot'},
        flash:     {icon: '⚡', label: 'flash'},
        fw:        {icon: '◆', label: 'firmware'},
        send:      {icon: '›', label: 'send'},
        command:   {icon: '⌘', label: 'comando'},
        reserve:   {icon: '🔒', label: 'reserva'},
        release:   {icon: '🔓', label: 'libera'},
        note:      {icon: '✎', label: 'nota'},
        props:     {icon: '◇', label: 'propiedades'},
        ack:       {icon: '✓', label: 'ACK'},
        test:      {icon: '⚗', label: 'test'},
        wifi:      {icon: '📶', label: 'WiFi'},
        state:     {icon: '⇄', label: 'estado'},
        session:   {icon: '●', label: 'sesión'}
    };
    var EVENT_ORDER = Object.keys(EVENT_TYPES);

    var STATE_NAMES = {monitoring: 'monitoreando', flashing: 'flasheando', erasing: 'borrando',
                       discovering: 'iniciando', unknown: 'sin MAC', disconnected: 'desconectado'};

    // "dash (10.0.0.3)": quién forzó (lock_user del pedido y host), o ''.
    function forcedBy(d) {
        if (!d.by_user && !d.by_host) return '';
        return d.by_user ? d.by_user + (d.by_host ? ' (' + d.by_host + ')' : '') : d.by_host;
    }

    var COMMAND_NAMES = {'restart-session': 'reiniciar sesión'};

    // Durante un boot loop los panics no van como eventos: el end trae cuántos y el kind del primero y el último.
    function loopKinds(d) {
        var k = [d.first_panic, d.last_panic].filter(Boolean).map(function (x) { return PANIC_KINDS[x] || x; });
        if (k.length === 2 && k[0] === k[1]) k = [k[0]];
        return k.length ? ' (' + k.join(' … ') + ')' : '';
    }

    function eventDetail(ev) {
        var d = ev.detail || {};
        var forced = d.forced ? ' · forzado' + (forcedBy(d) ? ' por ' + forcedBy(d) : '') : '';
        switch (ev.type) {
        case 'boot': return (d.reason || '') + (d.abnormal ? ' ⚠' : '');
        case 'panic': return (PANIC_KINDS[d.kind] || d.kind || 'panic') + (d.reason ? ' (' + d.reason + ')' : '');
        case 'boot_loop': return (d.phase === 'end' ? 'fin' : 'inicio') + (d.boots ? ' · ' + d.boots + ' arranques' : '') +
                                 (d.panics ? ' · ' + d.panics + (d.panics === 1 ? ' panic' : ' panics') + loopKinds(d) : '');
        case 'fw': return [d.project, d.version].filter(Boolean).join(' ') + (d.idf ? ' · IDF ' + d.idf : '');
        case 'state': return (STATE_NAMES[d.from] || d.from || '?') + ' → ' + (STATE_NAMES[d.to] || d.to || '?');
        case 'flash': return d.ok ? '✓ ' + (d.status || 'ok') : '✗ ' + String(d.error || d.status || 'falló').replace(/_/g, ' ');
        case 'send': return '"' + (d.text || '') + '"' + (d.enter ? ' ⏎' : '') + forced;
        case 'command': return (COMMAND_NAMES[d.command] || d.command || '') + forced;
        case 'reserve': return d.expires ? 'hasta ' + d.expires.replace('T', ' ').slice(0, 16) : '';
        case 'release': return d.forced ? 'de ' + (d.user || '?') + ' · forzada' +
                                          (forcedBy(d) ? ' por ' + forcedBy(d) : '') : '';
        case 'session': return [d.tty, d.pid ? 'pid ' + d.pid : ''].filter(Boolean).join(' · ');
        case 'ack': return d.note ? '"' + d.note + '"' : '';
        case 'note': return d.text ? '"' + d.text + '"' + (d.until === 'release' ? ' · hasta liberar' : '') +
                                     (d.expires ? ' · hasta ' + d.expires.replace('T', ' ').slice(0, 16) : '')
                                   : 'borrada' + (d.reason === 'released' ? ' (se liberó la placa)' :
                                                  d.reason === 'expired' ? ' (venció)' : '');
        case 'test': return testEventDetail(d);
        case 'wifi': if (d.action === 'degrade') return 'degradada ' + wifiRuleText(d) + (d.until ? ' hasta ' + d.until.slice(11, 16) : '') + forced;
                     if (d.action === 'degrade-off') return 'degradación quitada' + (d.mac ? ' de ' + d.mac : '') + (d.reason === 'vencida' ? ' (venció)' : '') + forced;
                     return (d.action === 'on' ? 'prendida' + (d.until ? ' hasta ' + d.until.slice(11, 16) : '')
                                              : 'apagada' + (d.reason === 'vencida' ? ' (venció)' : '')) + forced;
        case 'props': return Object.keys(d.changes || {}).map(function (cat) {
            var to = propValues(d.changes[cat].to);
            return cat + (to.length ? '=' + to.join(',') : ' quitada');
        }).join(' · ');
        }
        return '';
    }

    // ── Corridas de tests (espbench test; remote/server/testrun.py) ───────────

    var TEST_RESULTS = {
        pass:    {icon: '✓', label: 'pasó', many: 'pasaron', cls: 'pass'},
        fail:    {icon: '✗', label: 'falló', many: 'fallaron', cls: 'fail'},
        timeout: {icon: '⏱', label: 'timeout', many: 'timeouts', cls: 'fail'},
        panic:   {icon: '⚠', label: 'panic', many: 'panics', cls: 'fail'},
        ignored: {icon: '–', label: 'ignorado', many: 'ignorados', cls: 'skip'},
        skipped: {icon: '–', label: 'salteado', many: 'salteados', cls: 'skip'}
    };
    var TEST_FAILED = ['fail', 'timeout', 'panic'];

    function fmtSecs(s) {
        s = +s || 0;
        return s < 10 ? s.toFixed(1).replace('.', ',') + ' s' : fmtDur(s);
    }

    function caseLabel(c) {
        return c ? (c.number != null ? '(' + c.number + ') ' : '') + (c.name || '?') : '';
    }

    // Detalle de un evento `test` según su fase.
    function testEventDetail(d) {
        var c = d.case || {};
        switch (d.phase) {
        case 'start': return (d.total || 0) + (d.total === 1 ? ' test' : ' tests') + (d.project ? ' · ' + d.project : '');
        case 'case': return '▶ ' + caseLabel(c);
        case 'result':
            var r = TEST_RESULTS[c.result] || {label: c.result || '?'};
            return r.label + ' ' + caseLabel(c) + (c.duration_s != null ? ' · ' + fmtSecs(c.duration_s) : '') +
                   (c.message && TEST_FAILED.indexOf(c.result) >= 0 ? ' · ' + c.message : '');
        case 'end':
            if (d.status === 'aborted') return 'cortada' + (d.message ? ' · ' + d.message : '') + ' · ' + (d.done || 0) + '/' + (d.total || 0);
            return d.failed ? d.failed + ' de ' + (d.total || 0) + ' fallaron' : (d.passed || 0) + '/' + (d.total || 0) + ' pasaron';
        }
        return d.phase || '';
    }

    // Ícono de un evento `test`: la fase y el resultado.
    function testEventIcon(d) {
        if (d.phase === 'case') return '▶';
        if (d.phase === 'result') return (TEST_RESULTS[(d.case || {}).result] || {icon: '·'}).icon;
        if (d.phase === 'end') return d.status === 'aborted' ? '■' : d.failed ? '✗' : '✓';
        return '⚗';
    }

    function testEventBad(d) {
        return (d.phase === 'result' && TEST_FAILED.indexOf((d.case || {}).result) >= 0) ||
               (d.phase === 'end' && (d.status === 'aborted' || d.failed > 0));
    }

    function countText(k, n) { return n + ' ' + (n === 1 ? TEST_RESULTS[k].label : TEST_RESULTS[k].many); }

    // "5 pasaron", "3 fallaron (1 falló, 1 timeout, 1 panic)", "1 ignorado": el total de fallas es el mismo número
    // que muestra el badge (fail + timeout + panic); el detalle por tipo va entre paréntesis.
    function testCountsText(counts, failed) {
        var parts = [];
        if (counts.pass) parts.push(countText('pass', counts.pass));
        if (failed) {
            var kinds = TEST_FAILED.filter(function (k) { return counts[k]; });
            var only = kinds.length === 1 && kinds[0] === 'fail';
            parts.push(failed + (failed === 1 ? ' falló' : ' fallaron') +
                       (kinds.length && !only ? ' (' + kinds.map(function (k) { return countText(k, counts[k]); }).join(', ') + ')' : ''));
        }
        ['ignored', 'skipped'].forEach(function (k) { if (counts[k]) parts.push(countText(k, counts[k])); });
        return parts;
    }

    var TEST_SHOW_S = 24 * 3600;     // una corrida terminada se muestra en la card hasta 24 h después

    /*
     * La última corrida de la placa (device.test de /api/devices) para la card y el monitor, o null (nunca corrió,
     * o terminó hace más de 24 h y no es all). {status: running|done|aborted|interrupted, cls: run|ok|bad|warn,
     * text, sub (test en curso, o hace cuánto), title, done, total, segs: [{cls: pass|fail|skip|cur, n}], pct}.
     */
    function testView(t, nowMs, all) {
        if (!t || !t.run_id) return null;
        var now = (nowMs === undefined ? Date.now() : nowMs) / 1000;
        var running = t.status === 'running';
        if (!running && !all && t.ended && now - t.ended > TEST_SHOW_S) return null;
        if (!running && !all && !t.ended && t.updated && now - t.updated > TEST_SHOW_S) return null;
        var total = Math.max(t.total || 0, t.done || 0), done = t.done || 0;
        var counts = t.counts || {};
        var failed = t.failed || 0, passed = t.passed || 0;
        var skip = (counts.ignored || 0) + (counts.skipped || 0);
        var segs = [{cls: 'pass', n: passed}, {cls: 'fail', n: failed}, {cls: 'skip', n: skip}];
        if (running && t.current) segs.push({cls: 'cur', n: 1});
        var v = {status: t.status, done: done, total: total, failed: failed, passed: passed, user: t.user || '',
                 project: t.project || '', pct: total ? Math.round(100 * done / total) : 0,
                 segs: segs.filter(function (s) { return s.n > 0; })};
        var who = [t.project, t.user].filter(Boolean).join(' · ');
        var parts = testCountsText(counts, failed);
        if (running) {
            v.cls = 'run';
            v.text = 'Tests ' + done + '/' + total;
            v.sub = t.current ? '▶ ' + caseLabel(t.current) : 'empezando…';
            if (failed) v.text += ' · ' + failed + ' ✗';
        } else if (t.status === 'done') {
            v.cls = failed ? 'bad' : 'ok';
            v.text = failed ? failed + ' de ' + total + ' fallaron' : passed + '/' + total + ' pasaron';
            v.sub = 'hace ' + agoText(t.ended, nowMs);
        } else {
            v.cls = 'warn';
            v.text = (t.status === 'aborted' ? 'Corrida cortada ' : 'Sin noticias ') + done + '/' + total;
            v.sub = 'hace ' + agoText(t.status === 'aborted' ? t.ended : t.updated, nowMs);
        }
        v.title = 'Tests' + (who ? ' (' + who + ')' : '') + ': ' + done + ' de ' + total + ' corridos' +
                  (parts.length ? ' — ' + parts.join(', ') : '') +
                  (t.status === 'interrupted' ? '\nEl cliente dejó de avisar: se cortó o perdió la red' : '') +
                  (running ? '\nLos reinicios y panics de la corrida no cuentan como problemas de la placa' : '');
        return v;
    }

    // Barra de progreso segmentada: pasaron (verde), fallaron (rojo), ignorados (gris), el que corre (pulsa).
    function testBarHtml(v) {
        if (!v) return '';
        var total = Math.max(v.total, 1);
        return '<div class="tbar" role="progressbar" aria-valuemin="0" aria-valuemax="' + v.total + '" aria-valuenow="' + v.done + '">' +
            v.segs.map(function (s) {
                return '<span class="tb-' + s.cls + '" style="width:' + (100 * s.n / total).toFixed(2) + '%"></span>';
            }).join('') + '</div>';
    }

    // Bloque de la card: título, el test en curso o hace cuánto, y la barra.
    function testBlockHtml(d, nowMs) {
        var v = testView(d.test, nowMs);
        if (!v) return '';
        return '<div class="tests t-' + v.cls + '" title="' + escapeHtml(v.title) + '">' +
            '<div class="tests-head"><i class="ti ti-flask" aria-hidden="true"></i><b>' + escapeHtml(v.text) + '</b>' +
                '<span class="tests-sub">' + escapeHtml(v.sub) + '</span></div>' +
            testBarHtml(v) + '</div>';
    }

    // Cursor del log: c:<sesión>:<offset>, o c:<sesión>:<segmento>:<offset> en un segmento n >= 1 de una sesión
    // partida (sin segmento = el 0). Copia de events._CURSOR_RE (Python): tests/test_contract_parity.py corre los
    // mismos casos en los dos lados.
    var CURSOR_RE = /^c:(\d{8}_\d{6}_\d+)(?::(\d+))?:(\d+)$/;

    // c:<sesión>[:<segmento>]:<offset> → [sesión, segmento, offset], o null.
    function parseCursor(cursor) {
        var m = CURSOR_RE.exec(cursor || '');
        return m ? [m[1], +(m[2] || 0), +m[3]] : null;
    }

    // Orden de dos cursores (<0, 0, >0) por sesión, segmento y offset; null si alguno no es un cursor.
    function cursorCmp(a, b) {
        var x = parseCursor(a), y = parseCursor(b);
        if (!x || !y) return null;
        if (x[0] !== y[0]) return x[0] < y[0] ? -1 : 1;
        return x[1] !== y[1] ? x[1] - y[1] : x[2] - y[2];
    }

    // Segmento de un cursor (0 sin segmento), o null.
    function cursorSegment(cursor) {
        var c = parseCursor(cursor);
        return c ? c[1] : null;
    }

    // c:<sesión>:<offset> → sesión, o null.
    function cursorSession(cursor) {
        var c = parseCursor(cursor);
        return c ? c[0] : null;
    }

    // 20261005_160203_812 → "2026-10-05 16:02:03"
    function sessionLabel(sid) {
        var m = /^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)/.exec(sid || '');
        return m ? m[1] + '-' + m[2] + '-' + m[3] + ' ' + m[4] + ':' + m[5] + ':' + m[6] : (sid || '');
    }

    // Archivo de la sesión de un cursor (para /api/device/{tty}/sessions/{name}). Con `seg` (del cursor): el nombre
    // del segmento cerrado, output_<sesión>_<n>.log; si es el último (todavía output.log, o output_<sesión>.log de una
    // sesión que terminó), el server lo encuentra por el header (history.session_path).
    function sessionFile(sid, current, seg) {
        if (sid && typeof seg === 'number') return 'output_' + sid + '_' + seg + '.log';
        return !sid || sid === current ? 'output.log' : 'output_' + sid + '.log';
    }

    // Lo que muestra una fila de la pestaña Eventos.
    function eventView(ev) {
        var t = EVENT_TYPES[ev.type] || {icon: '·', label: ev.type};
        var d = ev.detail || {};
        var ts = ev.ts || '';
        var detail = eventDetail(ev);
        var full = ev.type === 'panic' && d.line ? d.line : detail;
        var test = ev.type === 'test';
        return {
            icon: test ? testEventIcon(d) : t.icon, label: t.label, cls: 'ev-' + safeType(ev.type).replace(/_/g, '-'),
            date: ts.slice(0, 10), time: ts.slice(11, 19), detail: detail,
            // release forzado: user es el dueño anterior; "quién" es el que forzó
            who: (ev.type === 'release' && d.forced ? d.by_user || d.by_host : d.user) || '',
            session: cursorSession(ev.cursor), segment: cursorSegment(ev.cursor), cursor: ev.cursor || null,
            bad: ev.type === 'panic' || ev.type === 'boot_loop' || (ev.type === 'flash' && d.ok === false) ||
                 (ev.type === 'boot' && !!d.abnormal) || (test && testEventBad(d)),
            type: safeType(ev.type),
            title: ts.replace('T', ' ') + ' · ' + t.label + (full ? ': ' + full : '') +
                   (ev.cursor ? '\n' + ev.cursor : '')
        };
    }

    // Tipo usable en una clase o un atributo (los tipos vienen del server).
    function safeType(type) { return String(type).replace(/[^a-z0-9_-]/gi, ''); }

    // [{type, n, icon, label}] en el orden de EVENT_TYPES, solo los que aparecen.
    // Recibe la lista de eventos o el {tipo: n} de /events?counts=1.
    function eventCounts(events) {
        var n = {};
        if (Array.isArray(events) || !events) (events || []).forEach(function (e) { n[e.type] = (n[e.type] || 0) + 1; });
        else Object.keys(events).forEach(function (k) { n[k] = events[k]; });
        return EVENT_ORDER.concat(Object.keys(n).filter(function (k) { return !EVENT_TYPES[k]; }))
            .filter(function (k) { return n[k]; })
            .map(function (k) {
                var t = EVENT_TYPES[k] || {icon: '·', label: k};
                return {type: k, n: n[k], icon: t.icon, label: t.label};
            });
    }

    // Une dos páginas de /events (la principal y la de tipos raros: boot_loop,
    // flash, fw), sin repetidos, ordenadas por (sesión, offset) como el server.
    function mergeEvents(a, b) {
        var seen = {}, out = [];
        (a || []).concat(b || []).forEach(function (e) {
            var k = e.type + '|' + e.cursor + '|' + e.ts;
            if (!seen[k]) { seen[k] = true; out.push(e); }
        });
        function key(e) { return parseCursor(e.cursor) || ['', 0, 0]; }
        return out.sort(function (x, y) {
            var a1 = key(x), b1 = key(y);
            return a1[0] < b1[0] ? -1 : a1[0] > b1[0] ? 1 : a1[1] !== b1[1] ? a1[1] - b1[1] : a1[2] - b1[2];
        });
    }

    // Espera del próximo poll: `every` ms, o el doble por cada error seguido, hasta `max`.
    function backoffMs(every, fails, max) {
        return Math.min(max === undefined ? 30000 : max, every * Math.pow(2, Math.max(0, fails)));
    }

    /*
     * Parámetros de /api/board/{key}/log para ver un evento en contexto.
     * panic / boot_loop: del rst: anterior al siguiente (el arranque entero que
     * terminó en el crash). El resto: N líneas antes y después (un boot muestra
     * lo que pasó antes del reset; un send, lo previo y la respuesta). Sin
     * cursor (evento viejo sin cursor): null.
     */
    function eventContext(ev, before, after) {
        if (!ev || !ev.cursor) return null;
        var q = {around: ev.cursor, raw: '1', max_lines: '2000'};
        if (ev.type !== 'panic' && ev.type !== 'boot_loop') {
            q.before = String(before === undefined ? 40 : before);
            q.after = String(after === undefined ? 200 : after);
        }
        return q;
    }

    // Línea compacta de /log ("HH:MM:SS.mmm > x", o con fecha si es de otro
    // día) → línea con el prefijo del DeviceLog, para renderla como las del vivo.
    var COMPACT_RE = /^\d\d:\d\d:\d\d\.\d{3} [>|\u21aa] /;
    function expandRangeLine(line, date) {
        return date && COMPACT_RE.test(line) ? date + ' ' + line : line;
    }

    /*
     * Índice de la línea del evento dentro del contexto, o -1. `seq` es lo que
     * devuelve around=<cursor>&before=N&after=0: las N líneas previas y, al
     * final, la del evento. Se compara con la hora (ms) incluida y, entre líneas
     * idénticas (mismo texto en el mismo ms), gana la que tiene más líneas
     * previas iguales a las de `seq`; si empatan, la primera.
     */
    function findLine(lines, seq, date, seqDate) {
        if (!seq || !seq.length) return -1;
        if (typeof seq === 'string') seq = [seq];
        var want = seq.map(function (l) { return expandRangeLine(l, seqDate); });
        var have = lines.map(function (l) { return expandRangeLine(l, date); });
        var last = want.length - 1, best = -1, bestScore = -1;
        for (var i = 0; i < have.length; i++) {
            if (have[i] !== want[last]) continue;
            var k = 1;
            while (k <= last && i - k >= 0 && have[i - k] === want[last - k]) k++;
            if (k > bestScore) { best = i; bestScore = k; }
        }
        return best;
    }

    // Offset de un cursor dentro de su segmento, o null. Para comparar dos cursores, cursorCmp.
    function cursorOffset(cursor) {
        var c = parseCursor(cursor);
        return c ? c[2] : null;
    }

    // ── Marcas de eventos en el log en vivo ───────────────────────────────

    // Copia de serial_watch._PANIC_RES / _RESET_RE: tests/test_linemark_parity.py
    // corre los mismos casos en Python y en node y exige el mismo resultado.
    var MARK_PANIC_RE = new RegExp([
        "Guru Meditation Error: Core\\s+\\d+ panic'ed \\(([^)]*)\\)", 'abort\\(\\) was called',
        'Brownout detector was triggered', 'Task watchdog got triggered',
        '\\*\\*\\*ERROR\\*\\*\\* A stack overflow in task (\\S+)', 'assert failed:'
    ].join('|'));
    var MARK_BOOT_RE = /rst:0x[0-9a-fA-F]+ \(([A-Z0-9_]+)\)/;

    /*
     * Marca de una línea por su contenido: 'boot' (rst:) o 'panic' (el inicio de
     * un panic: la misma detección que serial_watch.line_kind, no el backtrace
     * ni el "Rebooting..."), o null. Solo líneas seriales (o sin prefijo).
     */
    function lineMark(line) {
        var p = splitPrefix(line);
        if (p.origin === '|') return null;
        var body = stripAnsi(p.body);
        var i = body.lastIndexOf('\r');
        if (i >= 0) body = body.slice(i + 1);
        if (MARK_BOOT_RE.test(body)) return 'boot';
        if (MARK_PANIC_RE.test(body)) return 'panic';
        return null;
    }

    // ── Categorías del log (copia de server/logcat.py: tests/test_logcat_parity.py) ──
    // El catálogo es el de GET api/log-categories (el del bench o el default, con banco y otros al final).
    var LOGCAT_IDF_RE = /^([EWIDV]) \([^)]*\) ([^:\s]+)/;
    var LOGCAT_TAGLOG_RE = /^(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \| )?(INFO|WARN|ERROR|DEBUG)\s*\| /;
    var LOGCAT_TAGLOG_LEVEL = {INFO: 'I', WARN: 'W', ERROR: 'E', DEBUG: 'D'};
    var LOG_LEVELS = [{id: 'E', label: 'Errores'}, {id: 'W', label: 'Warnings'}, {id: 'I', label: 'Info'}];

    // El cuerpo como logrange.clean_text: sin los \r del final, el último segmento de \r, sin ANSI.
    function cleanBody(body) {
        body = body.replace(/\r+$/, '');
        var i = body.lastIndexOf('\r');
        return stripAnsi(i >= 0 ? body.slice(i + 1) : body);
    }

    /*
     * logCategorizer(catálogo).classify(línea, anterior) → {cat, lvl} (lvl: E W I D V o null).
     * La línea con o sin el prefijo del DeviceLog; `anterior`, lo que dio la línea anterior (o null):
     * una línea sin tag que no matchea ninguna regex ni es panic/reset hereda categoría y nivel.
     * Reglas: server/logcat.py. Una regex del catálogo que JS no entiende se ignora.
     */
    function logCategorizer(catalog) {
        var cats = (catalog && catalog.categories) || [];
        var has = Object.prototype.hasOwnProperty;
        var exact = {}, prefix = [], lines = [];
        cats.forEach(function (c) {
            (c.tags || []).forEach(function (t) {
                if (t.slice(-1) === '*') prefix.push([t.slice(0, -1), c.id]);
                else if (!has.call(exact, t)) exact[t] = c.id;
            });
        });
        cats.forEach(function (c) {
            (c.lines || []).forEach(function (pat) {
                try { lines.push([new RegExp(pat), c.id]); } catch (e) { /* ignorada */ }
            });
        });
        function tagCategory(tag) {
            if (has.call(exact, tag)) return exact[tag];
            for (var i = 0; i < prefix.length; i++) if (tag.indexOf(prefix[i][0]) === 0) return prefix[i][1];
            return 'otros';
        }
        function classify(line, prev) {
            var p = splitPrefix(line);
            var body = cleanBody(p.body);
            var m;
            if (p.origin === '|' || (p.origin === null && LOGCAT_TAGLOG_RE.test(body))) {
                m = LOGCAT_TAGLOG_RE.exec(body);
                return {cat: 'banco', lvl: m ? LOGCAT_TAGLOG_LEVEL[m[1]] : null};
            }
            m = LOGCAT_IDF_RE.exec(body);
            if (m) return {cat: tagCategory(m[2]), lvl: m[1]};
            var lvl = MARK_BOOT_RE.test(body) ? 'W' : MARK_PANIC_RE.test(body) ? 'E' : null;
            var cat = null;
            for (var i = 0; i < lines.length; i++) {
                if (lines[i][0].test(body)) { cat = lines[i][1]; break; }
            }
            if (cat === null && lvl === null) return prev || {cat: 'otros', lvl: null};
            return {cat: cat || 'otros', lvl: lvl};
        }
        return {classify: classify, categories: cats};
    }

    // ¿La línea ({cat, lvl}) pasa el filtro? cats / lvls: {id: true} o null (sin filtro). I incluye D y V.
    function logFilterPasses(cls, cats, lvls) {
        if (!cls) return true;
        if (cats && !cats[cls.cat]) return false;
        if (lvls) {
            var l = cls.lvl === 'D' || cls.lvl === 'V' ? 'I' : cls.lvl;
            if (!l || !lvls[l]) return false;
        }
        return true;
    }

    // Selección guardada (localStorage) → {cats, lvls} con solo lo que existe en el catálogo; vacío = null.
    function logFilterSelection(saved, categories) {
        var known = {}, out = {cats: null, lvls: null};
        (categories || []).forEach(function (c) { known[c.id] = true; });
        ((saved && saved.cats) || []).forEach(function (id) {
            if (known[id]) (out.cats = out.cats || {})[id] = true;
        });
        ((saved && saved.lvls) || []).forEach(function (id) {
            if (LOG_LEVELS.some(function (l) { return l.id === id; })) (out.lvls = out.lvls || {})[id] = true;
        });
        return out;
    }

    // 950 → "950", 1234 → "1,2k", 12345 → "12k".
    function compactCount(n) {
        if (n < 1000) return String(n);
        if (n < 10000) return (Math.floor(n / 100) / 10).toFixed(1).replace('.', ',') + 'k';
        return Math.floor(n / 1000) + 'k';
    }

    /*
     * Barra de filtros del monitor: un chip por categoría y uno por nivel (aria-pressed), con la
     * cantidad de líneas de cada uno en la vista (counts: {cat: {id: n}, lvl: {E: n}}; los números
     * se actualizan aparte, por data-n). "Limpiar" si hay algo elegido.
     */
    function logCatBarHtml(categories, counts, cats, lvls) {
        counts = counts || {cat: {}, lvl: {}};
        function chip(kind, id, label, n, on, extra) {
            return '<button type="button" class="lc-chip' + (extra || '') + (on ? ' on' : '') + (n ? '' : ' zero') +
                '" data-' + kind + '="' + escapeHtml(id) + '" aria-pressed="' + (on ? 'true' : 'false') + '"' +
                ' title="' + (on ? 'Sacar ' + escapeHtml(label) + ' del filtro' : 'Filtrar por ' + escapeHtml(label)) + '">' +
                escapeHtml(label) + ' <span class="lc-n" data-n="' + kind + ':' + escapeHtml(id) + '">' +
                compactCount(n) + '</span></button>';
        }
        var html = '<span class="lc-group" role="group" aria-label="Categorías">' +
            (categories || []).map(function (c) {
                return chip('cat', c.id, c.label || c.id, counts.cat[c.id] || 0, !!(cats && cats[c.id]));
            }).join('') + '</span><span class="lc-group" role="group" aria-label="Niveles">' +
            LOG_LEVELS.map(function (l) {
                return chip('lvl', l.id, l.label, counts.lvl[l.id] || 0, !!(lvls && lvls[l.id]),
                            ' lc-lvl lc-lvl-' + l.id.toLowerCase());
            }).join('') + '</span>';
        if (cats || lvls) html += '<button type="button" class="lc-clear" data-clear="1" title="Sacar los filtros de categoría y nivel">' +
            '<i class="ti ti-x" aria-hidden="true"></i>Limpiar</button>';
        return html;
    }

    // "2026-10-05T16:02:03.123" (o con espacio) → ms epoch local, o null.
    function tsMs(iso) {
        var m = /^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d{1,3}))?/.exec(iso || '');
        if (!m) return null;
        return new Date(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6], +((m[7] || '0') + '00').slice(0, 3)).getTime();
    }

    /*
     * Eventos del api (send, command, flash) → la línea del vivo donde marcarlos.
     * El WebSocket manda texto, sin offsets: se ubican por hora.
     * - Ventana: desde t − back (150 ms: el api registra el evento después de
     *   mandar las teclas y el eco puede tener hora anterior).
     * - send con texto: el eco, una línea en [t − back, t + 2 s] que lo contenga.
     *   Entre varias, la ÚLTIMA con hora ≤ t (el eco llega antes de que el api
     *   registre el evento; si el firmware imprimió el mismo texto un instante
     *   antes, queda antes del eco), o si no hay, la primera después de t. Sin
     *   ninguna, la primera línea de la ventana.
     * - El resto: la primera línea de la ventana. El inicio de un test (`test` start/case) sin el margen de 150 ms:
     *   el cliente avisa apenas leyó el resultado del anterior, y esa línea quedaría marcada como inicio del
     *   siguiente. El resultado (`result`/`end`) sí lo usa: cae en la línea de Unity que lo imprimió.
     * - Si la candidata está a más de 5 s, no se marca (la placa estuvo callada:
     *   la marca caería en una línea que no tiene nada que ver).
     * Aproximado a propósito (ver remote/dashboard/CLAUDE.md).
     *
     * add(events) → cuántos nuevos. feed(handle, lineIso, lineText) → [{ev, handle}]
     * a marcar (handle puede ser el de una línea anterior: el fallback de un send);
     * hay que llamarla en orden de líneas. flush(nowMs) resuelve los send cuya
     * ventana de texto ya pasó aunque no haya llegado otra línea.
     */
    function testStarts(ev) {
        return ev.type === 'test' && !!ev.detail && (ev.detail.phase === 'start' || ev.detail.phase === 'case');
    }

    function EventMarks(opts) {
        opts = opts || {};
        this.back = opts.back === undefined ? 150 : opts.back;
        this.textWindow = opts.textWindow === undefined ? 2000 : opts.textWindow;
        this.maxGap = opts.maxGap === undefined ? 5000 : opts.maxGap;
        this.reset();
    }

    EventMarks.prototype.reset = function () {
        this._seen = {};
        this._pending = [];
    };

    EventMarks.prototype.add = function (events) {
        var added = 0;
        for (var i = 0; i < (events || []).length; i++) {
            var ev = events[i];
            var key = ev.type + '|' + ev.cursor + '|' + ev.ts;
            var t = tsMs(ev.ts);
            if (this._seen[key] || t === null) continue;
            this._seen[key] = true;
            var text = ev.type === 'send' && ev.detail && ev.detail.text ? String(ev.detail.text).toLowerCase() : null;
            this._pending.push({t: t, ev: ev, text: text, fallback: null, best: null, back: testStarts(ev) ? 0 : this.back});
            added++;
        }
        this._pending.sort(function (a, b) { return a.t - b.t; });
        return added;
    };

    EventMarks.prototype.pending = function () { return this._pending.length; };

    EventMarks.prototype.feed = function (handle, lineIso, lineText) {
        var lt = tsMs(lineIso);
        var out = [];
        if (lt === null) return out;
        var low = String(lineText || '').toLowerCase();
        var keep = [];
        for (var i = 0; i < this._pending.length; i++) {
            var p = this._pending[i];
            if (lt < p.t - p.back) { keep.push(p); continue; }
            if (p.fallback === null && lt > p.t + this.maxGap) continue;          // demasiado lejos: sin marca
            var hit = !!p.text && lt <= p.t + this.textWindow && low.indexOf(p.text) >= 0;
            if (!p.text) {
                out.push({ev: p.ev, handle: handle});
            } else if (hit && lt <= p.t) {
                p.best = handle;                     // por ahora el último eco antes de t
                if (p.fallback === null) p.fallback = handle;
                keep.push(p);
            } else if (p.best !== null && lt > p.t) {
                out.push({ev: p.ev, handle: p.best});
            } else if (hit) {
                out.push({ev: p.ev, handle: handle});
            } else if (lt > p.t + this.textWindow) {
                out.push({ev: p.ev, handle: p.fallback !== null ? p.fallback : handle});
            } else {
                if (p.fallback === null) p.fallback = handle;
                keep.push(p);
            }
        }
        this._pending = keep;
        return out;
    };

    EventMarks.prototype.flush = function (nowMs) {
        var out = [], keep = [];
        for (var i = 0; i < this._pending.length; i++) {
            var p = this._pending[i];
            if (p.best !== null && nowMs > p.t) out.push({ev: p.ev, handle: p.best});
            else if (p.fallback !== null && nowMs > p.t + this.textWindow) out.push({ev: p.ev, handle: p.fallback});
            else if (nowMs > p.t + 10 * 60 * 1000) continue;              // nunca llegó una línea: se olvida
            else keep.push(p);
        }
        this._pending = keep;
        return out;
    };

    // ── Cards (compartido con bench-master) ───────────────────────────────

    // Clase de la franja de color de la card según estado de la FSM y salud.
    // Una placa sana con estado no-tocar/roto (avoided) no es "ok": st-avoid (no se elige).
    function cardState(device, catalog) {
        if (device.status !== 'RUNNING') return 'st-down';
        if (device.state === 'flashing' || device.state === 'erasing' || device.state === 'discovering') return 'st-busy';
        if (device.state === 'unknown') return 'st-unknown';
        var lvl = healthLevel(device.health, device.acked);
        return lvl === 'bad' ? 'st-bad' : lvl === 'warn' ? 'st-warn' : avoided(device, catalog) ? 'st-avoid' : 'st-ok';
    }

    // Estado de la FSM (run/<tty>.json). "monitoring" es lo normal y no lleva badge.
    var STATE_BADGES = {
        discovering: ['badge-busy',    'INICIANDO'],
        flashing:    ['badge-busy',    'FLASHEANDO'],
        erasing:     ['badge-busy',    'BORRANDO'],
        unknown:     ['badge-unknown', 'SIN MAC'],
        disconnected:['badge-down',    'DESCONECTADO']
    };

    function stateBadgeHtml(device) {
        var b = STATE_BADGES[device.state];
        return b ? '<span class="badge ' + b[0] + '">' + b[1] + '</span>' : '';
    }

    // Filas de firmware de la card: versión de la app (el proyecto en el tooltip: suele repetir
    // el HW) y ESP-IDF, cada una en su fila. [{label, html, title}]
    function fwRows(device) {
        var rows = [];
        var app = device.fw_version || device.fw_project;
        if (app) rows.push({label: 'App', html: '<span class="fw-version">' + escapeHtml(app) + '</span>',
                            title: device.fw_project ? 'Proyecto: ' + device.fw_project : ''});
        if (device.fw_idf) rows.push({label: 'ESP-IDF', html: escapeHtml(device.fw_idf), title: ''});
        return rows;
    }

    function lastFlashHtml(device, now) {
        if (!device.last_flash_ts) return '<span class="dim">nunca</span>';
        var icon = device.last_flash_ok === true ? '<span class="ok-mark">✓</span> '
                 : device.last_flash_ok === false ? '<span class="fail-mark">✗</span> ' : '';
        var who = device.last_flash_user ? ' <span class="dim">·</span> ' + escapeHtml(device.last_flash_user) : '';
        return icon + escapeHtml(relTime(device.last_flash_ts, now) || device.last_flash_ts) + who;
    }

    // Contadores del header. Los devices sin MAC (st-unknown) cuentan en el total y nada más.
    // Locks: reservas vigentes (con `who` para el tooltip) y locks del flash, por separado.
    function summarize(devices, now, catalog) {
        var c = {total: devices.length, ok: 0, busy: 0, bad: 0, down: 0, avoid: 0, reserved: 0, flashLocked: 0, who: []};
        devices.forEach(function (d) {
            var st = cardState(d, catalog);
            if (st === 'st-down') c.down++;
            else if (st === 'st-busy') c.busy++;
            else if (st === 'st-bad' || st === 'st-warn') c.bad++;
            else if (st === 'st-avoid') c.avoid++;
            else if (st !== 'st-unknown') c.ok++;
        });
        devices.forEach(function (d) {
            var lock = lockInfo(d, now);
            if (!lock) return;
            if (lock.reservation) {
                c.reserved++;
                // hora fija, no "vence en": el tooltip no se refresca con el tick
                c.who.push(lock.user + ' → ' + (d.device_key || d.tty_name) + ' (hasta ' + lock.until.slice(11, 16) + ')');
            } else {
                c.flashLocked++;
            }
        });
        return c;
    }

    // ── URLs ──────────────────────────────────────────────────────────────

    // Directorio de la página: "/" servida directo por el bench, "/bench/<nombre>/"
    // a través de bench-master. Todas las URLs del dashboard son relativas a esto.
    // Las páginas de un bench en la app del master (/benches/<n>, /benches/<n>/<tty>) llevan
    // <base href="/bench/<n>/">: sus URLs relativas (api/, ws/, el token de auth.js) van a ese bench.
    function basePath(pathname) {
        var m = /^(.*?)\/benches\/([^/]+)(?:\/|$)/.exec(pathname || '');
        if (m) return m[1] + '/bench/' + m[2] + '/';
        return pathname.replace(/[^/]*$/, '') || '/';
    }

    function wsUrl(loc, rel) {
        var proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
        return proto + '//' + loc.host + basePath(loc.pathname) + rel;
    }

    // ── v2: estado, actividad y card de placa (bench y bench-master) ──────

    var SILENT_S = 300;      // monitoreando y sin imprimir nada hace 5 min: "sin log"

    function silentFor(d, nowMs) {
        if (!d || d.bench_online === false || d.status !== 'RUNNING' || d.state !== 'monitoring' || !d.last_log_epoch) return null;
        var s = ((nowMs === undefined ? Date.now() : nowMs) / 1000) - d.last_log_epoch;
        return s >= SILENT_S ? s : null;
    }

    // Estado de la placa en una palabra: {cls: ok|bad|warn|flash|off|avoid, text}. El orden es la prioridad.
    // avoid: sana, pero con una propiedad que la excluye de pick (estado no-tocar / roto; catalog
    // = /api/properties, sin él los de siempre). No es "ok": no se elige.
    function boardStatus(d, nowMs, catalog) {
        // bench-master: el bench no responde y lo que se ve es su último snapshot.
        if (d.bench_online === false) return {cls: 'off', text: 'Offline'};
        if (d.status !== 'RUNNING') return {cls: 'off', text: d.state === 'disconnected' ? 'Desconectada' : 'Caída'};
        if (d.state === 'flashing') return {cls: 'flash', text: 'Flasheando'};
        if (d.state === 'erasing') return {cls: 'flash', text: 'Borrando'};
        if (d.state === 'discovering') return {cls: 'flash', text: 'Iniciando'};
        if (d.state === 'unknown') return {cls: 'warn', text: 'Sin MAC'};
        var h = d.health || {};
        // Corriendo tests: sus reinicios, panics y boot loops son esperables (d.acked los cubre).
        if (d.test && d.test.status === 'running') return {cls: 'test', text: 'Testeando'};
        if (h.boot_loop && !(d.acked && d.acked.boot_loop)) return {cls: 'bad', text: 'Boot loop'};
        // Con un ACK, h.panics cuenta también los de antes: sin número.
        if (panicActive(h, d.acked)) return {cls: 'bad', text: h.panics === 1 || d.acked ? 'Panic' : h.panics + ' panics'};
        if (silentFor(d, nowMs) !== null) return {cls: 'warn', text: 'Sin log'};
        if (healthLevel(h, d.acked) === 'warn') return {cls: 'warn', text: 'Reset anormal'};
        var av = avoidedBy(d, catalog);
        if (av) return {cls: 'avoid', text: av.label.charAt(0).toUpperCase() + av.label.slice(1)};
        return {cls: 'ok', text: 'En línea'};
    }

    /*
     * Lo que el monitor (device.html) muestra y deja hacer según /api/device/{tty}. d: el device, null si el api
     * dio 404 (no hay placa en ese tty) o undefined si no contestó. {status: {cls, text} (el mismo de la card),
     * write: puede recibir Reset/Boot/Enviar, session: puede reiniciar la sesión (aunque el proceso esté caído:
     * es para eso), reason: por qué no, empty: texto del log vacío}.
     */
    var BUSY_TEXT = {flashing: 'Flasheando: esperá a que termine', erasing: 'Borrando: esperá a que termine',
                     discovering: 'Iniciando: todavía no leyó la MAC'};
    function monitorState(d, tty, nowMs, catalog) {
        if (d === null) {
            var nf = 'No hay ninguna placa en ' + tty;
            return {status: {cls: 'off', text: 'No existe'}, write: false, session: false, reason: nf,
                    empty: nf + '. Volvé a Placas y elegí otra.'};
        }
        if (!d) {
            return {status: {cls: 'off', text: 'Sin datos'}, write: false, session: false,
                    reason: 'El bench no contestó: no se sabe en qué estado está la placa', empty: null};
        }
        var st = boardStatus(d, nowMs, catalog);
        var reason = null;
        if (d.status !== 'RUNNING') {
            reason = d.state === 'disconnected' ? 'La placa está desconectada' : 'El proceso de la placa no corre: reiniciá la sesión';
        } else if (BUSY_TEXT[d.state]) {
            reason = BUSY_TEXT[d.state];
        }
        return {status: st, write: !reason, session: true, reason: reason,
                empty: d.status !== 'RUNNING' ? reason + '. El log de la sesión está vacío.'
                                              : 'Esperando datos del serial de ' + tty + '…'};
    }

    // Tiempo encendida desde el último boot visto: [número, unidad, número, unidad] o null.
    function uptimeParts(d, nowMs) {
        var r = d && d.health && d.health.last_reset;
        var t = r && parseLocal(r.ts);
        if (!t || d.state !== 'monitoring') return null;
        var s = Math.max(0, ((nowMs === undefined ? Date.now() : nowMs) - t.getTime()) / 1000);
        var m = Math.floor(s / 60), h = Math.floor(m / 60), days = Math.floor(h / 24);
        if (days > 0) return [String(days), 'd', String(h % 24), 'h'];
        if (h > 0) return [String(h), 'h', String(m % 60), 'min'];
        if (m > 0) return [String(m), 'min'];
        return [String(Math.floor(s)), 's'];
    }

    function agoText(epochS, nowMs) {
        if (!epochS) return '—';
        return fmtDur(((nowMs === undefined ? Date.now() : nowMs) / 1000) - epochS);
    }

    // Totales de una lista de buckets de /api/activity.
    function activityTotals(buckets) {
        var t = {boot: 0, panic: 0, flash: 0, boot_loop: 0, reserve: 0, test: 0, test_fail: 0};
        (buckets || []).forEach(function (b) { for (var k in t) t[k] += b[k] || 0; });
        return t;
    }

    // Buckets de 1 h → barras de `size` horas, agrupando desde la hora actual (el primer grupo puede quedar
    // incompleto). Cada barra lleva _h0 (su primera hora) y _n (cuántas horas suma): activityBarsHtml las usa
    // para el tooltip y para saber si quedó antes del ACK.
    function aggregateBuckets(buckets, size) {
        if (!buckets || !(size > 1)) return buckets;
        var out = [], end = buckets.length;
        while (end > 0) {
            var h0 = Math.max(0, end - size), b = {_h0: h0, _n: end - h0};
            for (var i = h0; i < end; i++) for (var k in buckets[i]) {
                var v = buckets[i][k];
                if (typeof v === 'number') b[k] = (b[k] || 0) + v;
                else if (v === true) b[k] = true;
            }
            out.unshift(b);
            end = h0;
        }
        return out;
    }

    // Horas → "5 h", "3 d 4 h" (desde 48 h, en días).
    function hoursText(h) {
        if (h < 48) return h + ' h';
        var d = Math.floor(h / 24), r = h % 24;
        return d + ' d' + (r ? ' ' + r + ' h' : '');
    }

    var BAR_H = {boot: 38, test: 52, flash: 66, panic: 100};
    function barKind(b) {
        if (b.panic || b.boot_loop) return 'panic';
        if (b.flash) return 'flash';
        if (b.test || b.test_boot || b.test_panic) return 'test';
        if (b.boot) return 'boot';
        return '';
    }

    // Una barra por hora (la más vieja a la izquierda), coloreada por lo peor que pasó en esa hora.
    // acked: las primeras `acked` horas terminaron antes del ACK (van atenuadas).
    // Con barras de varias horas (aggregateBuckets) cada una dice su rango y va atenuada si terminó antes del ACK.
    // Tooltip de una barra (o celda del mapa de calor) y si quedó antes del ACK: {title, before}.
    function bucketInfo(b, i, hours, acked) {
        var h0 = b._n ? b._h0 : i, len = b._n || 1;
        var ago = len > 1 ? hoursText(hours - h0) + ' – ' + hoursText(hours - h0 - len) : hoursText(hours - h0);
        var before = h0 + len - 1 < (acked || 0);
        var parts = [];
        if (b.boot) parts.push(b.boot + (b.boot === 1 ? ' reinicio' : ' reinicios'));
        if (b.panic) parts.push(b.panic + (b.panic === 1 ? ' panic' : ' panics'));
        if (b.boot_loop) parts.push('boot loop');
        if (b.flash) parts.push(b.flash + (b.flash === 1 ? ' flash' : ' flashes'));
        if (b.test) parts.push(b.test + (b.test === 1 ? ' test' : ' tests') + (b.test_fail ? ' (' + b.test_fail + ' fallaron)' : ''));
        if (b.test_boot || b.test_panic) parts.push('en los tests: ' + [b.test_boot ? b.test_boot + ' reinicios' : '',
                                                     b.test_panic ? b.test_panic + ' panics' : ''].filter(Boolean).join(', '));
        if (b.reserve) parts.push('reservada');
        var title = 'Hace ' + ago + (parts.length ? ': ' + parts.join(', ') : ': sin novedades') +
                    (before && parts.length ? ' (antes del ACK)' : '');
        return {title: title, before: before};
    }

    // Horas que cubren los buckets (agregados o no).
    function bucketHours(buckets) {
        var n = (buckets || []).length;
        return n && buckets[n - 1]._n ? buckets[n - 1]._h0 + buckets[n - 1]._n : n;
    }

    function activityBarsHtml(buckets, acked) {
        var hours = bucketHours(buckets);
        return (buckets || []).map(function (b, i) {
            var k = barKind(b);
            var inf = bucketInfo(b, i, hours, acked);
            return '<span class="' + (k + (b.reserve ? ' resv' : '') + (b.test_fail ? ' tfail' : '') + (inf.before ? ' acked' : '')).trim() + '" style="height:' +
                   (k ? BAR_H[k] : 8) + '%" title="' + escapeHtml(inf.title) + '"></span>';
        }).join('');
    }

    // Chips de salud de la máquina del bench (GET /api/bench/health). [{icon, value, label, level}]
    // ── WiFi del banco (GET api/wifi, docs/specs/bench-wifi.md) ──────────────
    var WIFI_HOURS = [1, 4, 8, 12];

    function hhmm(iso) { return typeof iso === 'string' && iso.length >= 16 ? iso.slice(11, 16) : ''; }

    // Chip del header: null si el bench no tiene WiFi (una Pi sin dongle: no se muestra nada).
    function wifiView(w) {
        if (!w || !w.available) return null;
        if (w.configured === false) {
            return {cls: 'wifi-off', icon: 'wifi', value: 'WiFi', label: 'sin configurar',
                    title: 'Dongle enchufado (' + (w.iface || '?') + ') · click para configurar la red'};
        }
        if (w.on === null || w.on === undefined) {
            return {cls: 'warn', icon: 'wifi-off', value: 'WiFi', label: '¿?', title: w.error || 'No se pudo leer el estado del WiFi'};
        }
        if (!w.on) {
            return {cls: 'wifi-off' + (w.error ? ' warn' : ''), icon: 'wifi-off', value: 'WiFi', label: 'apagada',
                    title: (w.ssid || '') + (w.error ? ' · ' + w.error : '') + ' · click para prenderla'};
        }
        var n = (w.clients || []).length;
        return {cls: 'wifi-on', icon: 'wifi', value: 'WiFi',
                label: n + (n === 1 ? ' placa' : ' placas') + (w.until ? ' · hasta ' + hhmm(w.until) : ''),
                title: (w.ssid || '') + (w.by ? ' · prendida por ' + w.by : '') + ' · click para ver o apagar'};
    }

    function wifiChipHtml(w) {
        var v = wifiView(w);
        if (!v) return '';
        return '<button type="button" class="mchip wifi ' + v.cls + '" id="wifi-chip" title="' + escapeHtml(v.title) + '" aria-haspopup="true">' +
            '<i class="ti ti-' + v.icon + '" aria-hidden="true"></i><b>' + escapeHtml(v.value) + '</b> ' + escapeHtml(v.label) + '</button>';
    }

    // "hasta las 18:40" para prender ahora `hours` horas (hora local del navegador).
    function wifiUntilText(hours, nowMs) {
        var d = new Date((nowMs || Date.now()) + hours * 3600e3);
        return 'hasta las ' + String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    }

    // Formulario de la red (sin configurar, o "Configurar"): SSID, clave (nunca se muestra la guardada) y canal.
    // Guardar = data-save; Cancelar (solo si ya estaba configurada) = data-cancel. Error en .wm-err[data-err].
    function wifiConfigHtml(w) {
        var configured = !!(w && w.configured);
        var ch = (w && w.channel) || 6, opts = '';
        for (var i = 1; i <= 13; i++) opts += '<option value="' + i + '"' + (i === ch ? ' selected' : '') + '>' + i + '</option>';
        return '<div class="wm-title">' + (configured ? 'Red del banco' : 'Configurar la red del banco') + '</div>' +
            '<div class="wm-sub">' + escapeHtml(configured ? 'Cambiar nombre, clave o canal.' :
                'Dongle ' + ((w && w.iface) || '') + ': la red de configuración que ya conocen las placas.') + '</div>' +
            '<label class="wm-field">Nombre (SSID)<input name="ssid" maxlength="32" autocomplete="off" spellcheck="false" value="' +
                escapeHtml((w && w.ssid) || '') + '"></label>' +
            '<label class="wm-field">Clave<input name="password" type="password" maxlength="63" autocomplete="new-password" placeholder="' +
                (configured ? 'sin cambios' : '8 a 63 caracteres') + '"></label>' +
            '<label class="wm-field">Canal (2,4 GHz)<select name="channel">' + opts + '</select></label>' +
            '<div class="wm-err" data-err></div>' +
            '<div class="wm-acts">' + (configured ? '<button type="button" data-cancel="1">Cancelar</button>' : '') +
                '<button type="button" class="wm-go" data-save="1">Guardar</button></div>' +
            '<div class="wm-note">La clave se guarda solo en el bench y no se vuelve a mostrar.</div>';
    }

    // Lo que se va a mandar, o el error a mostrar (la misma validación que el server).
    function wifiConfigCheck(v, configured) {
        var ssid = v.ssid || '', pass = v.password || '';
        if (!ssid.trim()) return 'Falta el nombre de la red';
        if (new TextEncoder().encode(ssid).length > 32 || /[\x00-\x1f\x7f]/.test(ssid)) return 'El nombre tiene que tener hasta 32 caracteres';
        if (!pass && !configured) return 'Falta la clave';
        if (pass && (pass.length < 8 || pass.length > 63 || /[^\x20-\x7e]/.test(pass))) return 'La clave tiene que tener entre 8 y 63 caracteres comunes (sin acentos ni ñ)';
        var ch = +v.channel;
        if (!(ch >= 1 && ch <= 13)) return 'Canal entre 1 y 13';
        return null;
    }

    // ── Degradar el WiFi de una placa (POST api/wifi/degrade, docs/specs/bench-wifi.md) ──────────────
    var DEGRADE_MINUTES = [10, 30, 60, 120, 240];

    // "50 ±5 ms · 1,5 % · 2 Mbit/s": lo que se aplica, en el orden en que se siente (latencia, pérdida, ancho).
    function wifiRuleText(r) {
        var parts = [];
        if (r.delay_ms || r.jitter_ms) parts.push((r.delay_ms || 0) + (r.jitter_ms ? ' ±' + r.jitter_ms : '') + ' ms');
        if (r.loss_pct) parts.push(String(r.loss_pct).replace('.', ',') + ' %');
        if (r.rate_kbit) parts.push(r.rate_kbit >= 1000 ? String(r.rate_kbit / 1000).replace('.', ',') + ' Mbit/s' : r.rate_kbit + ' kbit/s');
        return parts.join(' · ');
    }

    // Formulario de una placa (data-mac). Aplicar = data-apply, Cancelar = data-cancel. Error en .wm-err[data-err].
    function wifiDegradeHtml(w, mac) {
        var c = ((w && w.clients) || []).filter(function (x) { return x.mac === mac; })[0];
        var cur = ((w && w.degrade) || []).filter(function (x) { return x.mac === mac; })[0] || {};
        var opts = DEGRADE_MINUTES.map(function (m) {
            return '<option value="' + m + '"' + (m === 30 ? ' selected' : '') + '>' + (m < 60 ? m + ' min' : m / 60 + ' h') + '</option>';
        }).join('');
        function num(name, label, val, max, step) {
            return '<label class="wm-field">' + label + '<input name="' + name + '" type="number" min="0" max="' + max + '" step="' + (step || 1) +
                '" inputmode="decimal" value="' + (val || 0) + '"></label>';
        }
        return '<div class="wm-title">Degradar el WiFi</div>' +
            '<div class="wm-sub" data-mac="' + escapeHtml(mac) + '">' + escapeHtml((c && c.board) || mac) + (c && c.board ? ' · ' + escapeHtml(mac) : '') + '</div>' +
            '<div class="wm-grid2">' +
                num('delay_ms', 'Latencia (ms)', cur.delay_ms, 5000) + num('jitter_ms', 'Jitter (ms)', cur.jitter_ms, 5000) +
                num('loss_pct', 'Pérdida (%)', cur.loss_pct, 50, 0.1) + num('rate_kbit', 'Ancho de banda (kbit/s)', cur.rate_kbit, 1000000) +
            '</div>' +
            '<label class="wm-field">Durante<select name="for_min">' + opts + '</select></label>' +
            '<div class="wm-err" data-err></div>' +
            '<div class="wm-acts"><button type="button" data-cancel="1">Cancelar</button>' +
                '<button type="button" class="wm-go" data-apply="1">Aplicar</button></div>' +
            '<div class="wm-note">Latencia y pérdida valen por sentido: 50 ms de latencia son unos 100 ms de ida y vuelta. ' +
                'Solo se degrada a esta placa; vence sola y apagar el WiFi la quita.</div>';
    }

    // Lo que se va a mandar, o el error a mostrar (los mismos límites que el server).
    function wifiDegradeCheck(v) {
        var d = +v.delay_ms || 0, j = +v.jitter_ms || 0, l = +v.loss_pct || 0, r = +v.rate_kbit || 0;
        if (!(d >= 0 && d <= 5000) || !(j >= 0 && j <= 5000)) return 'Latencia y jitter entre 0 y 5000 ms';
        if (!(l >= 0 && l <= 50)) return 'La pérdida va de 0 a 50 %';
        if (r !== 0 && !(r >= 8 && r <= 1000000)) return 'El ancho de banda es 0 (sin tope) o desde 8 kbit/s';
        if (!(d || j || l || r)) return 'No hay nada que degradar: poné latencia, jitter, pérdida o ancho de banda';
        return null;
    }

    // Menú del chip. Apagada: duración + Prender. Prendida: placas conectadas, Extender y Apagar.
    // Los botones llevan data-act (on/off) y data-hours; la duración elegida, data-pick; "Configurar", data-cfg.
    // Sin configurar (o mode 'config'): el formulario.
    function wifiMenuHtml(w, hours, nowMs, mode, mac) {
        if (!w || !w.available) return '';
        if (w.configured === false || mode === 'config') return wifiConfigHtml(w);
        if (mode === 'degrade' && w.on && mac) return wifiDegradeHtml(w, mac);
        hours = hours || 8;
        var sub = [w.ssid, w.channel ? 'canal ' + w.channel : ''].filter(Boolean).join(' · ');
        var html = '<div class="wm-title">WiFi del banco</div>';
        if (w.on) {
            html += '<div class="wm-sub">' + escapeHtml(sub + ' · prendida' + (w.by ? ' por ' + w.by : '') +
                                                       (w.until ? ' · se apaga a las ' + hhmm(w.until) : '')) + '</div>';
            var cl = w.clients || [];
            html += cl.length ? '<div class="wm-clients">' + cl.map(function (c) {
                return '<span>' + escapeHtml(c.board || c.mac) + '</span><span>' + escapeHtml(c.ip || '–') + '</span><span>' +
                       (c.signal_dbm !== null && c.signal_dbm !== undefined ? c.signal_dbm + ' dBm' : '') + '</span>' +
                       '<button type="button" class="wm-mini" data-degrade="' + escapeHtml(c.mac) + '" title="Degradar el WiFi de esta placa">Degradar</button>';
            }).join('') + '</div>' : '<div class="wm-empty">Ninguna placa conectada todavía.</div>';
            var dg = w.degrade || [];
            if (dg.length) {
                html += '<div class="wm-label">Degradadas</div><div class="wm-degraded">' + dg.map(function (r) {
                    return '<span>' + escapeHtml(r.board || r.mac) + '</span><span>' + escapeHtml(wifiRuleText(r)) +
                           (r.until ? ' · hasta ' + hhmm(r.until) : '') + '</span>' +
                           '<button type="button" class="wm-mini" data-undegrade="' + escapeHtml(r.mac) + '">Quitar</button>';
                }).join('') + '</div>';
            }
            if (w.degrade_warning) html += '<div class="wm-err">' + escapeHtml(w.degrade_warning) + '</div>';
            html += '<div class="wm-acts"><button type="button" data-act="on" data-hours="8">Extender 8 h</button>' +
                    '<button type="button" class="wm-off" data-act="off"><i class="ti ti-wifi-off" aria-hidden="true"></i>Apagar</button></div>';
        } else {
            html += '<div class="wm-sub">' + escapeHtml(sub + ' · apagada') + '</div>' +
                '<div class="wm-label">Prendida por</div><div class="wm-hours">' + WIFI_HOURS.map(function (h) {
                    return '<button type="button" data-pick="' + h + '"' + (h === hours ? ' class="on" aria-pressed="true"' : ' aria-pressed="false"') + '>' + h + ' h</button>';
                }).join('') + '</div>' +
                '<button type="button" class="wm-go" data-act="on" data-hours="' + hours + '"><i class="ti ti-wifi" aria-hidden="true"></i>Prender ' +
                    wifiUntilText(hours, nowMs) + '</button>' +
                '<div class="wm-note">Las placas en modo dual pasan del celular al WiFi.</div>';
        }
        if (w.error) html += '<div class="wm-err">' + escapeHtml(w.error) + '</div>';
        html += '<button type="button" class="wm-link" data-cfg="1"><i class="ti ti-settings" aria-hidden="true"></i>Configurar la red</button>';
        return html;
    }

    function benchChips(h) {
        if (!h) return [];
        var out = [];
        if (h.temp_c != null) out.push({icon: 'temperature', value: String(h.temp_c).replace('.', ',') + ' °C', label: 'temperatura',
                                        level: h.temp_c >= 80 ? 'bad' : h.temp_c >= 70 ? 'warn' : ''});
        if (h.ram) out.push({icon: 'cpu', value: h.ram.used_pct + ' %', label: 'RAM de ' + (h.ram.total_mb >= 1024 ? Math.round(h.ram.total_mb / 1024) + ' GB' : h.ram.total_mb + ' MB'),
                             level: h.ram.used_pct >= 90 ? 'bad' : h.ram.used_pct >= 80 ? 'warn' : ''});
        if (h.disk) out.push({icon: 'database', value: h.disk.used_pct + ' %', label: 'disco',
                              level: h.disk.used_pct >= 95 ? 'bad' : h.disk.used_pct >= 85 ? 'warn' : ''});
        if (h.load) out.push({icon: 'activity', value: String(h.load['1m']).replace('.', ','), label: 'carga',
                              level: h.load['1m'] >= h.load.cpus ? 'warn' : ''});
        if (h.uptime_s != null) out.push({icon: 'clock', value: fmtDur(h.uptime_s), label: 'encendida', level: ''});
        // Alimentación de la Pi (get_throttled): roja con undervoltage ahora, ámbar si hubo desde que prendió.
        if (h.power) {
            var p = h.power;
            out.push({icon: 'bolt', label: 'alimentación',
                      value: p.undervoltage_now ? 'baja ahora' : p.undervoltage_since_boot ? 'hubo baja' : 'OK',
                      level: p.undervoltage_now ? 'bad' : p.undervoltage_since_boot ? 'warn' : ''});
        }
        return out;
    }

    // "2 h 13 min" para el chip de la card (antes era un número grande aparte).
    function uptimeText(parts) { return parts ? parts.join(' ').replace(/(\d) (\D)/g, '$1\u00a0$2') : null; }

    // ── Propiedades en la card: specs, etiquetas y estado ────────────────

    // Rol de cada categoría en la card: qué es la placa (spec: chip, conectividad), para qué está (tag: uso)
    // y cómo está (estado). Una categoría que el server agregue después va como tag.
    var PROP_ROLE = {chip: 'spec', conectividad: 'spec', uso: 'tag', estado: 'estado'};
    var CAT_ICON = {chip: 'cpu', conectividad: 'access-point', uso: 'tag', estado: 'flag'};
    var VALUE_ICON = {wifi: 'wifi', lte: 'antenna-bars-5', ble: 'bluetooth', 'nb-iot': 'antenna', ethernet: 'network',
                      lora: 'radio', zigbee: 'affiliate', thread: 'affiliate'};

    function propIcon(cat, value, warn) {
        if (cat === 'estado' && warn) return 'alert-triangle';
        if (cat === 'conectividad' && VALUE_ICON[value]) return VALUE_ICON[value];
        return CAT_ICON[cat] || 'point';
    }

    // Las propiedades de una placa por rol: {spec, tag, estado}, cada una con los campos de propChips
    // más role e icon. El orden es el del catálogo (categorías y valores: todas las cards iguales).
    function cardProps(props, catalog) {
        var out = {spec: [], tag: [], estado: []};
        var chips = propChips(props, catalog);
        function rank(p) {
            var f = findValue(catalog, p.cat, p.value);
            var i = f.cat ? (f.cat.values || []).indexOf(f.value) : -1;
            return i < 0 ? 1e6 : i;
        }
        chips = chips.map(function (p, i) { return [p, i]; }).sort(function (a, b) {
            return a[0].cat === b[0].cat ? (rank(a[0]) - rank(b[0])) || (a[1] - b[1]) : a[1] - b[1];
        }).map(function (x) { return x[0]; });
        chips.forEach(function (p) {
            var role = PROP_ROLE[p.cat] || 'tag';
            p.role = role;
            p.icon = propIcon(p.cat, p.value, p.warn);
            out[role].push(p);
        });
        return out;
    }

    function cardPropHtml(p) {
        var cls = 'prop-chip pc-' + p.role + (p.cat === 'chip' ? ' pc-chip' : '') + (p.warn ? ' prop-warn' : '') +
                  (p.unknown ? ' prop-unknown' : '');
        return '<span class="' + cls + '" data-filter="' + escapeHtml(p.filter) + '" title="' +
               escapeHtml(p.text + (p.unknown ? ' (fuera del catálogo)' : '') + '\n' + p.title + '\nClick: filtrar por ' + p.filter) + '">' +
               '<i class="ti ti-' + p.icon + '" aria-hidden="true"></i>' + escapeHtml(p.label) + '</span>';
    }

    /*
     * Nota y propiedades de la card (solo placas con MAC). Una fila: el estado que excluye (no tocar / roto,
     * rojo lleno) primero, las specs (cuadradas: chip invertido, conectividad con su ícono) y después las
     * etiquetas (uso, redondas violetas) y el estado común (redondo ámbar). Sin separador: al partirse la
     * fila quedaba colgando; la forma ya distingue specs de etiquetas. Debajo, la nota destacada. Sin nada: en el master no se dibuja
     * nada; en el bench (edit), los botones para agregar ("+ chip, conectividad…", "Nota").
     * edit: botones data-act="props|note" y el host .meta-editor para EBMeta.
     */
    function boardMetaHtml(d, catalog, edit, now) {
        if (!d.mac) return '';
        var n = noteInfo(d, now);
        var cp = cardProps(d.props, catalog);
        var hard = cp.estado.filter(function (p) { return p.warn; });
        var soft = cp.estado.filter(function (p) { return !p.warn; });
        var tags = cp.tag.concat(soft);
        var any = cp.spec.length + tags.length + hard.length;
        if (!n && !any && !edit) return '';
        var row = '';
        if (any || edit) {
            row = '<div class="prop-row">' + hard.map(cardPropHtml).join('') + cp.spec.map(cardPropHtml).join('') +
                tags.map(cardPropHtml).join('') +
                (edit ? (any ? '<button class="meta-btn icon" data-act="props" title="Editar las propiedades" aria-label="Editar las propiedades"><i class="ti ti-adjustments-horizontal"></i></button>'
                             : '<button class="meta-btn" data-act="props" title="Propiedades: chip, conectividad, uso, estado"><i class="ti ti-plus"></i>chip, conectividad…</button>') +
                        (n ? '' : '<button class="meta-btn" data-act="note" title="Agregar una nota"><i class="ti ti-note"></i>Nota</button>') : '') +
                '</div>';
        }
        return '<div class="card-meta">' + row +
            (n ? '<div class="card-note" title="' + escapeHtml(n.title) + '"><span class="note-icon">✎</span><span class="note-body">' + noteHtml(d, now) + '</span>' +
                 (edit ? '<button class="note-edit" data-act="note" title="Editar la nota" aria-label="Editar la nota"><i class="ti ti-pencil"></i></button>' : '') + '</div>' : '') +
            (edit ? '<div class="meta-editor"></div>' : '') +
        '</div>';
    }

    // Etiqueta del bench de la card (bench-master): nombre y ubicación, aparte del modelo y el tty.
    function benchTagHtml(bench, location, online) {
        return '<span class="bench-tag' + (online === false ? ' off' : '') + '" title="Bench ' + escapeHtml(bench) +
               (location ? ' · ' + escapeHtml(location) : '') + (online === false ? ' (sin respuesta)' : '') + '">' +
               '<i class="ti ti-' + (online === false ? 'server-off' : 'server-2') + '" aria-hidden="true"></i><b>' + escapeHtml(bench) + '</b>' +
               (location ? '<span class="loc"><i class="ti ti-map-pin" aria-hidden="true"></i>' + escapeHtml(location) + '</span>' : '') +
               '</span>';
    }

    // ── Usuarios: un muñequito por usuario ──────────────────────────────────
    // Ícono y color fijos que salen del nombre del dueño, para reconocer de un vistazo de quién es cada placa.
    // "alejo/ota-pr123" (usuario/agente) o "alejo-ota" (la convención <usuario>-<tarea> de los agentes de hoy):
    // dueño "alejo", agente el resto. Un agente lleva el muñequito de su dueño con un robot encima.
    var AVATAR_ICONS = ['cat', 'dog', 'fish', 'butterfly', 'pig', 'deer', 'spider', 'bug', 'ghost', 'alien', 'rocket',
                        'planet', 'flame', 'cactus', 'mushroom', 'feather', 'snowflake', 'anchor', 'crown', 'cherry',
                        'pizza', 'coffee'];
    var AVATAR_COLORS = 8;
    // Los que se pueden elegir en el perfil (bench-master /perfil): los del automático y algunos más de Tabler 3.19.
    // Copia en master/profile.py AVATAR_CHOICES (el master valida contra esa; tests/test_master_profile.py compara).
    var AVATAR_CHOICES = AVATAR_ICONS.concat(['paw', 'bone', 'horse', 'carrot', 'apple', 'lemon', 'ice-cream', 'leaf',
        'plant', 'sun', 'moon', 'star', 'heart', 'rainbow', 'mountain', 'music', 'bike', 'plane', 'sailboat', 'ufo',
        'atom', 'diamond', 'umbrella', 'campfire', 'snowman', 'chess-knight', 'puzzle', 'dice']);

    function fnv1a(s) {
        var h = 0x811c9dc5;
        for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
        return h >>> 0;
    }

    // Usuarios del bench (GET api/users, F1): con ellos el dueño es lo de antes de '/' (juan-pablo es un usuario,
    // no el agente "pablo" de juan) y users.json puede fijar el avatar ({icon, color}) para evitar choques.
    var knownUsers = null;
    function setKnownUsers(users) { knownUsers = users && typeof users === 'object' ? users : null; }

    // override (el editor del perfil, antes de guardar): {icon, color} en vez del de users.json; null = el automático
    // (el del hash, aunque users.json fije otro); sin override, el de users.json si hay.
    function userAvatar(name, override) {
        var s = String(name || '').trim();
        if (!s) return null;
        var i = s.indexOf('/');
        if (i < 0 && !knownUsers) i = s.indexOf('-');
        var owner = (i > 0 ? s.slice(0, i) : s).toLowerCase(), agent = i > 0 ? s.slice(i + 1) : '';
        var h = fnv1a(owner);
        var fixed = override === null ? {} : override && typeof override === 'object' ? override
                  : (knownUsers && knownUsers[owner] && knownUsers[owner].avatar) || {};
        var icon = typeof fixed.icon === 'string' && /^[a-z0-9-]+$/.test(fixed.icon) ? fixed.icon
                 : AVATAR_ICONS[h % AVATAR_ICONS.length];
        var color = fixed.color >= 0 && fixed.color < AVATAR_COLORS ? fixed.color
                  : Math.floor(h / AVATAR_ICONS.length) % AVATAR_COLORS;
        return {owner: owner, agent: agent, icon: icon, color: color,
                title: agent ? 'Agente ' + agent + ' de ' + owner : owner};
    }

    function avatarHtml(name, override) {
        var a = userAvatar(name, override);
        if (!a) return '';
        return '<span class="uav uav-c' + a.color + (a.agent ? ' agent' : '') + '" title="' + escapeHtml(a.title) + '">' +
               '<i class="ti ti-' + a.icon + '" aria-hidden="true"></i>' +
               (a.agent ? '<i class="ti ti-robot uav-bot" aria-hidden="true"></i>' : '') + '</span>';
    }

    // El nombre para mostrar de un usuario (users.json `name`), o null.
    function userDisplayName(user) {
        var owner = String(user || '').split('/')[0].toLowerCase();
        var u = knownUsers && knownUsers[owner];
        return u && typeof u.name === 'string' && u.name ? u.name : null;
    }

    /*
     * Grilla para elegir el avatar (perfil del master y Ajustes → Usuarios para un admin): los íconos de
     * AVATAR_CHOICES en el color elegido (botones data-icon) y los 8 colores con el ícono elegido (data-color). sel:
     * {icon, color} (el elegido, o el automático para marcarlo).
     */
    function avatarPickerHtml(sel) {
        sel = sel || {};
        return '<div class="av-icons" role="listbox" aria-label="Ícono">' + AVATAR_CHOICES.map(function (ic) {
            var on = ic === sel.icon;
            return '<button type="button" class="av-pick uav uav-c' + (sel.color >= 0 ? sel.color : 0) + (on ? ' on' : '') + '" data-icon="' + ic +
                   '" role="option" aria-selected="' + on + '" title="' + ic + '"><i class="ti ti-' + ic + '" aria-hidden="true"></i></button>';
        }).join('') + '</div><div class="av-colors" role="listbox" aria-label="Color">' + [0, 1, 2, 3, 4, 5, 6, 7].map(function (c) {
            var on = c === sel.color;
            return '<button type="button" class="av-pick uav uav-c' + c + (on ? ' on' : '') + '" data-color="' + c + '" role="option" aria-selected="' + on +
                   '" title="Color ' + (c + 1) + '"><i class="ti ti-' + escapeHtml(sel.icon || 'circle') + '" aria-hidden="true"></i></button>';
        }).join('') + '</div>';
    }

    // ── Preferencias del usuario (bench-master /perfil): lo siguen entre equipos ──
    // Se guardan en el master por usuario (GET/PATCH /api/me prefs; master/profile.py valida lo mismo) y en
    // localStorage como cache (y como única fuente sin usuario). theme '' = el del sistema.
    var PREF_DEFAULTS = {theme: '', view: 'cards', range: 24, group: '',
                         notify: {on: false, panic: true, boot_loop: true, tests: true, silent: true, down: true, mine: false}};
    var PREF_ALLOWED = {theme: ['', 'light', 'dark'], view: ['cards', 'table', 'heat'], range: [24, 168],
                        group: ['', 'bench', 'location', 'estado', 'uso', 'chip', 'conectividad']};
    var NOTIFY_PREFS = [['panic', 'Panics'], ['boot_loop', 'Boot loops'], ['tests', 'Tests que fallan'], ['silent', 'Placas sin log'],
                        ['down', 'Benches caídos'], ['mine', 'Solo mis placas']];

    // `patch` sobre `base` (los defaults si no hay); lo que no vale se ignora (localStorage viejo, otra versión).
    function prefsMerge(base, patch) {
        var out = JSON.parse(JSON.stringify(base || PREF_DEFAULTS));
        out.notify = Object.assign({}, PREF_DEFAULTS.notify, out.notify || {});
        Object.keys(patch || {}).forEach(function (k) {
            var v = patch[k];
            if (PREF_ALLOWED[k]) { if (PREF_ALLOWED[k].indexOf(v) >= 0) out[k] = v; }
            else if (k === 'notify' && v && typeof v === 'object') {
                Object.keys(v).forEach(function (nk) {
                    if ((nk === 'on' || NOTIFY_PREFS.some(function (x) { return x[0] === nk; })) && typeof v[nk] === 'boolean') out.notify[nk] = v[nk];
                });
            }
        });
        return out;
    }

    // Lo que hay en localStorage (las claves de siempre) como prefs parciales. get(clave) → texto ('' si no hay).
    function prefsFromLocal(get) {
        var p = {}, n = get('eb.notifyTypes');
        if (get('eb.theme')) p.theme = get('eb.theme');
        if (get('eb.view')) p.view = get('eb.view');
        if (get('eb.range')) p.range = +get('eb.range');
        if (get('eb.group.master')) p.group = get('eb.group.master');
        p.notify = {on: get('eb.notify') === '1'};
        try { if (n) Object.assign(p.notify, JSON.parse(n)); } catch (e) { /* roto: los defaults */ }
        return p;
    }

    // Las prefs como [clave, valor] de localStorage ('' = borrarla).
    function prefsLocalPairs(p) {
        var types = {};
        NOTIFY_PREFS.forEach(function (x) { types[x[0]] = p.notify[x[0]]; });
        return [['eb.theme', p.theme], ['eb.view', p.view === 'cards' ? '' : p.view], ['eb.range', String(p.range)],
                ['eb.group.master', p.group], ['eb.notify', p.notify.on ? '1' : '0'], ['eb.notifyTypes', JSON.stringify(types)]];
    }

    /*
     * ¿Avisar esta alerta (EB.masterAlerts) con estas prefs? Por tipo (flash nunca: es normal); "solo mis placas":
     * las de placas con lock mío o de mis agentes (devices: las de /api/devices; me: el usuario). Un bench caído no es
     * de nadie: lo decide su propio interruptor.
     */
    var ALERT_PREF = {panic: 'panic', boot_loop: 'boot_loop', tests: 'tests', silent: 'silent', down: 'down'};
    function alertWanted(a, notify, me, devices) {
        notify = Object.assign({}, PREF_DEFAULTS.notify, notify || {});
        var k = ALERT_PREF[a && a.type];
        if (!k || !notify[k]) return false;
        if (!notify.mine || a.type === 'down') return true;
        var d = (devices || []).filter(function (x) { return x.bench === a.bench && x.tty_name === a.tty; })[0];
        var holder = d && d.lock_user;
        return !!(me && holder && ['self', 'owner', 'agent'].indexOf(principalRelation(me, holder)) >= 0);
    }

    // Último flash para la card: "✓ hace 2 h · alejo" (contesta "¿la puedo pisar?" sin abrir el monitor).
    function flashInfo(d, now) {
        if (!d || !d.last_flash_ts) return null;
        var ok = d.last_flash_ok === true ? true : d.last_flash_ok === false ? false : null;
        return {ok: ok, mark: ok === true ? '✓' : ok === false ? '✗' : '', user: d.last_flash_user || '',
                when: relTime(d.last_flash_ts, now) || d.last_flash_ts.slice(0, 16).replace('T', ' '),
                title: 'Último flash: ' + d.last_flash_ts.replace('T', ' ').slice(0, 19) +
                       (d.last_flash_user ? ' por ' + d.last_flash_user : '') + (ok === false ? ' (falló)' : '')};
    }

    function shellArg(s) { return /^[\w.@:+\/-]+$/.test(s) ? s : "'" + String(s).replace(/'/g, "'\\''") + "'"; }

    // Qué ofrece el botón de copiar de una card: el nombre (<dev>@<bench>), el comando del CLI y la config
    // de deploy.py. bench: nombre del bench (en el bench mismo, el de /api/version); host: para deploy.py.
    function copyOptions(d, bench, host) {
        var name = d.device_key || d.mac || d.tty_name;
        var addr = bench ? name + '@' + bench : name;
        return [
            {id: 'name', label: 'Nombre (' + addr + ')', text: addr},
            {id: 'flash', label: 'Comando espbench flash', text: 'espbench flash ' + shellArg(addr) + ' --verify'},
            {id: 'deploy', label: 'Config de deploy.py', text: JSON.stringify({name: name, host: host || 'auto', token: '',
                                                                                lock_user: '', lock_token: ''}, null, 2)}
        ];
    }

    // Placas que un update o un reinicio de sesiones interrumpiría: [{name, why}].
    function busyBoards(devices, nowMs) {
        var out = [];
        (devices || []).forEach(function (d) {
            var why = [];
            if (d.state === 'flashing' || d.state === 'erasing') why.push(d.state === 'flashing' ? 'flasheando' : 'borrando');
            if (d.test && d.test.status === 'running') why.push('tests corriendo');
            var l = lockInfo(d, nowMs);
            if (l) why.push((l.reservation ? 'reservada por ' : 'lock del flash de ') + l.user);
            if (why.length) out.push({name: d.device_key || d.tty_name, why: why.join(', ')});
        });
        return out;
    }

    // Reset o bootloader con una corrida de tests en curso: el texto del confirm (null = no preguntar).
    function resetConfirmText(d, action) {
        if (!d || !d.test || d.test.status !== 'running') return null;
        var t = d.test;
        return action + ' corta la corrida de tests en curso (' + (t.done || 0) + '/' + (t.total || 0) +
               (t.user ? ', de ' + t.user : '') + '). ¿Seguir?';
    }

    // Botón de reserva del monitor según el lock y el par recordado: Reservar (libre), Renovar (mía) o null
    // (de otro: se libera o se fuerza, no se reserva encima).
    // Qué soy yo (me: principal logueado, "alejo" o "alejo/ota") respecto del dueño de un lock: las reglas del
    // server (locks.relation, spec bench-v3 §4.3). self/owner/agent pueden escribir, renovar y liberar.
    function principalRelation(me, holder) {
        if (!me || !holder) return 'other';
        if (me === holder) return 'self';
        var mo = me.split('/')[0], ho = holder.split('/')[0];
        if (mo !== ho) return 'other';
        if (me === mo) return 'owner';
        if (holder === ho) return 'agent';
        return 'sibling';
    }

    function reserveAction(lock, pairUser) {
        if (!lock) return {label: 'Reservar', renew: false};
        if (['self', 'owner', 'agent'].indexOf(principalRelation(pairUser, lock.user)) >= 0) {
            return {label: 'Renovar', renew: true};
        }
        return null;
    }

    // ── Usuarios (F1, spec bench-v3 §4.9) ─────────────────────────────────

    // Authorization de un pedido: con login (eb.auth), `Bearer usuario:clave`; si no, el token de la API (legado).
    function authHeader(auth, token) {
        if (auth && auth.user && auth.key) return 'Bearer ' + auth.user + ':' + auth.key;
        return token ? 'Bearer ' + token : null;
    }

    // Lo que dice /api/version (del bench, o de bench-master) sobre usuarios: si hay (login posible), si es
    // obligatorio (leer y el WebSocket piden usuario: mode required, o el master con algún bench así).
    function authMode(version) {
        var v = version || {};
        var users = !!(v.users || v.login);
        return {users: users, required: !!((v.users && v.users.mode === 'required') || v.login)};
    }

    function parseStoredAuth(text) {
        try {
            var a = JSON.parse(text || 'null');
            return a && typeof a.user === 'string' && typeof a.key === 'string' && a.user && a.key ? a : null;
        } catch (e) { return null; }
    }

    // Link permanente a un evento: abre el monitor con el visor en ese punto del log.
    // base: '' (mismo bench) o 'bench/<n>/' (desde bench-master).
    function eventHref(base, tty, ev) {
        if (!ev || !ev.cursor) return (base || '') + 'device.html?tty=' + encodeURIComponent(tty);
        return (base || '') + 'device.html?tty=' + encodeURIComponent(tty) + '&at=' + encodeURIComponent(ev.cursor) +
               (ev.type ? '&ev=' + encodeURIComponent(safeType(ev.type)) : '');
    }

    /*
     * Card de una placa. opts: {buckets, totals y acked (de /api/activity: lo de después del ACK, que decide
     * el rojo de Panics y el botón, y cuántas horas quedaron antes, atenuadas), href (monitor), direct (link directo, bench-master),
     * bench (nombre, bench-master), location (del bench), benchTag (false: sin la etiqueta del bench, p. ej.
     * agrupando por bench), rename (bench: lápiz para renombrar), catalog (/api/properties: colorea los chips
     * y decide "no tocar"), meta (bench: botones para editar nota y propiedades, y ACK), edit (bench-master: link
     * para editarlas en el dashboard del bench), hours (de las barras: 24 o 168), now}.
     * Los botones llevan data-act="rename|copy|note|props|ack" para que la página les ponga el handler.
     */
    function boardCardHtml(d, opts) {
        opts = opts || {};
        var st = boardStatus(d, opts.now, opts.catalog);
        var title = d.device_key || d.tty_name;
        var meta = [d.hw_model, d.tty_name].filter(Boolean).join(' · ');
        // Los contadores son de las 24 h (el ACK no los limpia); lo rojo es solo lo posterior al ACK (opts.totals).
        var tot = opts.buckets ? activityTotals(opts.buckets) : null;
        var boots = tot ? tot.boot : Math.max(0, ((d.health || {}).boots || 1) - 1);
        var panics = tot ? tot.panic : (d.health || {}).panics || 0;
        var newPanics = opts.totals ? opts.totals.panic : panics;
        var silent = silentFor(d, opts.now) !== null;
        var lock = lockInfo(d, opts.now);
        var live = d.state === 'monitoring' && d.status === 'RUNNING' && d.bench_online !== false;
        var up = uptimeText(uptimeParts(d, opts.now));
        var ackTitle = d.ack_at ? 'ACK de ' + (d.ack_by || '?') + ', ' + relTime(d.ack_at, opts.now) +
                                  (d.ack_note ? ' — "' + d.ack_note + '"' : '') +
                                  (opts.totals ? ': ' + newPanics + (newPanics === 1 ? ' panic' : ' panics') + ' después' : '') : '';
        var h = d.health || {};
        // ACK: en el bench (meta), con un server que lo soporta ('ack_at' en el device) y algo para dar por visto.
        var canAck = opts.meta && d.mac && 'ack_at' in d &&
                     (newPanics > 0 || panicActive(h, d.acked) || resetActive(h, d.acked));
        var fwTitle = [d.fw_project ? 'Proyecto ' + d.fw_project : '', d.fw_idf ? 'ESP-IDF ' + d.fw_idf : ''].filter(Boolean).join(', ');
        var fl = flashInfo(d, opts.now);
        // 7 días = 168 barras de 1 h no entran: de a 4 h (42 barras)
        var span = opts.buckets ? opts.buckets.length : 0;
        var bars = opts.buckets ? aggregateBuckets(opts.buckets, span > 48 ? 4 : 1) : null;
        return '<article class="board st-' + st.cls + (d.bench_online === false ? ' bench-off' : '') + '" data-tty="' + escapeHtml(d.tty_name) + '"' + (opts.bench ? ' data-bench="' + escapeHtml(opts.bench) + '"' : '') + '>' +
            (opts.bench && opts.benchTag !== false ? '<div class="b-ctx">' + benchTagHtml(opts.bench, opts.location, d.bench_online) + '</div>' : '') +
            '<div class="bh"><div class="bh-name"><div class="name">' + escapeHtml(title) +
                (opts.rename && d.mac ? ' <button class="icon-btn" data-act="rename" aria-label="Renombrar"><i class="ti ti-pencil"></i></button>' : '') +
                '</div><div class="meta">' + escapeHtml(meta) + '</div></div>' +
                '<span class="status ' + st.cls + '">' + escapeHtml(st.text) + '</span></div>' +
            boardMetaHtml(d, opts.catalog, opts.meta, opts.now) +
            '<div class="facts">' +
                // De quién es (con su muñequito) primero: es lo que se busca al elegir una placa
                (lock ? '<span class="fact lock" title="' + escapeHtml(lock.title + '\nClick: ver todas las placas de ' + lock.user) + '">' + avatarHtml(lock.user) + '<i class="ti ti-lock"></i>' + escapeHtml(lock.user) +
                        (lock.reservation ? ' · ' + escapeHtml(lock.text.replace('vence en ', '')) : '') + '</span>' : '') +
                (live && up ? '<span class="fact" title="Encendida desde el último arranque"><i class="ti ti-clock" aria-label="Encendida"></i><b>' + escapeHtml(up) + '</b></span>' : '') +
                '<span class="fact' + (silent ? ' warn' : '') + '">' + (silent ? '<i class="ti ti-volume-off"></i>' : (live ? '<span class="live"></span>' : '')) +
                    'Último log <b>' + escapeHtml(agoText(d.last_log_epoch, opts.now)) + '</b></span>' +
                // Reinicios y panics solo si hubo (en 0 no dicen nada y le quitan lugar al resto)
                (boots ? '<span class="fact">Reinicios <b>' + boots + '</b></span>' : '') +
                (panics || newPanics ? '<span class="fact' + (newPanics ? ' bad' : '') + '"' + (ackTitle ? ' title="' + escapeHtml(ackTitle) + '"' : '') + '>Panics <b>' + panics + '</b></span>' : '') +
                // Qué pasó, según el último ACK: mientras haya panics en la ventana que explicar
                (d.ack_note && (panics || newPanics) ? '<span class="fact ack-note" title="' + escapeHtml(ackTitle) + '"><i class="ti ti-checks" aria-hidden="true"></i>' +
                                                       '<span>' + escapeHtml(d.ack_note) + '</span></span>' : '') +
                (canAck ? '<button class="fact fact-btn" data-act="ack" title="ACK: dar por vistos los panics hasta ahora (los contadores siguen)">' +
                          '<i class="ti ti-checks" aria-hidden="true"></i>ACK</button>' : '') +
            '</div>' +
            testBlockHtml(d, opts.now) +
            (bars ? '<div class="bars" aria-label="Actividad, últimas ' + escapeHtml(hoursText(span)) + '">' + activityBarsHtml(bars, opts.acked) + '</div>' +
                    '<div class="baxis"><span>hace ' + escapeHtml(hoursText(span)) + '</span><span>ahora</span></div>' : '') +
            '<div class="bf"><span class="fw"' + (fwTitle ? ' title="' + escapeHtml(fwTitle) + '"' : '') + '><span>Firmware <b>' + escapeHtml(d.fw_version || '—') + '</b></span>' +
                    (fl ? '<small class="flash-info' + (fl.ok === false ? ' bad' : '') + '" title="' + escapeHtml(fl.title) + '">' +
                          (fl.mark ? '<span class="' + (fl.ok ? 'ok-mark' : 'fail-mark') + '">' + fl.mark + '</span> ' : '') +
                          escapeHtml(fl.when) + (fl.user ? ' · ' + avatarHtml(fl.user) + escapeHtml(fl.user) : '') + '</small>' : '') + '</span>' +
                (opts.edit ? '<a class="icon-btn" href="' + escapeHtml(opts.edit) + '" title="Editar nota y propiedades en el dashboard del bench"><i class="ti ti-pencil"></i></a>' : '') +
                (opts.direct ? '<a class="icon-btn" href="' + escapeHtml(opts.direct) + '" title="Abrir directo en el bench"><i class="ti ti-external-link"></i></a>' : '') +
                '<button class="icon-btn" data-act="copy" title="Copiar el nombre, el comando de espbench o la config de deploy.py"><i class="ti ti-copy"></i></button>' +
                '<a class="btn" href="' + escapeHtml(opts.href || ('device.html?tty=' + encodeURIComponent(d.tty_name))) + '"><i class="ti ti-terminal-2"></i>Monitor</a>' +
            '</div>' +
        '</article>';
    }

    // ── Agrupar la grilla de placas ───────────────────────────────────────

    // Lo que ofrece el selector. bench-master (master: true) también agrupa por bench y por ubicación.
    var GROUP_PROPS = ['chip', 'conectividad', 'uso', 'estado'];
    function groupOptions(master) {
        var out = [['', 'Sin agrupar']];
        if (master) out.push(['bench', 'Bench'], ['location', 'Ubicación']);
        return out.concat(GROUP_PROPS.filter(function (c) { return PROP_CATEGORIES.indexOf(c) >= 0; })
                                     .map(function (c) { return [c, c.charAt(0).toUpperCase() + c.slice(1)]; }));
    }

    // La agrupación al cargar: la de la URL (?group=) gana a la recordada; una que no se ofrece = sin agrupar.
    function pickGroup(fromUrl, stored, master) {
        var ok = groupOptions(master).map(function (o) { return o[0]; });
        if (fromUrl !== null && fromUrl !== undefined && ok.indexOf(fromUrl) >= 0) return fromUrl;
        return ok.indexOf(stored) >= 0 ? stored : '';
    }

    // Libre: sana (En línea, no "no tocar") y sin lock; lo que `espbench pick` elegiría.
    function boardFree(d, catalog, nowMs) {
        return boardStatus(d, nowMs, catalog).cls === 'ok' && !lockInfo(d, nowMs);
    }
    function boardProblem(d, nowMs) {
        var c = boardStatus(d, nowMs).cls;
        return c === 'bad' || c === 'warn' || c === 'off';
    }

    var GROUP_EMPTY = {bench: 'Sin bench', location: 'Sin ubicación'};

    /*
     * Grupos para la grilla: [{key, label, empty, items, count, free, problems, benches, location}].
     * by: '' (un solo grupo, todo), 'bench' (d.bench), 'location' (d.bench_location, sin distinguir mayúsculas)
     * o una categoría de propiedades. Una placa con varios valores en una categoría multi (WiFi y LTE) va en
     * cada grupo: agrupar responde "¿qué placas tienen LTE?" y esa también tiene. Sin valor → "Sin <x>", al
     * final. Orden: el del catálogo para las propiedades (los valores fuera del catálogo después), alfabético
     * para bench y ubicación. benches: los benches del grupo; location: la de un grupo por bench.
     */
    function groupBoards(devices, by, catalog, nowMs) {
        devices = devices || [];
        var groups = {}, keys = [];
        function add(key, label, d) {
            var g = groups[key];
            if (!g) {
                g = groups[key] = {key: key, label: label, empty: key === '', items: [], count: 0, free: 0, problems: 0,
                                   benches: [], location: null};
                keys.push(key);
            }
            if (g.items.indexOf(d) >= 0) return;
            g.items.push(d);
            g.count++;
            if (boardFree(d, catalog, nowMs)) g.free++;
            if (boardProblem(d, nowMs)) g.problems++;
            if (d.bench && g.benches.indexOf(d.bench) < 0) g.benches.push(d.bench);
            if (!g.location && d.bench_location) g.location = d.bench_location;
        }
        if (!by) {
            devices.forEach(function (d) { add('*', '', d); });
            return keys.length ? [groups['*']] : [];
        }
        var cat = (catalog || []).filter(function (c) { return c.id === by; })[0];
        devices.forEach(function (d) {
            var vals;
            if (by === 'bench') vals = d.bench ? [[d.bench, d.bench]] : [];
            else if (by === 'location') {
                var loc = String(d.bench_location || '').trim();
                vals = loc ? [[loc.toLowerCase(), loc]] : [];
            } else {
                vals = propValues((d.props || {})[by]).map(function (v) {
                    var f = cat ? (cat.values || []).filter(function (x) { return x.id === v; })[0] : null;
                    return [v, f && f.label ? f.label : v];
                });
            }
            if (!vals.length) add('', GROUP_EMPTY[by] || 'Sin ' + by, d);
            vals.forEach(function (v) { add(v[0], v[1], d); });
        });
        var order = cat ? (cat.values || []).map(function (v) { return v.id; }) : [];
        keys.sort(function (a, b) {
            if (a === '' || b === '') return a === '' ? 1 : -1;
            var ia = order.indexOf(a), ib = order.indexOf(b);
            if (ia >= 0 || ib >= 0) return (ia < 0 ? 1e9 : ia) - (ib < 0 ? 1e9 : ib);
            return groups[a].label.toLowerCase().localeCompare(groups[b].label.toLowerCase());
        });
        return keys.map(function (k) { return groups[k]; });
    }

    // Encabezado de un grupo (ocupa toda la fila de la grilla): ícono, nombre, cantidad, libres y con problemas.
    function groupHeaderHtml(g, by) {
        var icon = by === 'bench' ? 'server-2' : by === 'location' ? 'map-pin' :
                   g.empty ? 'circle-dashed' : propIcon(by, g.key, false);
        var sub = by === 'bench' ? g.location : by === 'location' ? g.benches.join(', ') : '';
        return '<div class="group-h' + (g.empty ? ' empty' : '') + '" data-group="' + escapeHtml(g.key) + '">' +
            '<span class="gh-ic"><i class="ti ti-' + icon + '" aria-hidden="true"></i></span>' +
            '<h3>' + escapeHtml(g.label) + '</h3>' +
            (sub ? '<span class="gh-sub">' + (by === 'bench' ? '<i class="ti ti-map-pin" aria-hidden="true"></i>' : '') + escapeHtml(sub) + '</span>' : '') +
            '<span class="gh-stat">' + g.count + (g.count === 1 ? ' placa' : ' placas') + '</span>' +
            (g.free ? '<span class="gh-stat ok">' + g.free + (g.free === 1 ? ' libre' : ' libres') + '</span>' : '') +
            (g.problems ? '<span class="gh-stat bad">' + g.problems + ' con problemas</span>' : '') +
        '</div>';
    }

    // ── Ubicación del bench (/api/version location; PATCH api/bench = override manual) ──

    var LOCATION_MAX = 60;

    // Para mostrar: {label, source: auto|manual, stale, icon, title} o null. loc: el objeto del server
    // (geo.location()), o un texto suelto (benches 0.41/0.42: manual).
    function locationView(loc, now) {
        if (typeof loc === 'string') loc = {label: loc, source: 'manual'};
        if (!loc || !loc.label) return null;
        var manual = loc.source === 'manual';
        var when = loc.ts ? relTime(loc.ts, now) : null;
        var detail = [loc.city, loc.region, loc.country].filter(Boolean).join(', ');
        return {label: loc.label, source: manual ? 'manual' : 'auto', stale: !!loc.stale,
                icon: manual ? 'map-pin' : 'current-location',
                title: manual ? 'Ubicación fijada a mano (pisa la automática)' :
                       'Ubicación automática por la IP pública' + (detail && detail !== loc.label ? ': ' + detail : '') +
                       (loc.tz ? ' (' + loc.tz + ')' : '') +
                       (loc.stale ? '. No se pudo actualizar' + (when ? ': es de ' + when : '') : (when ? ', ' + when : ''))};
    }

    // La regla de benchinfo.set_location: hasta 60 caracteres, sin control ni formato Unicode (Cf).
    function locationCheck(text) {
        var t = String(text == null ? '' : text).trim();
        if (t.length > LOCATION_MAX) return {ok: false, text: t, error: 'más de ' + LOCATION_MAX + ' caracteres'};
        if (/[\u0000-\u001f\u007f-\u009f]/.test(t) || /\p{Cf}/u.test(t)) {
            return {ok: false, text: t, error: 'sin saltos de línea, tabs ni caracteres invisibles'};
        }
        return {ok: true, text: t, error: null};
    }

    // ── Dashboard v3 (spec bench-v3 §7.2): KPIs, matriz de disponibilidad, mapa de calor y tabla ──
    // Todo recibe ctx = {catalog, act, now}: catalog es el catálogo (o una función d → el de su bench, en
    // bench-master), act(d) la actividad de la placa ({buckets, totals, acked} de /api/activity) y now en ms.

    function ctxCatalog(ctx, d) {
        var c = ctx && ctx.catalog;
        return typeof c === 'function' ? c(d) : c || null;
    }
    function ctxAct(ctx, d) { return (ctx && ctx.act && ctx.act(d)) || null; }
    function boardName(d) { return d.device_key || d.tty_name || d.mac || ''; }

    // KPIs (reemplazan las pestañas). Cada uno filtra la grilla (kpiMatch); en la URL como ?kpi=.
    // online: sin problemas (lo que no está en "con problemas"); down: las placas de benches que no responden.
    var KPIS = [
        {id: 'online', label: 'En línea', icon: 'activity'},
        {id: 'free', label: 'Libres', icon: 'circle-check'},
        {id: 'reserved', label: 'Reservadas', icon: 'lock'},
        {id: 'problems', label: 'Con problemas', icon: 'alert-triangle'},
        {id: 'avoid', label: 'No tocar / rotas', icon: 'hand-stop'},
        {id: 'down', label: 'Benches caídos', icon: 'server-off'}
    ];

    function kpiMatch(d, id, ctx) {
        var now = ctx && ctx.now;
        switch (id) {
            case 'online': return !boardProblem(d, now);
            case 'free': return boardFree(d, ctxCatalog(ctx, d), now);
            case 'reserved': var l = lockInfo(d, now); return !!(l && l.reservation);
            case 'problems': return boardProblem(d, now);
            case 'avoid': return boardStatus(d, now, ctxCatalog(ctx, d)).cls === 'avoid';
            case 'down': return d.bench_online === false;
            default: return true;
        }
    }

    // Un ?kpi= que no existe es "todas".
    function pickKpi(v) { return KPIS.some(function (k) { return k.id === v; }) ? v : ''; }

    /*
     * Los números de la franja. benches: la lista de bench-master (sin ella, en la Pi, no hay "benches caídos").
     * → {total, online, free, reserved, problems, avoid, down (placas de benches caídos), benches, benchesDown}
     */
    function boardKpis(devices, ctx, benches) {
        var out = {total: (devices || []).length, benches: benches ? benches.length : null,
                   benchesDown: benches ? benches.filter(function (b) { return !b.online; }).length : null};
        KPIS.forEach(function (k) {
            out[k.id] = (devices || []).filter(function (d) { return kpiMatch(d, k.id, ctx); }).length;
        });
        return out;
    }

    /*
     * La franja de KPIs: botones data-kpi (el activo con .on; click otra vez = todas). opts: {benches: mostrar
     * benches caídos (bench-master), tv: sin botones}. "No tocar" solo si hay alguna (o está elegido).
     */
    function kpiStripHtml(k, active, opts) {
        opts = opts || {};
        var tiles = [
            {id: 'online', value: k.online + '<small>/' + k.total + '</small>', level: k.total && k.online < k.total ? '' : 'ok',
             title: k.online + ' de ' + k.total + ' placas sin problemas'},
            {id: 'free', value: String(k.free), level: k.total && !k.free ? 'warn' : 'ok', title: 'Sanas y sin reserva ni lock: lo que elegiría pick'},
            {id: 'reserved', value: String(k.reserved), level: '', title: 'Con una reserva vigente'},
            {id: 'problems', value: String(k.problems), level: k.problems ? 'bad' : '', title: 'Panic, boot loop, sin log, reset anormal, caídas u offline'}
        ];
        if (k.avoid || active === 'avoid') tiles.push({id: 'avoid', value: String(k.avoid), level: '', title: 'Estado no tocar o roto: pick no las elige'});
        if (opts.benches && k.benches !== null) {
            tiles.push({id: 'down', value: k.benchesDown + '<small>/' + k.benches + '</small>', level: k.benchesDown ? 'bad' : '',
                        title: k.benchesDown ? k.down + ' placas en benches que no responden' : 'Todos los benches responden'});
        }
        var tag = opts.tv ? 'div' : 'button';
        return tiles.map(function (t) {
            var kp = KPIS.filter(function (x) { return x.id === t.id; })[0];
            return '<' + tag + ' class="kpi' + (t.level ? ' ' + t.level : '') + (t.id === active ? ' on' : '') + '"' +
                   (opts.tv ? '' : ' data-kpi="' + t.id + '" aria-pressed="' + (t.id === active) + '"') +
                   ' title="' + escapeHtml(t.title + (opts.tv ? '' : t.id === active ? '\nClick: sacar el filtro' : '\nClick: filtrar')) + '"><span class="kpi-l"><i class="ti ti-' + kp.icon + '" aria-hidden="true"></i>' +
                   escapeHtml(kp.label) + (opts.tv ? '' : '<i class="ti ti-' + (t.id === active ? 'filter-off' : 'filter') + ' kpi-f" aria-hidden="true"></i>') +
                   '</span><b>' + t.value + '</b></' + tag + '>';
        }).join('');
    }

    // ── Matriz de disponibilidad chip × conectividad (bench-master) ──

    // Valores de una categoría en una placa; sin ninguno, [''] ("Sin chip").
    function cellValues(d, cat) {
        var v = propValues((d.props || {})[cat]);
        return v.length ? v : [''];
    }

    function matrixAxis(cat, catalog, seen, empty) {
        var c = (catalog || []).filter(function (x) { return x.id === cat; })[0];
        var order = c ? (c.values || []).map(function (v) { return [v.id, v.label || v.id]; }) : [];
        var ids = order.map(function (o) { return o[0]; });
        Object.keys(seen).sort().forEach(function (id) { if (id && ids.indexOf(id) < 0) order.push([id, id]); });
        if (seen['']) order.push(['', empty]);
        return order.filter(function (o) { return seen[o[0]]; }).map(function (o) { return {id: o[0], label: o[1]}; });
    }

    /*
     * Libres / total por chip (filas) y conectividad (columnas). Una placa con varios valores en una categoría
     * multi (WiFi y LTE) cuenta en cada celda, como groupBoards. Libre = boardFree (el criterio de pick), con el
     * catálogo del bench de la placa. Orden: el del catálogo (ctx.order, o ctx.catalog si no es una función; en el
     * master, la unión de los catálogos);
     * las sin valor al final. → {rows, cols, cells: {chip: {conn: {free, total}}}}
     */
    function availabilityMatrix(devices, ctx) {
        var cells = {}, rowSeen = {}, colSeen = {};
        (devices || []).forEach(function (d) {
            var free = boardFree(d, ctxCatalog(ctx, d), ctx && ctx.now);
            cellValues(d, 'chip').forEach(function (r) {
                cellValues(d, 'conectividad').forEach(function (c) {
                    rowSeen[r] = colSeen[c] = true;
                    var row = cells[r] = cells[r] || {};
                    var cell = row[c] = row[c] || {free: 0, total: 0};
                    cell.total++;
                    if (free) cell.free++;
                });
            });
        });
        var cat = ctx && (ctx.order || (typeof ctx.catalog !== 'function' ? ctx.catalog : null));
        return {rows: matrixAxis('chip', cat, rowSeen, 'Sin chip'), cols: matrixAxis('conectividad', cat, colSeen, 'Sin conectividad'),
                cells: cells};
    }

    // Color de una celda: rojo sin libres, ámbar si quedan menos de la mitad, verde si no.
    function matrixLevel(free, total) {
        if (!total) return '';
        if (!free) return 'bad';
        return free * 2 < total ? 'warn' : 'ok';
    }

    // La celda elegida (?cell=chip|conectividad; '' = sin valor). '' o null: sin filtro.
    function matrixMatch(d, cell) {
        if (!cell) return true;
        var i = cell.indexOf('|');
        if (i < 0) return true;
        return cellValues(d, 'chip').indexOf(cell.slice(0, i)) >= 0 && cellValues(d, 'conectividad').indexOf(cell.slice(i + 1)) >= 0;
    }

    function matrixCellLabel(m, cell) {
        var i = (cell || '').indexOf('|');
        if (i < 0) return '';
        var r = m.rows.filter(function (x) { return x.id === cell.slice(0, i); })[0];
        var c = m.cols.filter(function (x) { return x.id === cell.slice(i + 1); })[0];
        return (r ? r.label : cell.slice(0, i) || 'Sin chip') + ' × ' + (c ? c.label : cell.slice(i + 1) || 'Sin conectividad');
    }

    // La matriz como tabla: cada celda con placas es un botón data-cell="chip|conn" (libres/total).
    function matrixHtml(m, active) {
        if (!m.rows.length) return '';
        return '<table class="matrix"><thead><tr><th></th>' + m.cols.map(function (c) {
            return '<th scope="col">' + (c.id ? '<i class="ti ti-' + propIcon('conectividad', c.id) + '" aria-hidden="true"></i>' : '') + escapeHtml(c.label) + '</th>';
        }).join('') + '</tr></thead><tbody>' + m.rows.map(function (r) {
            return '<tr><th scope="row">' + escapeHtml(r.label) + '</th>' + m.cols.map(function (c) {
                var x = (m.cells[r.id] || {})[c.id];
                if (!x) return '<td></td>';
                var key = r.id + '|' + c.id;
                return '<td><button class="mx ' + matrixLevel(x.free, x.total) + (key === active ? ' on' : '') + '" data-cell="' + escapeHtml(key) + '" title="' +
                       escapeHtml(r.label + ' × ' + c.label + ': ' + x.free + (x.free === 1 ? ' libre' : ' libres') + ' de ' + x.total +
                                   (key === active ? '\nClick: sacar el filtro' : '\nClick: ver solo estas')) + '"><b>' + x.free + '</b>/' + x.total + '</button></td>';
            }).join('') + '</tr>';
        }).join('') + '</tbody></table>';
    }

    // ── Mapa de calor: una fila por placa, una columna por hora (por 4 h en 7 d) ──

    // El peor evento de un bucket: panic/boot loop > reinicio > tests que fallaron > flash > tests.
    function heatKind(b) {
        if (!b) return '';
        if (b.panic || b.boot_loop) return 'panic';
        if (b.boot) return 'boot';
        if (b.test_fail) return 'tfail';
        if (b.flash) return 'flash';
        if (b.test || b.test_boot || b.test_panic) return 'test';
        return '';
    }
    var STATUS_WEIGHT = {bad: 300, warn: 200, off: 100};

    /*
     * Filas del mapa de calor, ordenadas por problemas: primero el estado (bad, warn, off), después cuántos
     * panics/boot loops y reinicios sin ACK hay en el rango. Sana = sin problema de estado y sin panic ni boot
     * loop después del ACK: van aparte (colapsadas). → {rows: [{d, status, cells: [{kind, title, acked, resv}],
     * score}], healthy: [...], hours}
     */
    function heatRows(devices, ctx) {
        var now = ctx && ctx.now, hours = 0;
        var all = (devices || []).map(function (d) {
            var a = ctxAct(ctx, d) || {};
            var raw = a.buckets || [];
            var bs = aggregateBuckets(raw, raw.length > 48 ? 4 : 1) || [];
            var span = bucketHours(bs);
            if (span > hours) hours = span;
            var bad = 0, boots = 0;
            var cells = bs.map(function (b, i) {
                var inf = bucketInfo(b, i, span, a.acked);
                if (!inf.before) {
                    bad += (b.panic || 0) + (b.boot_loop ? 1 : 0);
                    boots += b.boot || 0;
                }
                return {kind: heatKind(b), title: inf.title, acked: inf.before, resv: !!b.reserve};
            });
            var st = boardStatus(d, now, ctxCatalog(ctx, d));
            var score = (STATUS_WEIGHT[st.cls] || 0) + bad * 10 + boots;
            return {d: d, status: st, cells: cells, score: score, healthy: !STATUS_WEIGHT[st.cls] && !bad};
        });
        var byName = function (x, y) { return boardName(x.d).localeCompare(boardName(y.d)) || String(x.d.bench || '').localeCompare(String(y.d.bench || '')); };
        return {rows: all.filter(function (r) { return !r.healthy; }).sort(function (x, y) { return y.score - x.score || byName(x, y); }),
                healthy: all.filter(function (r) { return r.healthy; }).sort(byName), hours: hours};
    }

    /*
     * El mapa de calor. opts: {href(d) (el monitor; la fila es un link), bench (mostrar el bench, bench-master),
     * expanded (las sanas también; si no, una fila "+N sanas" con data-act="heat-expand"), tv (sin links)}.
     */
    function heatmapHtml(h, opts) {
        opts = opts || {};
        function row(r) {
            var d = r.d, tag = opts.tv || !opts.href ? 'div' : 'a';
            return '<' + tag + ' class="hrow' + (r.healthy ? ' sana' : '') + '"' + (tag === 'a' ? ' href="' + escapeHtml(opts.href(d)) + '"' : '') +
                   (tag === 'a' ? ' aria-label="Abrir el monitor de ' + escapeHtml(boardName(d)) + '"' : '') +
                   ' data-tty="' + escapeHtml(d.tty_name) + '"' + (d.bench ? ' data-bench="' + escapeHtml(d.bench) + '"' : '') + '>' +
                   '<span class="hname" title="' + escapeHtml([boardName(d), d.bench, d.tty_name].filter(Boolean).join(' · ')) + '"><b>' + escapeHtml(boardName(d)) + '</b>' +
                   (opts.bench && d.bench ? '<small>' + escapeHtml(d.bench) + '</small>' : '') + '</span>' +
                   '<span class="status ' + r.status.cls + '">' + escapeHtml(r.status.text) + '</span>' +
                   '<span class="hcells">' + (r.cells.length ? r.cells.map(function (c) {
                       return '<i class="' + (c.kind + (c.resv ? ' resv' : '') + (c.acked ? ' acked' : '')).trim() + '" title="' + escapeHtml(c.title) + '"></i>';
                   }).join('') : '<em>sin actividad</em>') + '</span>' +
                   (tag === 'a' ? '<span class="hgo" title="Abrir el monitor"><i class="ti ti-chevron-right" aria-hidden="true"></i></span>' : '<span></span>') +
                   '</' + tag + '>';
        }
        var html = '<div class="heat-axis"><span></span><span></span><span class="hcells"><small>hace ' + escapeHtml(hoursText(h.hours || 24)) +
                   '</small><small>ahora</small></span><span></span></div>' + h.rows.map(row).join('');
        if (!h.rows.length && h.healthy.length && !opts.expanded && !opts.tv) html += '<div class="heat-ok">Ninguna con problemas en el rango.</div>';
        if (h.healthy.length) {
            html += opts.expanded || !h.rows.length && opts.tv ? h.healthy.map(row).join('')
                  : '<' + (opts.tv ? 'div' : 'button') + ' class="heat-more"' + (opts.tv ? '' : ' data-act="heat-expand"') + '>+' + h.healthy.length +
                    (h.healthy.length === 1 ? ' sana' : ' sanas') + '</' + (opts.tv ? 'div' : 'button') + '>';
        }
        if (opts.expanded && h.healthy.length && !opts.tv) html += '<button class="heat-more" data-act="heat-collapse">Ocultar las sanas</button>';
        return '<div class="heat' + (opts.tv ? ' tv' : '') + '">' + html + '</div>';
    }

    // ── Tabla: una fila por placa, columnas ordenables ──

    var TABLE_COLS = [
        {id: 'status', label: 'Estado'}, {id: 'name', label: 'Placa'}, {id: 'bench', label: 'Bench', master: true},
        {id: 'chip', label: 'Chip'}, {id: 'fw', label: 'Firmware'}, {id: 'flash', label: 'Último flash', dir: 'desc'},
        {id: 'lock', label: 'Lock'}, {id: 'uptime', label: 'Encendida', dir: 'desc'}, {id: 'panics', label: 'Panics', dir: 'desc'}
    ];
    // Estado de peor a mejor (orden ascendente = lo que hay que mirar primero).
    var STATUS_RANK = {bad: 0, warn: 1, off: 2, flash: 3, test: 4, avoid: 5, ok: 6};

    function uptimeSeconds(d, now) {
        var r = d && d.health && d.health.last_reset, t = r && parseLocal(r.ts);
        if (!t || d.state !== 'monitoring') return null;
        return Math.max(0, ((now === undefined ? Date.now() : now) - t.getTime()) / 1000);
    }

    function boardPanics(d, ctx) {
        var a = ctxAct(ctx, d);
        if (a && a.buckets) return activityTotals(a.buckets).panic;
        return (d.health && d.health.panics) || 0;
    }

    function chipLabel(d, ctx) {
        var cat = (ctxCatalog(ctx, d) || []).filter(function (c) { return c.id === 'chip'; })[0];
        return propValues((d.props || {}).chip).map(function (v) {
            var f = cat ? (cat.values || []).filter(function (x) { return x.id === v; })[0] : null;
            return f && f.label ? f.label : v;
        }).join(', ');
    }

    // Valor de una columna para ordenar (null = vacío: va al final en los dos sentidos).
    function tableValue(d, col, ctx) {
        var now = ctx && ctx.now;
        switch (col) {
            case 'status': return STATUS_RANK[boardStatus(d, now, ctxCatalog(ctx, d)).cls];
            case 'name': return boardName(d).toLowerCase();
            case 'bench': return d.bench ? String(d.bench).toLowerCase() : null;
            case 'chip': return chipLabel(d, ctx).toLowerCase() || null;
            case 'fw': return [d.fw_project, d.fw_version].filter(Boolean).join(' ').toLowerCase() || null;
            case 'flash': var f = d.last_flash_ts && parseLocal(d.last_flash_ts); return f ? f.getTime() : null;
            case 'lock': var l = lockInfo(d, now); return l ? l.user.toLowerCase() : null;
            case 'uptime': return uptimeSeconds(d, now);
            case 'panics': return boardPanics(d, ctx);
            default: return null;
        }
    }

    // Columna y sentido: ?sort no válido → estado ascendente (lo peor arriba).
    function pickSort(col, dir) {
        return {col: TABLE_COLS.some(function (c) { return c.id === col; }) ? col : 'status', dir: dir === 'desc' ? 'desc' : 'asc'};
    }

    // Click en un encabezado: la misma columna invierte el sentido; otra arranca en el suyo (los números que
    // importan —panics, último flash, encendida— de mayor a menor).
    function sortToggle(sort, col) {
        if (sort && sort.col === col) return {col: col, dir: sort.dir === 'asc' ? 'desc' : 'asc'};
        var c = TABLE_COLS.filter(function (x) { return x.id === col; })[0];
        return pickSort(col, c && c.dir);
    }

    // Ordena (copia): por la columna, vacíos al final, empate por nombre y bench.
    function sortBoards(devices, col, dir, ctx) {
        var sign = dir === 'desc' ? -1 : 1;
        return (devices || []).map(function (d) { return {d: d, v: tableValue(d, col, ctx)}; }).sort(function (a, b) {
            var an = a.v === null || a.v === undefined, bn = b.v === null || b.v === undefined;
            if (an !== bn) return an ? 1 : -1;
            if (!an && a.v !== b.v) return (typeof a.v === 'number' ? a.v - b.v : String(a.v).localeCompare(String(b.v))) * sign;
            return boardName(a.d).localeCompare(boardName(b.d)) || String(a.d.bench || '').localeCompare(String(b.d.bench || ''));
        }).map(function (x) { return x.d; });
    }

    /*
     * La tabla. opts: {sort: {col, dir}, master (columna bench), href(d) (monitor), ctx}. Encabezados: botones
     * data-sort con aria-sort. Filas data-tty / data-bench; el nombre es el link al monitor.
     */
    function boardTableHtml(devices, opts) {
        opts = opts || {};
        var ctx = opts.ctx || {}, now = ctx.now, sort = opts.sort || pickSort();
        var cols = TABLE_COLS.filter(function (c) { return !c.master || opts.master; });
        return '<div class="btable-wrap"><table class="btable"><thead><tr>' + cols.map(function (c) {
            var on = sort.col === c.id;
            return '<th scope="col"' + (on ? ' aria-sort="' + (sort.dir === 'desc' ? 'descending' : 'ascending') + '"' : '') + '><button data-sort="' + c.id + '"' +
                   (on ? ' class="on"' : '') + '>' + escapeHtml(c.label) + (on ? '<i class="ti ti-chevron-' + (sort.dir === 'desc' ? 'down' : 'up') + '" aria-hidden="true"></i>' : '') +
                   '</button></th>';
        }).join('') + '</tr></thead><tbody>' + devices.map(function (d) {
            var st = boardStatus(d, now, ctxCatalog(ctx, d)), lock = lockInfo(d, now), fl = flashInfo(d, now);
            var up = uptimeText(uptimeParts(d, now)), pn = boardPanics(d, ctx);
            var href = opts.href ? opts.href(d) : 'device.html?tty=' + encodeURIComponent(d.tty_name);
            var cell = {
                status: '<span class="status ' + st.cls + '">' + escapeHtml(st.text) + '</span>',
                name: '<a class="mon-link" href="' + escapeHtml(href) + '" title="Abrir el monitor (log en vivo y consola)">' +
                      '<i class="ti ti-terminal-2" aria-hidden="true"></i><b>' + escapeHtml(boardName(d)) + '</b></a><small>' + escapeHtml(d.tty_name || '') + '</small>',
                bench: escapeHtml(d.bench || ''),
                chip: escapeHtml(chipLabel(d, ctx) || '—'),
                fw: '<span title="' + escapeHtml([d.fw_project, d.fw_idf ? 'ESP-IDF ' + d.fw_idf : ''].filter(Boolean).join(' · ')) + '">' + escapeHtml(d.fw_version || '—') + '</span>',
                flash: fl ? '<span title="' + escapeHtml(fl.title) + '">' + (fl.mark ? '<span class="' + (fl.ok ? 'ok-mark' : 'fail-mark') + '">' + fl.mark + '</span> ' : '') +
                            escapeHtml(fl.when) + (fl.user ? ' ' + avatarHtml(fl.user) : '') + '</span>' : '—',
                lock: lock ? '<span class="lock" title="' + escapeHtml(lock.title) + '">' + avatarHtml(lock.user) + escapeHtml(lock.user) + '</span>' : '',
                uptime: escapeHtml(up || '—'),
                panics: pn ? '<b class="fail-mark">' + pn + '</b>' : '<span class="dim">0</span>'
            };
            // La fila entera abre el monitor (data-href, lo maneja la página); el nombre es el link visible
            return '<tr data-tty="' + escapeHtml(d.tty_name) + '"' + (d.bench ? ' data-bench="' + escapeHtml(d.bench) + '"' : '') +
                   ' data-href="' + escapeHtml(href) + '" class="st-' + st.cls + '">' +
                   cols.map(function (c) { return '<td class="c-' + c.id + '">' + cell[c.id] + '</td>'; }).join('') + '</tr>';
        }).join('') + '</tbody></table></div>';
    }

    // Vistas de la grilla: ?view= gana a la recordada (eb.view).
    var VIEWS = [['cards', 'Cards', 'layout-grid'], ['table', 'Tabla', 'table'], ['heat', 'Calor', 'grid-dots']];
    function pickView(fromUrl, stored) {
        var ok = VIEWS.map(function (v) { return v[0]; });
        if (ok.indexOf(fromUrl) >= 0) return fromUrl;
        return ok.indexOf(stored) >= 0 ? stored : 'cards';
    }

    // ── Monitor (device.html): a dónde vuelve y la nota y propiedades en el header ──

    /*
     * A dónde vuelve "← Placas" del monitor. Abierto por el proxy de bench-master
     * (/bench/<n>/device.html), al master (`/`); si no, al home del bench (el directorio de la página).
     * Si la página anterior (referrer, mismo origen) es ese home, se vuelve a esa URL: conserva su
     * ?q= y ?group=. Por el master, si se vino del dashboard del bench por el proxy (/bench/<n>/), a ese.
     * → {home, href, master: nombre del bench si es por el master, o null}. `home` es a donde filtran los chips.
     */
    function monitorNav(pathname, referrer, origin) {
        var app = /^(.*?)\/benches\/([^/]+)\/([^/]+)$/.exec(pathname || '');
        if (app) return appMonitorNav(app, pathname, referrer, origin);
        var m = /^(.*?)\/bench\/([^/]+)\/device\.html$/.exec(pathname || '');
        var home = m ? m[1] + '/' : basePath(pathname || '/');
        var out = {home: home, href: home, master: null};
        if (m) { try { out.master = decodeURIComponent(m[2]); } catch (e) { out.master = m[2]; } }
        var r = null;
        try { r = referrer ? new URL(referrer) : null; } catch (e) { r = null; }
        var benchHome = basePath(pathname || '/');
        var homes = [home, home + 'index.html'].concat(m ? [benchHome, benchHome + 'index.html'] : []);
        if (r && r.origin === origin && homes.indexOf(r.pathname) >= 0) out.href = r.pathname + r.search;
        return out;
    }

    // El monitor adentro de la app del master (/benches/<n>/<tty>, D14): vuelve a donde estabas (la página
    // anterior de la app, con su ?q=/?group=/?tab=); si no se sabe, a Placas. Los chips filtran en Placas.
    function appMonitorNav(m, pathname, referrer, origin) {
        var bench = m[2];
        try { bench = decodeURIComponent(bench); } catch (e) { /* tal cual */ }
        var home = m[1] + '/';
        var out = {home: home, href: home, master: bench, app: true};
        var r = null;
        try { r = referrer ? new URL(referrer) : null; } catch (e) { r = null; }
        if (r && r.origin === origin && r.pathname !== pathname && r.pathname.indexOf(m[1] + '/') === 0 &&
            r.pathname.indexOf(m[1] + '/bench/') !== 0) out.href = r.pathname + r.search;
        return out;
    }

    // Home filtrada por una propiedad (click en un chip del monitor): el master o el bench, según nav.
    function navFilterHref(nav, filter) {
        return nav.home + '?q=' + encodeURIComponent(filter);
    }

    /*
     * ¿El bench guarda nota y propiedades? false si /api/properties dio 404 (catalogStatus) o si
     * el device no trae `props` ni `note` (un server anterior); null si todavía no se sabe.
     */
    function metaSupported(d, catalogStatus, version) {
        var f = hasFeature(version, 'props');
        if (f !== null) return f;
        if (catalogStatus === 404) return false;
        if (d && d.mac && !('props' in d) && !('note' in d)) return false;
        return catalogStatus ? true : null;
    }

    var META_OFF_TITLE = 'Este bench no soporta notas ni propiedades: actualizalo';

    /*
     * ¿El bench soporta `feature`? Lo dice /api/version `features` (D13: una sola UI, servida por el
     * master, contra benches de versiones distintas). true / false, o null si el bench no manda
     * `features` (anterior a D13) o todavía no se sabe: ahí cada página sigue con lo de antes (el 404).
     */
    function hasFeature(version, feature) {
        var f = version && version.features;
        if (!Array.isArray(f)) return null;
        return f.indexOf(feature) >= 0;
    }

    // "0.61.1" ≥ "0.62.0"? Una versión que no es semver ("dev", una rama) cuenta como nueva.
    function versionAtLeast(v, min) {
        var a = /^(\d+)\.(\d+)\.(\d+)/.exec(String(v || '')), b = /^(\d+)\.(\d+)\.(\d+)/.exec(min);
        if (!a) return true;
        for (var i = 1; i <= 3; i++) if (+a[i] !== +b[i]) return +a[i] > +b[i];
        return true;
    }

    /*
     * ¿Un bench con usuarios anterior a la identidad por Tailscale (D15, 0.62.0)? No le acepta al master escribir por
     * una persona (On-Behalf) ni el users.json del master: ninguna clave del navegador sirve (la suya es otra lista).
     * Con `tailscale` en features, o 0.62 en adelante (D15 entró sin el feature), no. Sin usuarios (solo el token de la
     * API), tampoco: ahí la barra del token sigue sirviendo.
     */
    function preIdentityBench(version) {
        if (!version || !version.users) return false;
        if (hasFeature(version, 'tailscale')) return false;
        return !versionAtLeast(version.version, '0.62.0');
    }

    var UPGRADE_STEPS_URL = 'https://github.com/AlejoGm/espbench/blob/main/docs/PI_CHECKLIST.md' +
                            '#p9--identidad-por-tailscale-y-el-master-due%C3%B1o-de-usersjson-spec-bench-v3-d15-10';

    // El aviso en vez de la barra de clave cuando una escritura a un bench así vuelve 401/403 (o null si no es eso).
    function blockedWriteNotice(version) {
        if (!preIdentityBench(version)) return null;
        return {name: version.name || 'Este bench', version: version.version || '?',
                text: 'Este bench es anterior a la identidad por Tailscale: el master no puede escribirle. Actualizalo una vez ' +
                      'por ssh (sudo espbench-update --release) e importá el users.json del master.',
                href: UPGRADE_STEPS_URL};
    }

    // ── Forzar el update o la limpieza con placas en uso (admin) ──

    /*
     * ¿Puede forzar? Un admin (rol admin en api/whoami del bench —por el master, la persona—); sin usuarios en el bench,
     * el que tenga el token (whoami auth: token) o cualquiera si el bench no tiene ni token (todo abierto).
     */
    function canForceBench(w, version) {
        if (w && w.role === 'admin') return true;
        if (version && version.users) return false;
        if (w && w.auth === 'token') return true;
        return !!version && !version.auth;
    }

    // ¿El 409 es "bench ocupado" y se puede pasar con force? (no "ya hay un update corriendo": ese no se fuerza)
    function forceableBusy(status, body) {
        return status === 409 && errorCode(body) === 'busy' && /force/.test(errorText(body, status));
    }

    // Qué se muestra en el modal: el interruptor "Forzar" (solo un admin y si hay placas en uso o el bench dijo
    // ocupado), y el cuerpo del POST (con force: true solo si está prendido).
    function forceView(opts) {
        opts = opts || {};
        var busy = opts.busy || [];
        var offer = !!opts.admin && (busy.length > 0 || !!opts.busyError);
        return {offer: offer, on: offer && !!opts.checked,
                body: Object.assign({}, opts.body || {}, offer && opts.checked ? {force: true} : {}),
                confirm: offer && opts.checked ? 'Se cortan las sesiones de ' + (busy.length ? busy.map(function (x) {
                    return x.name + ' (' + x.why + ')';
                }).join(', ') : 'las placas en uso') + '. ¿Forzar igual?' : null};
    }

    // ── bench-master (app, D14): alertas y reservas, sin DOM ───────────────

    // Tipo de alerta → [clase, ícono, título]
    var ALERT_KINDS = {panic: ['bad', 'bolt', 'Panic en '], boot_loop: ['bad', 'repeat', 'Boot loop en '], flash: ['flash', 'upload', 'Flash en '],
                       silent: ['warn', 'volume-off', 'Sin log: '], down: ['bad', 'server-off', 'No responde: '],
                       tests: ['bad', 'flask', 'Tests fallaron en ']};

    /*
     * Alertas de bench-master: benches que no responden, panics, boot loops y flashes de `recent`
     * (/api/activity de cada bench: extra[bench].activity), placas sin log y corridas de tests con fallas.
     * opts.href(bench, tty, ev) arma el link al evento (ev puede faltar) y opts.benchHref(bench) el de un
     * bench caído. → [{id, type, who, sub, ts, href, bench, tty}], la más nueva primero.
     */
    function masterAlerts(benches, extra, devices, opts) {
        opts = opts || {};
        var href = opts.href || function () { return null; };
        var benchHref = opts.benchHref || function (b) { return b.url; };
        var out = [];
        (benches || []).forEach(function (b) {
            if (!b.online) out.push({id: 'down:' + b.name, type: 'down', who: b.name, sub: 'bench', ts: b.last_seen,
                                     href: benchHref(b), bench: b.name, tty: null});
            var act = (((extra || {})[b.name] || {}).activity || {}).devices || {};
            Object.keys(act).forEach(function (tty) {
                (act[tty].recent || []).forEach(function (ev) {
                    if (ev.type === 'boot_loop' && ev.detail && ev.detail.phase === 'end') return;
                    var det = ev.detail || {};
                    det = ev.type === 'panic' ? (det.reason || det.kind || '') : ev.type === 'flash' ? (det.user || '') : '';
                    out.push({id: b.name + ':' + tty + ':' + ev.ts + ':' + ev.type, type: ev.type, who: act[tty].key || tty,
                              sub: [b.name, det].filter(Boolean).join(', '), ts: ev.ts, href: href(b.name, tty, ev), bench: b.name, tty: tty});
                });
            });
        });
        (devices || []).forEach(function (d) {
            if (silentFor(d, opts.now) !== null) out.push({id: 'silent:' + d.bench + ':' + d.tty_name, type: 'silent', who: d.device_key || d.tty_name,
                                                           sub: d.bench, ts: isoLocal(d.last_log_epoch), href: href(d.bench, d.tty_name),
                                                           bench: d.bench, tty: d.tty_name});
            // Una corrida de tests terminada con fallas en las últimas 24 h (testView: después no se muestra)
            var tv = testView(d.test, opts.now);
            if (tv && tv.status === 'done' && tv.failed) out.push({id: 'tests:' + d.bench + ':' + d.tty_name + ':' + d.test.run_id, type: 'tests',
                                                                  who: d.device_key || d.tty_name, sub: [d.bench, tv.text].join(', '),
                                                                  ts: isoLocal(d.test.ended), href: href(d.bench, d.tty_name),
                                                                  bench: d.bench, tty: d.tty_name});
        });
        return out.filter(function (a) { return ALERT_KINDS[a.type]; })
                  .sort(function (a, b) { return (b.ts || '').localeCompare(a.ts || ''); });
    }

    /*
     * Reservas y locks agrupados por usuario (página Reservas del master): cada usuario con sus placas y
     * sus agentes anidados (`alejo/ota-pr123` y `alejo-ota` son agentes de alejo, como en userAvatar).
     * → [{owner, total, boards: [{d, lock}], agents: [{agent, holder, boards}]}]; usuarios y agentes en
     * orden alfabético, placas por nombre. Las sesiones con lease (F2) se suman después.
     */
    // sessions (F2): [{principal, status, bench, ...}] de GET api/sessions de cada bench: cada agente lleva las
    // suyas (`sessions`), y un agente con sesión y sin placas también aparece.
    function reservationsByUser(devices, now, sessions) {
        var users = {};
        var user = function (owner) { return users[owner] = users[owner] || {owner: owner, total: 0, boards: [], agents: {}}; };
        var agentOf = function (u, a, holder) {
            return u.agents[a] = u.agents[a] || {agent: a, holder: holder, boards: [], sessions: []};
        };
        (devices || []).forEach(function (d) {
            var lock = lockInfo(d, now);
            if (!lock) return;
            var a = userAvatar(lock.user);
            var u = user(a.owner);
            u.total++;
            if (!a.agent) { u.boards.push({d: d, lock: lock}); return; }
            agentOf(u, a.agent, lock.user).boards.push({d: d, lock: lock});
        });
        (sessions || []).forEach(function (s) {
            var p = String(s.principal || ''), i = p.indexOf('/');
            if (i <= 0) return;
            agentOf(user(p.slice(0, i)), p.slice(i + 1), p).sessions.push(s);
        });
        var byName = function (x, y) {
            var nx = x.d.device_key || x.d.tty_name || '', ny = y.d.device_key || y.d.tty_name || '';
            return nx.localeCompare(ny) || String(x.d.bench || '').localeCompare(String(y.d.bench || ''));
        };
        return Object.keys(users).sort().map(function (k) {
            var u = users[k];
            u.boards.sort(byName);
            u.agents = Object.keys(u.agents).sort().map(function (n) { u.agents[n].boards.sort(byName); return u.agents[n]; });
            return u;
        });
    }

    /*
     * Nota y propiedades en el header del monitor, compactas: los chips (mismo orden y roles que la
     * card), la nota resumida (texto completo en el tooltip; click: editarla) y los botones de editar.
     * Sin nada: un solo botón (+) que abre el menú. supported === false: un ícono deshabilitado.
     * Los botones llevan data-act="add|props|note" (la página abre el popover).
     */
    function monitorMetaHtml(d, catalog, supported, now) {
        if (!d || !d.mac) return '';
        if (supported === false) {
            return '<span class="meta-btn icon meta-off" role="img" title="' + META_OFF_TITLE + '" aria-label="' + META_OFF_TITLE + '">' +
                   '<i class="ti ti-tag-off" aria-hidden="true"></i></span>';
        }
        var n = noteInfo(d, now);
        var cp = cardProps(d.props, catalog);
        var hard = cp.estado.filter(function (p) { return p.warn; });
        var soft = cp.estado.filter(function (p) { return !p.warn; });
        var chips = hard.concat(cp.spec, cp.tag, soft);
        if (!n && !chips.length) {
            return '<button class="meta-btn icon" data-act="add" title="Agregar propiedades (chip, conectividad, uso, estado) o una nota" ' +
                   'aria-label="Agregar propiedades o una nota"><i class="ti ti-plus" aria-hidden="true"></i></button>';
        }
        return chips.map(cardPropHtml).join('') +
            (n ? '<button class="note-chip" data-act="note" title="' + escapeHtml(n.title + '\n(click: editar)') + '">' +
                 '<i class="ti ti-note" aria-hidden="true"></i><span class="note-chip-text">' + escapeHtml(n.text) + '</span></button>' : '') +
            '<button class="meta-btn icon" data-act="props" title="' + (chips.length ? 'Editar las propiedades' : 'Agregar propiedades') +
                '" aria-label="Propiedades"><i class="ti ti-adjustments-horizontal" aria-hidden="true"></i></button>' +
            (n ? '' : '<button class="meta-btn icon" data-act="note" title="Agregar una nota" aria-label="Agregar una nota">' +
                      '<i class="ti ti-note" aria-hidden="true"></i></button>');
    }

    // Gráfico de área (SVG) para una serie: curva suave, relleno, marcas en los índices de `marks`.
    function areaChartSvg(values, marks, w, h, opts) {
        opts = opts || {};
        var pad = opts.pad || 14, inset = opts.inset || 12;
        var max = Math.max(1, Math.max.apply(null, values.concat([0])) * 1.25);
        var n = values.length;
        var pts = values.map(function (v, i) {
            return [inset + (n > 1 ? i / (n - 1) : 0) * (w - 2 * inset), h - pad - v / max * (h - 2 * pad)];
        });
        var d = 'M' + pts[0][0].toFixed(1) + ',' + pts[0][1].toFixed(1);
        for (var i = 1; i < n; i++) {
            var p = pts[i - 1], c = pts[i], mx = ((p[0] + c[0]) / 2).toFixed(1);
            d += ' C' + mx + ',' + p[1].toFixed(1) + ' ' + mx + ',' + c[1].toFixed(1) + ' ' + c[0].toFixed(1) + ',' + c[1].toFixed(1);
        }
        var dots = (marks || []).map(function (i) {
            return '<circle class="mark" cx="' + pts[i][0].toFixed(1) + '" cy="' + pts[i][1].toFixed(1) + '" r="5"/>';
        }).join('');
        return {points: pts, svg: '<svg viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none" role="img">' +
            '<defs><linearGradient id="area-fill" x1="0" x2="0" y1="0" y2="1"><stop offset="0" class="area-stop-a"/><stop offset="1" class="area-stop-b"/></linearGradient></defs>' +
            '<path class="area" d="' + d + ' L' + pts[n - 1][0].toFixed(1) + ',' + h + ' L' + pts[0][0].toFixed(1) + ',' + h + ' Z"/>' +
            '<path class="line" d="' + d + '"/>' + dots + '</svg>'};
    }

    // Aviso del monitor cuando la lectura viene del archivo de bench-master (header X-Espbench-Source: archive): el
    // bench no contesta. `iso`: X-Espbench-Archived-At, el último pull bueno. `nowMs` para los tests.
    function archiveNotice(iso, nowMs) {
        var d = iso ? new Date(iso) : null;
        if (!d || isNaN(d.getTime())) return 'bench offline: historial respaldado';
        var hm = pad2(d.getHours()) + ':' + pad2(d.getMinutes());
        var now = new Date(nowMs === undefined ? Date.now() : nowMs);
        var sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() &&
                      d.getDate() === now.getDate();
        return 'bench offline: historial respaldado hasta ' +
               (sameDay ? 'las ' + hm : 'el ' + pad2(d.getDate()) + '/' + pad2(d.getMonth() + 1) + ' a las ' + hm);
    }

    return {
        archiveNotice: archiveNotice,
        fmtDur: fmtDur, secondsUntil: secondsUntil, expiresText: expiresText, lockInfo: lockInfo,
        forceConfirmText: forceConfirmText, searchMatch: searchMatch,
        propValues: propValues, PROP_CATEGORIES: PROP_CATEGORIES, avoided: avoided, avoidedBy: avoidedBy, noteInfo: noteInfo, noteHtml: noteHtml, noteCheck: noteCheck, NOTE_MAX: NOTE_MAX,
        mergeCatalogs: mergeCatalogs, propChips: propChips, propChipsHtml: propChipsHtml,
        propsSearchText: propsSearchText, propsEditModel: propsEditModel, propsPatch: propsPatch, propValueId: propValueId,
        EVENT_TYPES: EVENT_TYPES, EVENT_ORDER: EVENT_ORDER, eventDetail: eventDetail, eventView: eventView,
        eventCounts: eventCounts, eventContext: eventContext, cursorSession: cursorSession, parseCursor: parseCursor,
        safeType: safeType, mergeEvents: mergeEvents, backoffMs: backoffMs,
        sessionLabel: sessionLabel, sessionFile: sessionFile, expandRangeLine: expandRangeLine, findLine: findLine,
        cursorOffset: cursorOffset, cursorCmp: cursorCmp, cursorSegment: cursorSegment,
        lineMark: lineMark, tsMs: tsMs, EventMarks: EventMarks,
        logCategorizer: logCategorizer, logFilterPasses: logFilterPasses, logFilterSelection: logFilterSelection,
        logCatBarHtml: logCatBarHtml, compactCount: compactCount, LOG_LEVELS: LOG_LEVELS,
        wifiView: wifiView, wifiChipHtml: wifiChipHtml, wifiMenuHtml: wifiMenuHtml, wifiUntilText: wifiUntilText, WIFI_HOURS: WIFI_HOURS,
        wifiConfigHtml: wifiConfigHtml, wifiConfigCheck: wifiConfigCheck,
        wifiDegradeHtml: wifiDegradeHtml, wifiDegradeCheck: wifiDegradeCheck, wifiRuleText: wifiRuleText, DEGRADE_MINUTES: DEGRADE_MINUTES,
        errorText: errorText, errorCode: errorCode, withToken: withToken,
        escapeHtml: escapeHtml, parseLocal: parseLocal, relTime: relTime, fmtBytes: fmtBytes,
        isoLocal: isoLocal, sessionStart: sessionStart,
        healthBadges: healthBadges, healthLevel: healthLevel,
        splitPrefix: splitPrefix, stripAnsi: stripAnsi, lineClass: lineClass, isProblem: isProblem,
        ansiLineToHtml: ansiLineToHtml, overwrite: overwrite, LineBuffer: LineBuffer,
        cardState: cardState, stateBadgeHtml: stateBadgeHtml, fwRows: fwRows,
        lastFlashHtml: lastFlashHtml, summarize: summarize, basePath: basePath, wsUrl: wsUrl,
        SILENT_S: SILENT_S, silentFor: silentFor, boardStatus: boardStatus, monitorState: monitorState, uptimeParts: uptimeParts, uptimeText: uptimeText, agoText: agoText,
        activityTotals: activityTotals, activityBarsHtml: activityBarsHtml, benchChips: benchChips, boardCardHtml: boardCardHtml, boardMetaHtml: boardMetaHtml,
        aggregateBuckets: aggregateBuckets, hoursText: hoursText, userAvatar: userAvatar, avatarHtml: avatarHtml,
        flashInfo: flashInfo, copyOptions: copyOptions, busyBoards: busyBoards, resetConfirmText: resetConfirmText,
        reserveAction: reserveAction, eventHref: eventHref, principalRelation: principalRelation,
        sessionView: sessionView, handoffDefault: handoffDefault, expiringMine: expiringMine,
        noteLifeText: noteLifeText, noteLifeOptions: noteLifeOptions, noteLifeBody: noteLifeBody,
        handoffKeep: handoffKeep,
        accessView: accessView, accessPanelHtml: accessPanelHtml, keySaveInstructions: keySaveInstructions,
        usersAdminRows: usersAdminRows,
        setKnownUsers: setKnownUsers, AVATAR_CHOICES: AVATAR_CHOICES, AVATAR_ICONS: AVATAR_ICONS, avatarPickerHtml: avatarPickerHtml,
        userDisplayName: userDisplayName, PREF_DEFAULTS: PREF_DEFAULTS, NOTIFY_PREFS: NOTIFY_PREFS, prefsMerge: prefsMerge,
        prefsFromLocal: prefsFromLocal, prefsLocalPairs: prefsLocalPairs, alertWanted: alertWanted, authHeader: authHeader, authMode: authMode, parseStoredAuth: parseStoredAuth,
        cardProps: cardProps, propIcon: propIcon, benchTagHtml: benchTagHtml,
        groupOptions: groupOptions, pickGroup: pickGroup, groupBoards: groupBoards, groupHeaderHtml: groupHeaderHtml,
        boardFree: boardFree, locationCheck: locationCheck, locationView: locationView, LOCATION_MAX: LOCATION_MAX,
        monitorNav: monitorNav, navFilterHref: navFilterHref, metaSupported: metaSupported, hasFeature: hasFeature,
        versionAtLeast: versionAtLeast, preIdentityBench: preIdentityBench, blockedWriteNotice: blockedWriteNotice,
        UPGRADE_STEPS_URL: UPGRADE_STEPS_URL, canForceBench: canForceBench, forceableBusy: forceableBusy, forceView: forceView,
        ALERT_KINDS: ALERT_KINDS, masterAlerts: masterAlerts, reservationsByUser: reservationsByUser,
        KPIS: KPIS, kpiMatch: kpiMatch, pickKpi: pickKpi, boardKpis: boardKpis, kpiStripHtml: kpiStripHtml,
        availabilityMatrix: availabilityMatrix, matrixLevel: matrixLevel, matrixMatch: matrixMatch, matrixHtml: matrixHtml,
        matrixCellLabel: matrixCellLabel, heatKind: heatKind, heatRows: heatRows, heatmapHtml: heatmapHtml,
        TABLE_COLS: TABLE_COLS, tableValue: tableValue, pickSort: pickSort, sortToggle: sortToggle, sortBoards: sortBoards, boardTableHtml: boardTableHtml,
        VIEWS: VIEWS, pickView: pickView, bucketInfo: bucketInfo,
        monitorMetaHtml: monitorMetaHtml, META_OFF_TITLE: META_OFF_TITLE,
        areaChartSvg: areaChartSvg,
        TEST_RESULTS: TEST_RESULTS, TEST_FAILED: TEST_FAILED, testView: testView, testBarHtml: testBarHtml,
        testBlockHtml: testBlockHtml, testEventDetail: testEventDetail, caseLabel: caseLabel, fmtSecs: fmtSecs
    };
});
