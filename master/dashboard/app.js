/*
 * app.js — lo compartido por las páginas de la app de bench-master (window.EBApp): datos de todos los benches,
 * la grilla de placas (Placas y la pestaña Placas de un bench), alertas y notificaciones, escrituras a un bench
 * por el proxy. Arma DOM; la lógica sin DOM está en espbench.js (EB) y nav.js (EBNav).
 *
 * Datos: /api/benches y /api/devices del master (cada 5 s) y, de cada bench online por el proxy (cada 30 s),
 * api/version (features), salud, actividad, update, WiFi y el catálogo de propiedades.
 */
(function () {
    'use strict';
    var esc = EB.escapeHtml;
    var state = {benches: [], devices: [], extra: {}, catalog: null, loaded: false, extraLoaded: false};
    var listeners = [];

    // Rango de las barras: 24 h o 7 d (lo mismo que en el bench). Se recuerda.
    var RANGE_KEY = 'eb.range';
    var hours = 24;
    try { hours = localStorage.getItem(RANGE_KEY) === '168' ? 168 : 24; } catch (e) {}

    function getJson(url, opts) {
        return fetch(url, opts).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); });
    }
    function benchUrl(name, path) { return '/bench/' + encodeURIComponent(name) + '/' + (path || ''); }
    function emit() { listeners.forEach(function (fn) { try { fn(state); } catch (e) { console.error(e); } }); }

    // ── escrituras a un bench (por el proxy) ──
    // Con usuario (F1, auth.js): el mismo `Bearer usuario:clave` sirve en todos los benches (users.json es uno solo):
    // va solo (window.fetch lo agrega). Un bench que todavía no tiene users.json y sí token de la API contesta 401:
    // ahí va su token, si está guardado. Sin usuario, el token de la API de cada bench con la clave que usa auth.js
    // en su página (eb.apiToken:/bench/<n>/); en una página del master que no es de un bench, auth.js guarda el que
    // pide con la clave de la página: se pasa a la del bench, para que cada bench tenga el suyo.
    var PAGE_BASE = EB.basePath(location.pathname);
    var PAGE_KEY = 'eb.apiToken' + (PAGE_BASE === '/' ? '' : ':' + PAGE_BASE);
    function tokenKey(name) { return 'eb.apiToken:' + benchUrl(name); }
    function lsGet(k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } }
    function lsSet(k, v) { try { if (v) localStorage.setItem(k, v); else localStorage.removeItem(k); } catch (e) {} }

    function benchFetch(name, url, opts) {
        var key = tokenKey(name);
        if (EBAuth.user()) {
            return fetch(url, opts).then(function (r) {
                var t = lsGet(key);
                return r.status === 401 && t ? fetch(url, EB.withToken(opts, t)) : r;
            });
        }
        return EBAuth.fetch(url, EB.withToken(opts, lsGet(key))).then(function (r) {
            if (PAGE_KEY !== key) {
                var t = lsGet(PAGE_KEY);
                if (t) { lsSet(key, t); lsSet(PAGE_KEY, ''); }
            }
            return r;
        });
    }

    // D15: una escritura a un bench anterior a la identidad por Tailscale vuelve 401/403 y ninguna clave de la barra
    // sirve. auth.js pregunta acá (por la URL del pedido) antes de abrir la barra, y muestra el aviso de actualizarlo.
    if (window.EBAuth) EBAuth.blockedFor = function (url) {
        var m = /\/bench\/([^/]+)\//.exec(url || '');
        if (!m) return null;
        var v = extra(decodeURIComponent(m[1])).version;
        return v ? EB.blockedWriteNotice(v) : null;
    };

    // POST/PATCH con JSON → [ok, status, body]
    function benchSend(name, method, path, body) {
        return benchFetch(name, benchUrl(name, path), {method: method, headers: {'Content-Type': 'application/json'},
                                                       body: JSON.stringify(body || {})})
            .then(function (r) { return r.json().catch(function () { return null; }).then(function (d) { return [r.ok, r.status, d]; }); });
    }

    // Nota, propiedades y ACK de una placa de `name`, con el catálogo de ese bench.
    function metaFor(name) {
        return EBMeta.forBench(benchUrl(name), function (url, opts) { return benchFetch(name, url, opts); });
    }

    // ── datos ──

    function refresh() {
        return Promise.all([getJson('/api/benches'), getJson('/api/devices')]).then(function (res) {
            state.benches = res[0].benches;
            state.devices = res[1];
            state.loaded = true;
            emit();
        }).catch(function (e) { console.error(e); });
    }

    // Lo de cada bench online que el master no pollea. Con `features` (D13) no se pide lo que el bench no tiene;
    // un bench sin `features` (anterior) se pide igual y lo que da error queda sin dato, como antes.
    function loadExtra() {
        return Promise.all(state.benches.filter(function (b) { return b.online; }).map(function (b) {
            var e = state.extra[b.name] = state.extra[b.name] || {};
            var url = function (p) { return benchUrl(b.name, p); };
            return getJson(url('api/version')).then(function (v) { e.version = v; }, function () {}).then(function () {
                var has = function (f) { return EB.hasFeature(e.version, f) !== false; };
                return Promise.all([
                    has('health') ? getJson(url('api/bench/health')).then(function (x) { e.health = x; }, function () {}) : null,
                    has('activity') ? getJson(url('api/activity?hours=' + hours)).then(function (x) { e.activity = x; }, function () {}) : null,
                    has('update') ? getJson(url('api/update')).then(function (x) { e.update = x; }, function () {}) : null,
                    has('wifi') ? getJson(url('api/wifi')).then(function (x) { e.wifi = x; }, function () { delete e.wifi; }) : (delete e.wifi, null),
                    // F2: sesiones de agente (vivas o sin señal) de cada bench, para Reservas y los avisos al dueño
                    EB.hasFeature(e.version, 'sessions') ? getJson(url('api/sessions')).then(function (x) {
                        e.sessions = (x.sessions || []).map(function (s) { return Object.assign({bench: b.name}, s); });
                    }, function () { delete e.sessions; }) : (delete e.sessions, null),
                    // Un bench viejo no tiene /api/properties: sin catálogo propio (no suma a la unión).
                    has('props') ? fetch(url('api/properties')).then(function (r) {
                        e.catalogStatus = r.status;
                        return r.ok ? r.json().then(function (x) { e.catalog = x.categories || []; }) : (delete e.catalog);
                    }).catch(function () { delete e.catalog; }) : (e.catalogStatus = 404, delete e.catalog, null)
                ]);
            });
        })).then(function () {
            var cats = Object.keys(state.extra).sort().map(function (k) { return state.extra[k].catalog; }).filter(Boolean);
            state.catalog = cats.length ? EB.mergeCatalogs(cats) : null;   // null: chips sin colorear, no "fuera del catálogo"
            state.extraLoaded = true;
            emit();
        });
    }

    // Las placas de un bench, leídas de él por el proxy: después de editar algo se ve enseguida, sin esperar
    // al poll del master.
    function reloadBench(name) {
        return getJson(benchUrl(name, 'api/devices')).then(function (list) {
            var ref = state.devices.filter(function (d) { return d.bench === name; })[0] || {};
            var keep = {bench: name, bench_url: ref.bench_url, bench_online: true, bench_last_seen: ref.bench_last_seen,
                        bench_location: ref.bench_location};
            state.devices = state.devices.filter(function (d) { return d.bench !== name; })
                .concat((list || []).map(function (d) { return Object.assign({}, d, keep); }));
            emit();
        }).catch(function () { return refresh(); });
    }

    function setHours(h, fromPrefs) {
        if (h === hours) return;
        hours = h;
        try { localStorage.setItem(RANGE_KEY, String(hours)); } catch (e) {}
        if (!fromPrefs) savePrefs({range: hours});
        loadExtra();
    }

    // ── preferencias del usuario (perfil): lo siguen entre equipos ──
    // Con usuario: las del master (GET/PATCH /api/me prefs, master/profile.py) y localStorage como cache. Sin usuario,
    // solo localStorage (como antes). La primera vez que un usuario entra, sube lo que tenía este navegador.
    var prefs = EB.prefsMerge(null, EB.prefsFromLocal(lsGet));
    var me = null;                    // el último GET /api/me (null: sin usuario, o el master no lo tiene)
    var prefsListeners = [];
    var pendingPrefs = null, prefsTimer = null;

    function writeLocal(p) {
        EB.prefsLocalPairs(p).forEach(function (kv) { lsSet(kv[0], kv[1]); });
    }
    function applyTheme(t) {
        var want = t || (window.matchMedia && matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
        if (document.documentElement.dataset.theme !== want) document.documentElement.dataset.theme = want;
        if (window.EBTheme) EBTheme.sync();
    }
    function emitPrefs() { prefsListeners.forEach(function (fn) { try { fn(prefs); } catch (e) { console.error(e); } }); }

    function sendMe(body) {
        return fetch('/api/me', {method: 'PATCH', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
            .then(function (r) { return r.json().catch(function () { return null; }).then(function (d) {
                if (!r.ok) throw new Error(EB.errorText(d, r.status));
                me = d;
                return d;
            }); });
    }

    // Cambia algunas prefs: las aplica acá, las deja en localStorage y (con usuario) las guarda en el master.
    function savePrefs(patch) {
        prefs = EB.prefsMerge(prefs, patch);
        writeLocal(prefs);
        if (!me) return;
        pendingPrefs = pendingPrefs || {};
        Object.keys(patch).forEach(function (k) {
            pendingPrefs[k] = k === 'notify' ? Object.assign({}, pendingPrefs.notify, patch.notify) : patch[k];
        });
        clearTimeout(prefsTimer);
        prefsTimer = setTimeout(function () {
            var body = pendingPrefs;
            pendingPrefs = null;
            sendMe({prefs: body}).catch(function (e) { console.warn('prefs: ' + e.message); });
        }, 400);
    }

    function loadMe() {
        if (!window.EBAuth || !EBAuth.user()) { me = null; return Promise.resolve(null); }
        return fetch('/api/me').then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
            me = d;
            if (!d) return null;
            if (!d.prefs_saved) {
                sendMe({prefs: prefs}).catch(function () {});     // primera vez: lo de este navegador
            } else {
                var before = JSON.stringify(prefs);
                prefs = EB.prefsMerge(null, d.prefs);
                writeLocal(prefs);
                applyTheme(prefs.theme);
                if (prefs.range !== hours) setHours(prefs.range, true);
                if (JSON.stringify(prefs) !== before) emitPrefs();
            }
            return d;
        }, function () { return null; });
    }

    // El tema del menú (theme.js lo alterna antes: su listener va primero) también sigue al usuario.
    document.addEventListener('click', function (e) {
        if (e.target.closest && e.target.closest('[data-theme-toggle]')) savePrefs({theme: lsGet('eb.theme')});
    });

    function bench(name) { return state.benches.filter(function (b) { return b.name === name; })[0] || null; }
    function extra(name) { return state.extra[name] || {}; }

    // ── alertas y notificaciones ──

    function alerts() {
        return EB.masterAlerts(state.benches, state.extra, state.devices, {
            href: function (b, tty, ev) { return EBNav.monitorHref(b, tty, ev); },
            benchHref: function (b) { return EBNav.benchHref(b.name); }
        });
    }

    // Avisos: del sistema (Notification API) si el navegador las da, que es solo en HTTPS o localhost; si no (el master
    // por http://sensibox), dentro de la página (EBUi.pageNotify: tarjeta, "(N)" en el título y un sonido).
    var NOTIFY_KEY = 'eb.notify';
    function systemNotify() { return !!(window.Notification && window.isSecureContext); }
    function notifyMode() {
        if (!lsGet(NOTIFY_KEY, '') || lsGet(NOTIFY_KEY, '') === '0') return 'off';
        return systemNotify() && Notification.permission === 'granted' ? 'system' : 'page';
    }
    function notifyOn() { return notifyMode() !== 'off'; }
    // Prender: con HTTPS pide permiso al navegador; si lo niega, o sin HTTPS, quedan los avisos dentro de la página.
    // → Promise<'system'|'page'|'off'>. Lo llama el click del interruptor, que además habilita el sonido.
    function setNotify(on) {
        savePrefs({notify: {on: !!on}});
        if (!on) { lsSet(NOTIFY_KEY, '0'); return Promise.resolve('off'); }
        if (window.EBUi) EBUi.unlockSound();
        lsSet(NOTIFY_KEY, '1');
        if (!systemNotify()) return Promise.resolve('page');
        return Notification.requestPermission().then(function () { return notifyMode(); }, function () { return 'page'; });
    }
    // Un aviso: del sistema o dentro de la página, según lo que haya.
    function notify(title, body, href, tag) {
        if (notifyMode() === 'system') {
            var n = new Notification(title, {body: body, tag: tag});
            n.onclick = function () { window.focus(); if (href) location.href = href; };
        } else if (window.EBUi) {
            EBUi.pageNotify(title, body, href);
        }
    }

    // Avisa solo lo nuevo desde que se abrió la página (no lo de antes) y nunca un flash: es normal.
    // Empieza a mirar cuando ya llegó la actividad de los benches (si no, todo lo de las 24 h sería "nuevo").
    var seenAlerts = null;
    function notifyNew(list) {
        if (!state.extraLoaded) return;
        var ids = {};
        list.forEach(function (a) { ids[a.id] = a; });
        if (seenAlerts === null) { seenAlerts = ids; return; }
        var on = notifyOn();
        Object.keys(ids).forEach(function (id) {
            var a = ids[id];
            // los tipos que eligió en su perfil (y "solo mis placas"); un flash nunca
            if (seenAlerts[id] || !on || !EB.alertWanted(a, prefs.notify, window.EBAuth && EBAuth.user(), state.devices)) return;
            notify(EB.ALERT_KINDS[a.type][2] + a.who, a.sub, a.href, id);
        });
        seenAlerts = ids;
    }

    // ── avisos al dueño (F2, D6 y §5.5) ──
    // Un agente mío quedó sin señal (se suelta en 5 min: "Mantener" en Reservas), o una reserva mía vence en 5 min
    // ("Renovar" en Reservas → Mis placas). Una vez por sesión / por reserva.
    var warned = {};
    function sessions() {
        var out = [];
        Object.keys(state.extra).forEach(function (k) { out = out.concat(state.extra[k].sessions || []); });
        return out;
    }
    function notifyMine() {
        var me = window.EBAuth && EBAuth.user();
        if (!me || !notifyOn()) return;
        var owner = me.split('/')[0];
        var say = function (id, title, body) {
            if (warned[id]) return;
            warned[id] = true;
            notify(title, body, '/reservas', id);
        };
        sessions().forEach(function (s) {
            if (String(s.principal).split('/')[0] !== owner || s.status !== 'stale') return;
            say('stale:' + s.id + ':' + (s.kept_at || ''), s.principal + ' sin señal hace ' + Math.round(s.silent_s / 60) + ' min',
                'Se suelta en ' + Math.round(s.expires_in / 60) + ' min. Abrí Reservas para Mantenerla.');
        });
        EB.expiringMine(state.devices, me).forEach(function (d) {
            say('exp:' + d.bench + '/' + d.tty_name + ':' + d.lock_expires_epoch, (d.device_key || d.tty_name) + ': la reserva vence en 5 min',
                d.lock_user + ' en ' + d.bench + '. Abrí Reservas para renovarla.');
        });
    }

    function problemCount(list) { return list.filter(function (a) { return a.type !== 'flash'; }).length; }

    function alertRowHtml(a) {
        var k = EB.ALERT_KINDS[a.type];
        return '<a class="lrow" href="' + esc(a.href || '#') + '"><div class="av ' + k[0] + '"><i class="ti ti-' + k[1] + '" aria-hidden="true"></i></div>' +
            '<div class="tx"><div class="t">' + esc(k[2] + a.who) + '</div><div class="s">' + esc(a.sub) + '</div></div>' +
            '<div class="end"><div class="s" title="' + esc((a.ts || '').replace('T', ' ')) + '">' + esc((EB.relTime(a.ts) || '').replace('hace ', '')) + '</div></div></a>';
    }

    // ── grilla de placas ──
    /*
     * Las placas (dashboard v3, spec bench-v3 §7.2): franja de KPIs que filtran (?kpi=), la matriz de disponibilidad
     * chip × conectividad (opts.matrix; click filtra con ?cell=), búsqueda (?q=), y la vista (?view=, se recuerda en
     * eb.view): Cards (con agrupar, ?group=), Tabla (columnas ordenables, eb.sort) o Calor (mapa de calor; las sanas
     * colapsadas). Edita nota, propiedades, nombre y ACK de cada placa en su bench (con su catálogo).
     * opts.bench: solo las de ese bench (la pestaña Placas del bench). opts.tv: KPIs + calor, sin controles.
     */
    function boardsView(host, opts) {
        opts = opts || {};
        var only = opts.bench || null, master = !only, tv = !!opts.tv;
        var params = new URLSearchParams(location.search);
        var renaming = null, heatOpen = false;
        var kpi = EB.pickKpi(params.get('kpi'));
        var cell = params.get('cell') || '';
        var view = tv ? 'heat' : EB.pickView(params.get('view'), lsGet('eb.view') || null);
        var viewTouched = !!params.get('view'), groupTouched = params.get('group') !== null;
        var sort = (function () { var s = lsGet('eb.sort').split(':'); return EB.pickSort(s[0], s[1]); })();
        var GROUP_KEY = master ? 'eb.group.master' : 'eb.group.bench';
        var groupBy = EB.pickGroup(params.get('group'), lsGet(GROUP_KEY) || null, master);

        host.classList.add('boards-view');
        host.innerHTML =
            '<div class="kpis" data-v="kpis" role="group" aria-label="Filtrar por estado"></div>' +
            (opts.matrix && !tv ? '<section class="card matrix-card hidden" data-v="matrix-card"><div class="card-h"><div><h2>Disponibilidad</h2>' +
                '<div class="sub">Placas libres / total por chip y conectividad · click filtra</div></div></div><div class="matrix-wrap" data-v="matrix"></div></section>' : '') +
            (tv ? '' :
            '<div class="section-h">' +
                (opts.title ? '<h2>' + esc(opts.title) + '</h2>' : '') +
                '<span data-v="chips"></span>' +
                '<label class="search"><i class="ti ti-search" aria-hidden="true"></i>' +
                    '<input data-v="search" type="search" placeholder="Buscar placa, SN, nota, @usuario o chip:esp32-s3" autocomplete="off"><kbd>/</kbd></label>' +
            '</div>' +
            '<div class="section-h">' +
                '<div class="seg" data-v="view" role="group" aria-label="Vista">' + EB.VIEWS.map(function (v) {
                    return '<button data-view="' + v[0] + '" title="' + esc(v[1]) + '"><i class="ti ti-' + v[2] + '" aria-hidden="true"></i> ' + esc(v[1]) + '</button>';
                }).join('') + '</div>' +
                '<label class="group-sel" data-v="group-sel" title="Agrupar las placas"><i class="ti ti-layout-rows" aria-hidden="true"></i>Agrupar' +
                    '<select data-v="group" aria-label="Agrupar las placas">' + EB.groupOptions(master).map(function (o) {
                        return '<option value="' + o[0] + '"' + (o[0] === groupBy ? ' selected' : '') + '>' + esc(o[1]) + '</option>';
                    }).join('') + '</select></label>' +
                '<div class="seg" data-v="range" role="group" aria-label="Rango de las barras"><button data-h="24">24 h</button><button data-h="168">7 d</button></div>' +
                '<div class="legend" data-v="legend"><span><i style="background:var(--boot)"></i>Reinicio</span><span><i style="background:var(--bad)"></i>Panic</span>' +
                    '<span><i style="background:var(--flash)"></i>Flash</span><span><i style="background:var(--test)"></i>Tests</span>' +
                    '<span><i style="background:var(--warn)"></i>Reservada</span></div>' +
            '</div>') +
            '<div data-v="body"></div>' +
            '<div class="empty hidden" data-v="empty"></div>';
        var $ = function (k) { return host.querySelector('[data-v="' + k + '"]'); };
        var search = $('search') || {value: ''};
        if (params.get('q') && !tv) search.value = params.get('q');

        function catalogOf(d) { return extra(d.bench).catalog || null; }
        function actOf(d) { return ((extra(d.bench).activity || {}).devices || {})[d.tty_name] || null; }
        function ctx() { return {catalog: catalogOf, act: actOf, now: Date.now(), order: only ? extra(only).catalog || null : state.catalog}; }
        function mine() { return state.devices.filter(function (d) { return !only || d.bench === only; }); }
        function textOf(d) {
            return [d.device_key, d.bench, d.bench_location, d.tty_name, d.sn, d.mac, d.hw_model, d.fw_project, d.fw_version,
                    d.last_flash_user, d.lock_user, d.note, d.note_by, EB.propsSearchText(d.props)].filter(Boolean).join(' ').toLowerCase();
        }
        function searched(list) {
            var q = search.value;
            return list.filter(function (d) {
                var l = EB.lockInfo(d);
                return EB.searchMatch(q, textOf(d), d.lock_user, l ? (l.reservation ? 'reserva' : 'flash') : '', d.props);
            });
        }

        function syncControls() {
            host.querySelectorAll('[data-v="range"] button').forEach(function (b) { b.classList.toggle('on', +b.dataset.h === hours); });
            host.querySelectorAll('[data-v="view"] button').forEach(function (b) { b.classList.toggle('on', b.dataset.view === view); });
            if ($('group-sel')) $('group-sel').classList.toggle('hidden', view !== 'cards');
            if ($('range')) $('range').classList.toggle('hidden', view === 'table');
            if ($('legend')) $('legend').classList.toggle('hidden', view === 'table');
        }

        function render() {
            if (renaming || EBMeta.editing()) return;
            if (!tv) syncControls();
            var c = ctx(), all = searched(mine());
            var inCell = all.filter(function (d) { return EB.matrixMatch(d, cell); });
            var k = EB.boardKpis(inCell, c, master ? state.benches : null);
            EBUi.patch($('kpis'), EB.kpiStripHtml(k, kpi, {benches: master, tv: tv}));
            if ($('matrix')) {
                var m = EB.availabilityMatrix(all, c);
                $('matrix-card').classList.toggle('hidden', !m.rows.length || (m.rows.length === 1 && m.cols.length === 1 && !m.rows[0].id && !m.cols[0].id));
                EBUi.patch($('matrix'), EB.matrixHtml(m, cell));
                EBUi.patch($('chips'), cell ? '<span class="filter-chip">' + esc(EB.matrixCellLabel(m, cell)) +
                                              '<button data-act="clear-cell" aria-label="Sacar el filtro"><i class="ti ti-x"></i></button></span>' : '');
            }
            var shown = inCell.filter(function (d) { return EB.kpiMatch(d, kpi, c); });
            var body = $('body');
            var href = function (d) { return EBNav.monitorHref(d.bench, d.tty_name); };
            if (view === 'table') {
                EBUi.patch(body, shown.length ? EB.boardTableHtml(EB.sortBoards(shown, sort.col, sort.dir, c), {master: master, sort: sort, href: href, ctx: c}) : '');
            } else if (view === 'heat') {
                EBUi.patch(body, shown.length ? EB.heatmapHtml(EB.heatRows(shown, c), {href: href, bench: master, expanded: heatOpen, tv: tv}) : '');
            } else {
                // Agrupar con la unión de los catálogos; cada card con el de su bench. Por bench, la card no repite el bench.
                EBUi.patch(body, '<section class="boards">' + EB.groupBoards(shown, groupBy, c.order).map(function (g) {
                    return (groupBy ? EB.groupHeaderHtml(g, groupBy) : '') + g.items.map(function (d) {
                        var ex = extra(d.bench), act = actOf(d);
                        var online = d.bench_online !== false;
                        var meta = online && ex.catalogStatus !== undefined && EB.metaSupported(d, ex.catalogStatus, ex.version) !== false;
                        return EB.boardCardHtml(d, {buckets: act && act.buckets, totals: act && act.totals, acked: act && act.acked,
                                                    bench: d.bench, location: d.bench_location, benchTag: master && groupBy !== 'bench',
                                                    catalog: ex.catalog || null, meta: meta, rename: meta, href: href(d),
                                                    direct: d.bench_url ? d.bench_url + '/device.html?tty=' + encodeURIComponent(d.tty_name) : null});
                    }).join('');
                }).join('') + '</section>');
            }
            var empty = $('empty'), devices = mine();
            empty.classList.toggle('hidden', shown.length > 0 || !state.loaded);
            EBUi.patch(empty, !devices.length ? (master ? (state.benches.length ? '<b>No hay placas</b>Enchufá un ESP32 a un bench: aparece solo.'
                                                                              : '<b>No encontré ningún bench</b>Revisá que Tailscale esté conectado. Los benches fuera de la tailnet van en <code>~/.config/espbench-benches.json</code>.')
                                                       : '<b>No hay placas conectadas</b>Enchufá un ESP32 al bench: aparece solo.')
                                         : '<b>Ninguna placa con este filtro</b>Probá con otro, o sacá la búsqueda.');
        }

        function syncUrl() {
            var u = new URL(location.href);
            var set = function (k, v) { if (v) u.searchParams.set(k, v); else u.searchParams.delete(k); };
            set('q', search.value); set('group', groupBy); set('kpi', kpi); set('cell', cell);
            set('view', view === 'cards' ? '' : view);
            history.replaceState(null, '', u.pathname + u.search + u.hash);
        }
        function setSearch(q) { search.value = q; syncUrl(); render(); }

        listeners.push(render);
        // Las prefs del master llegan después del primer render (otro equipo): la vista y el agrupar, si en esta
        // página no se eligieron (ni vienen en la URL).
        prefsListeners.push(function (p) {
            if (tv) return;
            if (!viewTouched) view = p.view;
            if (master && !groupTouched && groupBy !== p.group) {
                groupBy = p.group;
                if ($('group')) $('group').value = groupBy;
            }
            render();
        });
        render();
        if (tv) return {render: render};

        search.addEventListener('input', function () { syncUrl(); render(); });
        $('group').addEventListener('change', function () {
            groupBy = this.value;
            groupTouched = true;
            lsSet(GROUP_KEY, groupBy);
            if (master) savePrefs({group: groupBy});
            syncUrl();
            render();
        });
        $('range').addEventListener('click', function (e) {
            var b = e.target.closest('button[data-h]');
            if (b) { setHours(+b.dataset.h); syncControls(); }
        });
        $('view').addEventListener('click', function (e) {
            var b = e.target.closest('button[data-view]');
            if (!b || b.dataset.view === view) return;
            view = b.dataset.view;
            viewTouched = true;
            savePrefs({view: view});
            syncUrl();
            render();
        });
        $('kpis').addEventListener('click', function (e) {
            var b = e.target.closest('[data-kpi]');
            if (!b) return;
            kpi = b.dataset.kpi === kpi ? '' : b.dataset.kpi;     // click en el activo: todas
            syncUrl();
            render();
        });
        host.addEventListener('click', function (e) {
            var mx = e.target.closest('[data-cell]');
            if (mx) { cell = mx.dataset.cell === cell ? '' : mx.dataset.cell; syncUrl(); render(); return; }
            if (e.target.closest('[data-act="clear-cell"]')) { cell = ''; syncUrl(); render(); return; }
            var th = e.target.closest('[data-sort]');
            if (th) {
                sort = EB.sortToggle(sort, th.dataset.sort);
                lsSet('eb.sort', sort.col + ':' + sort.dir);
                render();
                return;
            }
            var hx = e.target.closest('[data-act="heat-expand"], [data-act="heat-collapse"]');
            if (hx) { heatOpen = hx.dataset.act === 'heat-expand'; render(); }
        });
        document.addEventListener('keydown', function (e) {
            if (!host.offsetParent) return;      // en una pestaña oculta
            if (e.key === '/' && !/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) { e.preventDefault(); search.focus(); }
            if (e.key === 'Escape' && document.activeElement === search) { setSearch(''); search.blur(); }
        });

        // Acciones de las cards: copiar, renombrar, nota y propiedades, ACK, filtrar por el usuario del lock o por
        // una propiedad (chip → cat:valor). Todo va a su bench por el proxy.
        $('body').addEventListener('click', function (e) {
            if (EBUi.rowLink(e)) return;      // fila de la tabla: abre el monitor
            var card = e.target.closest('.board');
            if (!card) return;
            var d = state.devices.filter(function (x) { return x.tty_name === card.dataset.tty && x.bench === card.dataset.bench; })[0];
            if (!d) return;
            var chip = e.target.closest('.prop-chip');
            if (chip) { if (!EBMeta.editing()) setSearch(chip.dataset.filter); return; }
            if (e.target.closest('.lock')) { setSearch('@' + d.lock_user); return; }
            var act = e.target.closest('[data-act]');
            if (!act) return;
            var m = metaFor(d.bench);
            if (act.dataset.act === 'copy') {
                var copts = EB.copyOptions(d, d.bench, 'auto');
                EBUi.menu(act, copts.map(function (o) {
                    return {id: o.id, label: o.label, hint: o.id === 'flash' ? o.text : '', icon: o.id === 'deploy' ? 'file-code' : o.id === 'flash' ? 'terminal-2' : 'tag'};
                }), function (id) { EBUi.copy(copts.filter(function (o) { return o.id === id; })[0].text, act); });
            }
            if (act.dataset.act === 'rename') startRename(card, d);
            if (act.dataset.act === 'ack') {
                act.disabled = true;
                m.ack(d).then(function () { reloadBench(d.bench); loadExtra(); },
                              function (err) { act.disabled = false; EBUi.modal({title: 'ACK', html: esc('No se pudo hacer el ACK: ' + err.message), actions: [{id: 'cancel', label: 'Cerrar'}]}); });
            }
            if ((act.dataset.act === 'note' || act.dataset.act === 'props') && !EBMeta.editing()) {
                var editor = card.querySelector('.meta-editor');
                var done = function (changed) { editor.innerHTML = ''; if (changed) reloadBench(d.bench); else render(); };
                if (act.dataset.act === 'note') m.noteEditor(editor, d, done);
                else m.propsEditor(editor, d, done);
            }
        });

        function startRename(card, d) {
            renaming = d.tty_name;
            var name = card.querySelector('.name');
            name.innerHTML = '<input class="rename-input" value="' + esc(d.device_key || '') + '" aria-label="Nombre de la placa">';
            var inp = name.querySelector('input');
            inp.focus(); inp.select();
            function done(save) {
                if (!renaming) return;
                var key = inp.value.trim();
                renaming = null;
                if (!save || !key || key === d.device_key) { render(); return; }
                benchSend(d.bench, 'PATCH', 'api/devices/' + encodeURIComponent(d.mac), {device_key: key}).then(function (res) {
                    if (!res[0]) EBUi.modal({title: 'Renombrar', html: esc('No se pudo renombrar: ' + EB.errorText(res[2], res[1])), actions: [{id: 'cancel', label: 'Cerrar'}]});
                    return reloadBench(d.bench);
                });
            }
            inp.addEventListener('keydown', function (e) { if (e.key === 'Enter') done(true); if (e.key === 'Escape') done(false); });
            inp.addEventListener('blur', function () { done(true); });
        }

        return {render: render};
    }

    // ── personas (D15): pedir acceso por Tailscale y los pedidos pendientes para los admins ──
    // Sin usuario pero con identidad de Tailscale: un panel arriba ("Hola, <nombre>…" + "Pedir acceso"); pendiente,
    // se actualiza solo y entra directo al aprobarse. Un admin recibe un aviso (EBApp.notify) por pedido nuevo y el
    // número en Ajustes del menú.
    var access = {state: null, seen: null, timer: null};
    function accessPanelEl() {
        var el = document.getElementById('access-panel');
        if (!el) {
            var main = document.querySelector('main');
            if (!main) return null;
            el = document.createElement('div');
            el.id = 'access-panel';
            main.insertBefore(el, main.firstChild);
            el.addEventListener('submit', function (e) {
                e.preventDefault();
                var f = e.target.closest('[data-access]');
                if (!f) return;
                var err = f.querySelector('.access-err');
                fetch('/api/access/request', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                              body: JSON.stringify({user: f.user.value.trim()})})
                    .then(function (r) { return r.json().catch(function () { return null; }).then(function (d) { return [r.ok, r.status, d]; }); })
                    .then(function (res) {
                        if (!res[0]) { err.textContent = EB.errorText(res[2], res[1]); return; }
                        checkAccess();
                    }).catch(function () { err.textContent = 'Error de conexión'; });
            });
        }
        return el;
    }
    function checkAccess() {
        clearTimeout(access.timer);
        return getJson('/api/whoami').then(function (w) {
            var v = EB.accessView(w), before = access.state;
            access.state = v.state;
            var el = accessPanelEl();
            if (el) EBUi.patch(el, EB.accessPanelHtml(v));
            if ((before === 'pending' || before === 'request') && v.state === 'user') { location.reload(); return; }
            if (v.state === 'pending') access.timer = setTimeout(checkAccess, 10000);
            if (w.role === 'admin') watchRequests();
        }).catch(function () {});
    }
    var requestsTimer = null;
    function watchRequests() {
        if (requestsTimer) return;
        var poll = function () {
            getJson('/api/access/requests').then(function (d) {
                var pend = (d.requests || []).filter(function (r) { return r.state === 'pending'; });
                EBNav.setBadge('ajustes', pend.length);
                var seen = access.seen;
                access.seen = {};
                pend.forEach(function (r) {
                    access.seen[r.id] = true;
                    if (seen && !seen[r.id] && notifyOn()) {
                        notify('Pedido de acceso: ' + (r.name || r.login), r.login + ' pide el usuario ' + r.user, '/ajustes', 'access:' + r.id);
                    }
                });
            }).catch(function () {});
        };
        poll();
        requestsTimer = setInterval(poll, 30000);
    }

    // ── clave nueva (Ajustes → Usuarios y el perfil): se muestra una vez, con cómo guardarla ──
    function showKey(user, key) {
        var i = EB.keySaveInstructions(user, key);
        var tabs = [['mac', 'Mac'], ['windows', 'Windows'], ['linux', 'Linux']];
        var m = EBUi.modal({title: 'Clave nueva de ' + user,
            html: '<div>Se muestra <b>una sola vez</b>. Para el CLI y los agentes (en el navegador y en los benches nuevos, Tailscale alcanza).</div>' +
                  '<div class="key-cmd">' + esc(key) + '</div>' +
                  '<div>En la máquina de ' + esc(user) + ', guardala en el almacén seguro del sistema:</div>' +
                  '<div class="key-cmd">' + esc(i.cli) + '</div>' +
                  '<div class="dim">(pide la clave sin mostrarla). O a mano:</div>' +
                  '<div class="key-tabs">' + tabs.map(function (t, n) { return '<button class="pill sm' + (n ? '' : ' on') + '" data-tab="' + t[0] + '">' + t[1] + '</button>'; }).join('') + '</div>' +
                  '<div class="key-cmd" data-cmd>' + esc(i.mac) + '</div>' +
                  '<div class="dim">Pide la clave: pegala ahí. En un CI o un contenedor, como variables: <code>' + esc(i.env.replace(key, '<clave>')) + '</code></div>',
            actions: [{id: 'copy', label: 'Copiar la clave', icon: 'copy'}, {id: 'cancel', label: 'Listo', primary: true}],
            onAction: function (id) { if (id === 'copy') { EBUi.copy(key); return false; } }});
        m.body.addEventListener('click', function (e) {
            var b = e.target.closest('[data-tab]');
            if (!b) return;
            m.body.querySelectorAll('[data-tab]').forEach(function (x) { x.classList.toggle('on', x === b); });
            m.body.querySelector('[data-cmd]').textContent = i[b.dataset.tab];
        });
    }

    /*
     * Editor del nombre para mostrar y el avatar (el perfil propio y, para un admin, el de otro en Ajustes → Usuarios).
     * opts: {user, name, avatar ({icon, color} guardado, o null = el automático), save(body) → Promise (body: {name,
     * avatar}; avatar null = volver al automático)}. Vista previa grande y la de un agente suyo (con el robot).
     */
    function profileEditor(host, opts) {
        var user = opts.user;
        var auto = EB.userAvatar(user, null);
        var sel = opts.avatar ? {icon: opts.avatar.icon, color: opts.avatar.color} : {icon: auto.icon, color: auto.color};
        var isAuto = !opts.avatar;
        host.innerHTML =
            '<div class="prof-ed">' +
                '<div class="prof-prev"><div class="prof-big" data-p="me"></div><div class="prof-big agent" data-p="agent"></div>' +
                    '<div class="prof-cap"><b data-p="label"></b><span data-p="sub"></span></div></div>' +
                '<label class="prof-field">Nombre para mostrar<input name="display" maxlength="60" placeholder="' + esc(user) + '" value="' + esc(opts.name || '') + '"></label>' +
                '<div class="prof-label">Ícono y color</div><div data-p="picker"></div>' +
                '<div class="acts"><button class="pill sm accent" data-act="save"><i class="ti ti-device-floppy" aria-hidden="true"></i>Guardar</button>' +
                    '<button class="pill sm" data-act="auto" title="El ícono y el color que salen del usuario (como antes de elegir)">Volver al automático</button>' +
                    '<span class="prof-msg" data-p="msg" aria-live="polite"></span></div>' +
            '</div>';
        var $ = function (k) { return host.querySelector('[data-p="' + k + '"]'); };
        function draw() {
            var ov = isAuto ? null : sel;
            $('me').innerHTML = EB.avatarHtml(user, ov);
            $('agent').innerHTML = EB.avatarHtml(user + '/agente', ov);
            $('label').textContent = (host.querySelector('[name=display]').value.trim() || user);
            $('sub').textContent = isAuto ? 'Automático (sale del usuario)' : 'Elegido: ' + sel.icon + ', color ' + (sel.color + 1) + ' · a la derecha, un agente tuyo';
            $('picker').innerHTML = EB.avatarPickerHtml(sel);
        }
        host.addEventListener('input', function (e) { if (e.target.name === 'display') draw(); });
        host.addEventListener('click', function (e) {
            var b = e.target.closest('[data-icon],[data-color],[data-act]');
            if (!b) return;
            if (b.dataset.icon) { sel.icon = b.dataset.icon; isAuto = false; draw(); return; }
            if (b.dataset.color) { sel.color = +b.dataset.color; isAuto = false; draw(); return; }
            if (b.dataset.act === 'auto') { sel = {icon: auto.icon, color: auto.color}; isAuto = true; draw(); return; }
            if (b.dataset.act === 'save') {
                var msg = $('msg');
                b.disabled = true;
                msg.textContent = 'Guardando…';
                opts.save({name: host.querySelector('[name=display]').value.trim(), avatar: isAuto ? null : {icon: sel.icon, color: sel.color}})
                    .then(function (d) {
                        var pushed = (d && d.pushed) || {}, names = Object.keys(pushed);
                        var ok = names.filter(function (n) { return pushed[n].ok; }).length;
                        msg.textContent = d && d.changed === false ? 'Sin cambios' : 'Guardado' +
                            (!names.length ? '' : ok === names.length ? ' · repartido a los benches'
                                                  : ' · ' + ok + ' de ' + names.length + ' benches al día (el reparto, en Ajustes → Usuarios)');
                        reloadUsers();
                    }, function (err) { msg.textContent = err.message || 'No se pudo guardar'; })
                    .then(function () { b.disabled = false; });
            }
        });
        draw();
    }

    // users.json nuevo (avatar o nombre cambiados): los muñequitos de la página se re-dibujan con el nuevo.
    function reloadUsers() {
        return fetch('/api/users').then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
            if (d && d.users) EB.setKnownUsers(d.users);
            if (window.EBAuth && EBAuth.mountWho) EBAuth.mountWho();
            emit();
        }, function () {});
    }

    // ── arranque de cada página ──

    var started = false;
    // opts.tv: modo TV (sin el menú lateral).
    function start(opts) {
        opts = opts || {};
        var r = EBNav.route(location.pathname);
        if (!opts.tv) EBNav.mount(r);
        listeners.push(function () {
            var list = alerts();
            EBNav.setBadge('alertas', problemCount(list));
            notifyNew(list);
            notifyMine();
        });
        if (started) return;
        started = true;
        if (!opts.tv) checkAccess();
        loadMe();
        window.addEventListener('eb-auth', loadMe);
        refresh().then(loadExtra);
        setInterval(refresh, 5000);
        setInterval(loadExtra, 30000);
    }

    window.EBApp = {
        state: state, start: start, on: function (fn) { listeners.push(fn); }, refresh: refresh, loadExtra: loadExtra,
        reloadBench: reloadBench, bench: bench, extra: extra, benchUrl: benchUrl, benchFetch: benchFetch, benchSend: benchSend,
        tokenKey: tokenKey, metaFor: metaFor, alerts: alerts, alertRowHtml: alertRowHtml, problemCount: problemCount,
        notifyOn: notifyOn, notifyMode: notifyMode, setNotify: setNotify, notify: notify, boardsView: boardsView, getJson: getJson,
        hours: function () { return hours; }, setHours: setHours, sessions: sessions, checkAccess: checkAccess,
        prefs: function () { return prefs; }, savePrefs: savePrefs, onPrefs: function (fn) { prefsListeners.push(fn); },
        me: function () { return me; }, loadMe: loadMe, sendMe: sendMe, applyTheme: applyTheme,
        showKey: showKey, profileEditor: profileEditor, reloadUsers: reloadUsers
    };
})();
