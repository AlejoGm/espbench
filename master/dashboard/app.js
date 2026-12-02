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
    // Antes de F1, el token de la API de cada bench va con la clave que usa auth.js en su página
    // (eb.apiToken:/bench/<n>/). En una página del master que no es de un bench, auth.js guarda el que pide con la
    // clave de la página: se pasa a la del bench, para que cada bench tenga el suyo. Con F1 (usuario y clave por
    // origen) esto deja de hacer falta: EBAuth.fetch manda el usuario.
    var PAGE_BASE = EB.basePath(location.pathname);
    var PAGE_KEY = 'eb.apiToken' + (PAGE_BASE === '/' ? '' : ':' + PAGE_BASE);
    function tokenKey(name) { return 'eb.apiToken:' + benchUrl(name); }
    function lsGet(k) { try { return localStorage.getItem(k) || ''; } catch (e) { return ''; } }
    function lsSet(k, v) { try { if (v) localStorage.setItem(k, v); else localStorage.removeItem(k); } catch (e) {} }

    function benchFetch(name, url, opts) {
        var key = tokenKey(name);
        return EBAuth.fetch(url, EB.withToken(opts, lsGet(key))).then(function (r) {
            if (PAGE_KEY !== key) {
                var t = lsGet(PAGE_KEY);
                if (t) { lsSet(key, t); lsSet(PAGE_KEY, ''); }
            }
            return r;
        });
    }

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

    function setHours(h) {
        if (h === hours) return;
        hours = h;
        try { localStorage.setItem(RANGE_KEY, String(hours)); } catch (e) {}
        loadExtra();
    }

    function bench(name) { return state.benches.filter(function (b) { return b.name === name; })[0] || null; }
    function extra(name) { return state.extra[name] || {}; }

    // ── alertas y notificaciones ──

    function alerts() {
        return EB.masterAlerts(state.benches, state.extra, state.devices, {
            href: function (b, tty, ev) { return EBNav.monitorHref(b, tty, ev); },
            benchHref: function (b) { return EBNav.benchHref(b.name); }
        });
    }

    var NOTIFY_KEY = 'eb.notify';
    function notifyOn() {
        try { return localStorage.getItem(NOTIFY_KEY) === '1' && !!window.Notification && Notification.permission === 'granted'; } catch (e) { return false; }
    }
    // Prender pide permiso al navegador. → Promise<bool> (prendida o no), o un error con el motivo.
    function setNotify(on) {
        if (!on) { lsSet(NOTIFY_KEY, '0'); return Promise.resolve(false); }
        if (!window.Notification) return Promise.reject(new Error('Este navegador no tiene notificaciones.'));
        return Notification.requestPermission().then(function (p) {
            lsSet(NOTIFY_KEY, p === 'granted' ? '1' : '0');
            if (p !== 'granted') throw new Error('El navegador bloqueó las notificaciones de esta página.');
            return true;
        });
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
            if (seenAlerts[id] || a.type === 'flash' || !on) return;
            var n = new Notification(EB.ALERT_KINDS[a.type][2] + a.who, {body: a.sub, tag: id});
            n.onclick = function () { window.focus(); if (a.href) location.href = a.href; };
        });
        seenAlerts = ids;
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
     * La grilla con pestañas, búsqueda (?q=), agrupar (?group=), rango y las cards; edita nota, propiedades, nombre y
     * ACK de cada placa en su bench (con su catálogo). opts.bench: solo las de ese bench (la pestaña Placas del bench).
     */
    function boardsView(host, opts) {
        opts = opts || {};
        var only = opts.bench || null, master = !only;
        var filter = 'all', renaming = null;
        var GROUP_KEY = master ? 'eb.group.master' : 'eb.group.bench';
        var groupBy = (function () {
            return EB.pickGroup(new URLSearchParams(location.search).get('group'), lsGet(GROUP_KEY) || null, master);
        })();

        host.innerHTML =
            '<div class="section-h">' +
                (opts.title ? '<h2>' + esc(opts.title) + '</h2>' : '') +
                '<div class="tabs" data-v="tabs"></div>' +
                '<label class="search"><i class="ti ti-search" aria-hidden="true"></i>' +
                    '<input data-v="search" type="search" placeholder="Buscar placa, SN, nota, @usuario o chip:esp32-s3" autocomplete="off"><kbd>/</kbd></label>' +
            '</div>' +
            '<div class="section-h">' +
                '<label class="group-sel" title="Agrupar las placas"><i class="ti ti-layout-rows" aria-hidden="true"></i>Agrupar' +
                    '<select data-v="group" aria-label="Agrupar las placas">' + EB.groupOptions(master).map(function (o) {
                        return '<option value="' + o[0] + '"' + (o[0] === groupBy ? ' selected' : '') + '>' + esc(o[1]) + '</option>';
                    }).join('') + '</select></label>' +
                '<div class="seg" data-v="range" role="group" aria-label="Rango de las barras"><button data-h="24">24 h</button><button data-h="168">7 d</button></div>' +
                '<div class="legend"><span><i style="background:var(--boot)"></i>Reinicio</span><span><i style="background:var(--bad)"></i>Panic</span>' +
                    '<span><i style="background:var(--flash)"></i>Flash</span><span><i style="background:var(--test)"></i>Tests</span>' +
                    '<span><i style="background:var(--warn)"></i>Reservada</span></div>' +
            '</div>' +
            '<section class="boards" data-v="boards"></section>' +
            '<div class="empty hidden" data-v="empty"></div>';
        var $ = function (k) { return host.querySelector('[data-v="' + k + '"]'); };
        var search = $('search');
        var q0 = new URLSearchParams(location.search).get('q');
        if (q0) search.value = q0;

        function catalogOf(d) { return extra(d.bench).catalog || null; }
        var TABS = [
            ['all', 'Todas', function () { return true; }],
            ['problems', 'Con problemas', function (d) { var c = EB.boardStatus(d).cls; return c === 'bad' || c === 'warn' || c === 'off'; }],
            ['reserved', 'Reservadas', function (d) { var l = EB.lockInfo(d); return !!(l && l.reservation); }],
            // estado no-tocar / roto (EB.avoided) con el catálogo de su bench. La pestaña aparece si hay alguna.
            ['avoid', 'No tocar / rotas', function (d) { return EB.boardStatus(d, undefined, catalogOf(d)).cls === 'avoid'; }]
        ];

        function mine() { return state.devices.filter(function (d) { return !only || d.bench === only; }); }

        function syncRange() {
            host.querySelectorAll('[data-v="range"] button').forEach(function (b) { b.classList.toggle('on', +b.dataset.h === hours); });
        }

        function render() {
            if (renaming || EBMeta.editing()) return;
            syncRange();
            var devices = mine(), q = search.value;
            var tab = TABS.filter(function (t) { return t[0] === filter; })[0];
            $('tabs').innerHTML = TABS.map(function (t) {
                var n = devices.filter(t[2]).length;
                if (t[0] === 'avoid' && !n && filter !== 'avoid') return '';
                return '<button class="tab' + (t[0] === filter ? ' on' : '') + '" data-tab="' + t[0] + '">' + t[1] + '<b>' + n + '</b></button>';
            }).join('');
            // Texto libre (también la nota y los valores de las propiedades) y "cat:valor" (click en un chip).
            var shown = devices.filter(function (d) {
                var l = EB.lockInfo(d);
                var text = [d.device_key, d.bench, d.bench_location, d.tty_name, d.sn, d.mac, d.hw_model, d.fw_project, d.fw_version,
                            d.last_flash_user, d.lock_user, d.note, d.note_by, EB.propsSearchText(d.props)].filter(Boolean).join(' ').toLowerCase();
                return tab[2](d) && EB.searchMatch(q, text, d.lock_user, l ? (l.reservation ? 'reserva' : 'flash') : '', d.props);
            });
            // Agrupar con la unión de los catálogos; cada card con el de su bench. Por bench, la card no repite el bench.
            var groupCatalog = only ? extra(only).catalog || null : state.catalog;
            $('boards').innerHTML = EB.groupBoards(shown, groupBy, groupCatalog).map(function (g) {
                return (groupBy ? EB.groupHeaderHtml(g, groupBy) : '') + g.items.map(function (d) {
                    var ex = extra(d.bench), act = ((ex.activity || {}).devices || {})[d.tty_name];
                    var online = d.bench_online !== false;
                    var meta = online && ex.catalogStatus !== undefined && EB.metaSupported(d, ex.catalogStatus, ex.version) !== false;
                    return EB.boardCardHtml(d, {buckets: act && act.buckets, totals: act && act.totals, acked: act && act.acked,
                                                bench: d.bench, location: d.bench_location, benchTag: master && groupBy !== 'bench',
                                                catalog: ex.catalog || null, meta: meta, rename: meta,
                                                href: EBNav.monitorHref(d.bench, d.tty_name),
                                                direct: d.bench_url ? d.bench_url + '/device.html?tty=' + encodeURIComponent(d.tty_name) : null});
                }).join('');
            }).join('');
            var empty = $('empty');
            empty.classList.toggle('hidden', devices.length > 0 || !state.loaded);
            empty.innerHTML = master ? (state.benches.length ? '<b>No hay placas</b>Enchufá un ESP32 a un bench: aparece solo.'
                                                             : '<b>No encontré ningún bench</b>Revisá que Tailscale esté conectado. Los benches fuera de la tailnet van en <code>~/.config/espbench-benches.json</code>.')
                                     : '<b>No hay placas conectadas</b>Enchufá un ESP32 al bench: aparece solo.';
        }

        function syncUrl() {
            var u = new URL(location.href);
            if (search.value) u.searchParams.set('q', search.value); else u.searchParams.delete('q');
            if (groupBy) u.searchParams.set('group', groupBy); else u.searchParams.delete('group');
            history.replaceState(null, '', u.pathname + u.search + u.hash);
        }
        function setSearch(q) { search.value = q; syncUrl(); render(); }

        search.addEventListener('input', function () { syncUrl(); render(); });
        $('group').addEventListener('change', function () {
            groupBy = this.value;
            lsSet(GROUP_KEY, groupBy);
            syncUrl();
            render();
        });
        $('range').addEventListener('click', function (e) {
            var b = e.target.closest('button[data-h]');
            if (b) { setHours(+b.dataset.h); syncRange(); }
        });
        $('tabs').addEventListener('click', function (e) {
            var t = e.target.closest('[data-tab]');
            if (t) { filter = t.dataset.tab; render(); }
        });
        document.addEventListener('keydown', function (e) {
            if (!host.offsetParent) return;      // en una pestaña oculta
            if (e.key === '/' && !/^(INPUT|SELECT|TEXTAREA)$/.test(document.activeElement.tagName)) { e.preventDefault(); search.focus(); }
            if (e.key === 'Escape' && document.activeElement === search) { setSearch(''); search.blur(); }
        });

        // Acciones de las cards: copiar, renombrar, nota y propiedades, ACK, filtrar por el usuario del lock o por
        // una propiedad (chip → cat:valor). Todo va a su bench por el proxy.
        $('boards').addEventListener('click', function (e) {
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

        listeners.push(render);
        render();
        return {render: render};
    }

    // ── arranque de cada página ──

    var started = false;
    // opts.extra: también lo de cada bench (salud, actividad, catálogo...); sin eso, solo benches y placas.
    function start(opts) {
        opts = opts || {};
        var r = EBNav.route(location.pathname);
        EBNav.mount(r);
        listeners.push(function () {
            var list = alerts();
            EBNav.setBadge('alertas', problemCount(list));
            notifyNew(list);
        });
        if (started) return;
        started = true;
        refresh().then(loadExtra);
        setInterval(refresh, 5000);
        setInterval(loadExtra, 30000);
    }

    window.EBApp = {
        state: state, start: start, on: function (fn) { listeners.push(fn); }, refresh: refresh, loadExtra: loadExtra,
        reloadBench: reloadBench, bench: bench, extra: extra, benchUrl: benchUrl, benchFetch: benchFetch, benchSend: benchSend,
        tokenKey: tokenKey, metaFor: metaFor, alerts: alerts, alertRowHtml: alertRowHtml, problemCount: problemCount,
        notifyOn: notifyOn, setNotify: setNotify, boardsView: boardsView, getJson: getJson,
        hours: function () { return hours; }, setHours: setHours
    };
})();
