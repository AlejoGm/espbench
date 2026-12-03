/*
 * bench.js — cabecera del bench (window.EBBench): nombre, ubicación, salud en chips, rama fijada, WiFi del
 * banco y el menú Mantenimiento (actualizar, liberar espacio). La usan el home de la Pi (index.html, el
 * dashboard de respaldo) y la página del bench en bench-master (/benches/<n>, que lleva <base href> al
 * bench: las URLs relativas van a su api). Arma DOM; la lógica está en espbench.js.
 *
 * EBBench.mount(head, opts) → ctl
 *   head: el <section class="card bench-head"> (lo llena acá)
 *   opts.devices(): las placas del bench (para "qué placas en uso se reinician" del update)
 *   opts.onVersion(v): cada /api/version (nombre, versión, features)
 *   opts.poll: ms entre lecturas (15000)
 * ctl: refresh(), askUpdate(), askCleanup(), wifiPanel(host) (el WiFi como panel, no menú), version(),
 *      update(), health(), on(fn) (cambió algo: re-dibujar lo que dependa de esto).
 *
 * Escrituras por EBAuth.fetch (token de la API por bench; con F1, el usuario).
 */
(function () {
    'use strict';
    var esc = EB.escapeHtml;

    function getJson(url) {
        return fetch(url).then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); });
    }

    function lockPair() {
        var user = '', token = '';
        try { user = localStorage.getItem('eb.lockUser') || ''; token = localStorage.getItem('eb.lockToken') || ''; } catch (e) {}
        return {user: user || null, lock_user: user || null, lock_token: token || null};
    }

    function mount(head, opts) {
        opts = opts || {};
        var devices = opts.devices || function () { return []; };
        var st = {version: null, health: null, update: null, wifi: null, location: null};
        var listeners = [];
        var wifiBusy = false;
        var $ = function (k) { return head.querySelector('[data-b="' + k + '"]'); };

        head.innerHTML =
            '<div class="bench-id">' +
                '<div class="av"><i class="ti ti-server-2" aria-hidden="true"></i></div>' +
                '<div><h2 data-b="name">…</h2>' +
                    '<div class="sub"><button class="bench-loc empty hidden" data-b="loc"></button><span data-b="sub"></span></div>' +
                    '<div class="meta-editor" data-b="loc-editor"></div></div>' +
            '</div>' +
            '<div class="mchips" data-b="chips"></div>' +
            '<div class="wifi-menu hidden" data-b="wifi-menu" role="dialog" aria-label="WiFi del banco"></div>' +
            '<div class="bench-acts">' +
                '<button class="pill sm" data-b="maint" aria-haspopup="menu" title="Actualizar el bench, liberar espacio">' +
                '<i class="ti ti-tools" aria-hidden="true"></i>Mantenimiento<i class="ti ti-chevron-down" aria-hidden="true"></i></button>' +
                '<span class="upd-state" data-b="upd"></span>' +
                '<span class="eb-user-slot" data-eb-user></span>' +       // quién soy (auth.js, F1)
            '</div>';
        if (window.EBAuth && EBAuth.mountWho) EBAuth.mountWho();

        function emit() { listeners.forEach(function (fn) { try { fn(st); } catch (e) { console.error(e); } }); }
        function feature(f) { return EB.hasFeature(st.version, f); }

        // ── salud, PIN y estado del update ──

        function renderHealth() {
            EBUi.patch($('chips'), EB.benchChips(st.health).map(function (c) {
                return '<span class="mchip ' + c.level + '" title="' + esc(c.label) + '"><i class="ti ti-' + c.icon + '" aria-hidden="true"></i><b>' +
                       esc(c.value) + '</b> ' + esc(c.label) + '</span>';
            }).join('') + EB.wifiChipHtml(st.wifi) + pinHtml());
            renderUpdState();
        }

        function pinHtml() {
            var u = st.update;
            return u && u.pin ? '<span class="mchip pin" title="Fijo en esta rama: el update automático no lo toca"><i class="ti ti-pin" aria-hidden="true"></i>' +
                                esc(u.pin) + '</span>' : '';
        }

        // Texto del estado del último update ('' si no hay nada que decir) y si es malo.
        function updText() {
            var s = st.update && st.update.status;
            if (!s) return null;
            if (s.state === 'running') return {text: 'Actualizando…', bad: false};
            if (s.state === 'rolled_back' || s.state === 'failed') {
                return {text: s.state === 'failed' ? 'El último update falló' : 'El último update volvió atrás', bad: true, title: s.message || ''};
            }
            if (s.warning) return {text: 'Update con avisos', bad: true, title: s.warning};
            return null;
        }

        function renderUpdState() {
            var el = $('upd'), u = updText();
            el.className = 'upd-state' + (u && u.bad ? ' bad' : '');
            el.textContent = u ? u.text : '';
            el.title = (u && u.title) || '';
        }

        // ── ubicación (automática por IP o fijada a mano) ──

        function renderLocation() {
            var v = EB.locationView(st.location), b = $('loc');
            b.classList.remove('hidden');
            b.classList.toggle('empty', !v);
            b.classList.toggle('stale', !!(v && v.stale));
            b.title = v ? v.title + (v.source === 'manual' ? '\nClick: cambiarla o volver a la automática' : '\nClick: fijarla a mano')
                        : 'Sin ubicación (geolocalización desactivada o sin red): agregar una';
            b.innerHTML = v ? '<i class="ti ti-' + v.icon + '" aria-hidden="true"></i>' + esc(v.label) +
                              '<span class="loc-src">' + (v.source === 'manual' ? 'manual' : 'auto') + '</span><i class="ti ti-pencil loc-ed" aria-hidden="true"></i>'
                            : '<i class="ti ti-plus" aria-hidden="true"></i>ubicación';
        }
        $('loc').addEventListener('click', function () {
            if (EBMeta.editing()) return;
            var host = $('loc-editor'), btn = this;
            btn.classList.add('hidden');
            EBMeta.locationEditor(host, st.location, function (changed, loc) {
                host.innerHTML = '';
                if (changed) st.location = loc;
                renderLocation();
                if (changed) emit();
            });
        });

        // ── WiFi del banco (api/wifi; sin dongle configurado no se muestra nada) ──
        // Un controlador por lugar donde se muestra: el menú de la cabecera (se abre con el chip) y, en la
        // página del bench del master, el panel de la pestaña WiFi (siempre abierto).

        function wifiPost(body, path) {
            return EBAuth.fetch(path || 'api/wifi', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})
                .then(function (r) { return r.json().then(function (d) { return [r.status, d]; }); });
        }

        // POST con la confirmación del 423 (placa reservada por otro) y el reintento con force.
        function wifiSend(body, path) {
            return wifiPost(body, path).then(function (res) {
                if (res[0] !== 423) return res;
                if (!confirm(EB.errorText(res[1], res[0]) + '\n\n¿Cambiar el WiFi igual?')) return null;
                body.force = true;
                return wifiPost(body, path);
            });
        }

        function loadWifi() {
            if (feature('wifi') === false) { st.wifi = null; renderWifi(); return Promise.resolve(); }
            return getJson('api/wifi').then(function (w) { st.wifi = w; renderWifi(); }, function () { st.wifi = null; renderWifi(); });
        }

        var wifiCtls = [];

        function wifiController(menu, inline) {
            var c = {menu: menu, inline: inline, hours: 8, mode: 'menu', degradeMac: null};

            c.open = function () { return inline || !menu.classList.contains('hidden'); };
            c.draw = function () {
                c.empty = !EB.wifiView(st.wifi);
                if (c.empty) {
                    if (inline) menu.innerHTML = '<div class="wm-empty">' + (st.version ? 'Este bench no tiene WiFi del banco (sin dongle USB para las placas).' : 'Leyendo el bench…') + '</div>';
                    else menu.classList.add('hidden');
                    return;
                }
                if (c.mode === 'menu' && st.wifi.configured === false) c.mode = 'config';
                menu.innerHTML = EB.wifiMenuHtml(st.wifi, c.hours, null, c.mode, c.degradeMac);
            };
            // Con un formulario abierto no se re-renderiza: se perdería lo escrito.
            c.refresh = function () {
                if (!c.open()) return;
                if (!EB.wifiView(st.wifi) || c.empty) { c.draw(); return; }      // sin WiFi, o recién llegó
                if (!wifiBusy && c.mode === 'menu' && st.wifi.configured !== false) c.draw();
            };

            function done(res, errEl, failMsg) {
                if (!res) { if (errEl) errEl.textContent = ''; return; }
                if (res[0] >= 400) {
                    if (errEl) errEl.textContent = EB.errorText(res[1], res[0]);
                    else alert(failMsg + ': ' + EB.errorText(res[1], res[0]));
                    return;
                }
                st.wifi = res[1];
                c.mode = 'menu';
                c.draw();
                if (st.wifi.warning) alert(st.wifi.warning);
            }
            function run(p, errEl, failMsg) {
                wifiBusy = true;
                return p.then(function (res) { done(res, errEl, failMsg); })
                    .catch(function () { if (errEl) errEl.textContent = 'Error de conexión'; else alert(failMsg + ': error de conexión'); })
                    .then(function () { wifiBusy = false; renderWifi(); });
            }

            function save() {
                var v = {ssid: menu.querySelector('[name=ssid]').value, password: menu.querySelector('[name=password]').value,
                         channel: menu.querySelector('[name=channel]').value};
                var errEl = menu.querySelector('[data-err]');
                var err = EB.wifiConfigCheck(v, !!(st.wifi && st.wifi.configured));
                if (err) { errEl.textContent = err; return; }
                var body = Object.assign(lockPair(), {ssid: v.ssid, channel: +v.channel});
                if (v.password) body.password = v.password;
                errEl.textContent = 'Guardando…';
                run(wifiSend(body, 'api/wifi/config'), errEl);
            }

            function degradeSave() {
                var q = function (n) { return menu.querySelector('[name=' + n + ']').value; };
                var v = {delay_ms: q('delay_ms'), jitter_ms: q('jitter_ms'), loss_pct: q('loss_pct'), rate_kbit: q('rate_kbit')};
                var errEl = menu.querySelector('[data-err]');
                var err = EB.wifiDegradeCheck(v);
                if (err) { errEl.textContent = err; return; }
                var body = Object.assign(lockPair(), {action: 'set', mac: c.degradeMac, for_s: +q('for_min') * 60,
                    delay_ms: +v.delay_ms || 0, jitter_ms: +v.jitter_ms || 0, loss_pct: +v.loss_pct || 0, rate_kbit: +v.rate_kbit || 0});
                errEl.textContent = 'Aplicando…';
                run(wifiSend(body, 'api/wifi/degrade'), errEl);
            }

            menu.addEventListener('click', function (e) {
                // Los botones redibujan el menú: el que se tocó queda fuera de la página y el "click afuera"
                // lo tomaría como afuera y cerraría el menú. Un click adentro no sigue de largo.
                e.stopPropagation();
                var b = e.target.closest('button');
                if (!b || wifiBusy) return;
                if (b.dataset.pick) { c.hours = +b.dataset.pick; c.draw(); return; }
                if (b.dataset.cfg) { c.mode = 'config'; c.draw(); return; }
                if (b.dataset.degrade) { c.mode = 'degrade'; c.degradeMac = b.dataset.degrade; c.draw(); return; }
                if (b.dataset.apply) { degradeSave(); return; }
                if (b.dataset.undegrade) {
                    run(wifiSend(Object.assign(lockPair(), {action: 'clear', mac: b.dataset.undegrade}), 'api/wifi/degrade'), null,
                        'No se pudo quitar la degradación');
                    return;
                }
                if (b.dataset.cancel) { c.mode = 'menu'; c.draw(); return; }
                if (b.dataset.save) { save(); return; }
                if (b.dataset.act) {
                    var body = lockPair();
                    if (b.dataset.act === 'on') body.for_s = +(b.dataset.hours || c.hours) * 3600;
                    body.action = b.dataset.act;
                    run(wifiSend(body), null, 'No se pudo cambiar el WiFi');
                }
            });
            wifiCtls.push(c);
            return c;
        }

        var headWifi = wifiController($('wifi-menu'), false);

        function renderWifi() {
            renderHealth();
            wifiCtls.forEach(function (c) { c.refresh(); });
        }

        $('chips').addEventListener('click', function (e) {
            if (!e.target.closest('#wifi-chip')) return;
            var menu = headWifi.menu;
            var open = menu.classList.toggle('hidden') === false;
            if (open) {
                headWifi.hours = 8;
                headWifi.mode = st.wifi && st.wifi.configured === false ? 'config' : 'menu';
                headWifi.draw();
                if (headWifi.mode === 'menu') loadWifi();
            }
        });
        document.addEventListener('click', function (e) {
            if (!e.target.closest('[data-b="wifi-menu"]') && !e.target.closest('#wifi-chip')) {
                headWifi.menu.classList.add('hidden');
                headWifi.mode = 'menu';
            }
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') { headWifi.menu.classList.add('hidden'); headWifi.mode = 'menu'; }
        });

        // ── Mantenimiento: actualizar y liberar espacio (raras y que interrumpen: van en un menú) ──

        $('maint').addEventListener('click', function () {
            EBUi.menu(this, [
                {id: 'update', icon: 'download', label: 'Actualizar el bench…', hint: 'Reinicia las sesiones de las placas'},
                {id: 'cleanup', icon: 'eraser', label: 'Liberar espacio…', hint: 'Sesiones de log y flasheos viejos'}
            ], function (id) { if (id === 'update') askUpdate(); else askCleanup(); });
        });

        function askUpdate() {
            var busy = EB.busyBoards(devices());
            var u = st.update, version = st.version && st.version.version;
            var html = '<div>Versión actual <b>' + esc(version || '?') + '</b>' +
                       (u && u.pin ? ' · fijo en <b>' + esc(u.pin) + '</b>' : ' · sigue los releases') + '</div>' +
                       '<label>Rama, tag o commit<input name="ref" placeholder="vacío = último release" autocomplete="off" value="' +
                       esc((u && u.pin) || '') + '"></label>' +
                       '<div class="note">Con una ref queda fijo ahí. Vacío vuelve a seguir los releases.</div>' +
                       (busy.length ? '<div class="warn-box"><b>Se reinician las sesiones de estas placas en uso:</b><ul>' +
                                      busy.map(function (x) { return '<li><b>' + esc(x.name) + '</b>: ' + esc(x.why) + '</li>'; }).join('') +
                                      '</ul></div>' : '<div class="note">Ninguna placa en uso.</div>');
            EBUi.modal({title: 'Actualizar ' + ((st.version && st.version.name) || 'el bench'), html: html,
                        actions: [{id: 'cancel', label: 'Cancelar'}, {id: 'go', label: 'Actualizar', icon: 'download', primary: true}],
                        onAction: function (id, m) {
                            if (id !== 'go') return;
                            var ref = m.body.querySelector('[name=ref]').value.trim();
                            m.busy(true);
                            EBAuth.fetch('api/update', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                        body: JSON.stringify(ref ? {ref: ref} : {})})
                                .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(EB.errorText(d, r.status)); }); })
                                .then(function () {
                                    m.close();
                                    $('upd').textContent = 'Actualizando…';
                                    loadUpdate();
                                })
                                .catch(function (e) { m.busy(false); m.error('No se pudo actualizar: ' + e.message); });
                            return false;
                        }});
        }

        // Liberar espacio (cleanup.py): días → vista previa (GET) → borrar (POST). La sesión en curso y el último
        // flasheo de cada placa quedan siempre.
        function askCleanup() {
            var plan = null;
            var html = '<label>Borrar lo que tenga más de (días)<input name="days" type="number" min="1" value="14"></label>' +
                       '<div class="note">La sesión en curso y el último flasheo de cada placa quedan siempre.</div>' +
                       '<div data-preview></div>';
            var m = EBUi.modal({title: 'Liberar espacio', html: html,
                actions: [{id: 'cancel', label: 'Cancelar'}, {id: 'preview', label: 'Ver qué se borra', primary: true},
                          {id: 'go', label: 'Borrar', icon: 'trash', danger: true}],
                onAction: function (id, m) {
                    var days = parseInt(m.body.querySelector('[name=days]').value, 10);
                    if (id === 'preview') {
                        if (!(days >= 1)) { m.error('Tiene que ser un número de días, 1 o más.'); return false; }
                        m.error('');
                        getJson('api/bench/cleanup?days=' + days).then(function (p) {
                            plan = p.sessions.count || p.jobs.count ? {days: days} : null;
                            m.body.querySelector('[data-preview]').innerHTML = plan
                                ? '<div class="warn-box">Se borran, de más de ' + days + ' días:<ul><li>' + p.sessions.count + ' sesiones de log (' +
                                  esc(EB.fmtBytes(p.sessions.bytes)) + ')</li><li>' + p.jobs.count + ' flasheos (' + esc(EB.fmtBytes(p.jobs.bytes)) +
                                  ')</li></ul>Total <b>' + esc(EB.fmtBytes(p.total_bytes)) + '</b>. No se puede deshacer.</div>'
                                : '<div class="note">Nada para borrar de más de ' + days + ' días.</div>';
                            m.box.querySelector('[data-id=go]').disabled = !plan;
                        }, function (e) { m.error('No se pudo calcular: ' + e.message); });
                        return false;
                    }
                    if (id !== 'go' || !plan) return id === 'go' ? false : undefined;
                    m.busy(true);
                    EBAuth.fetch('api/bench/cleanup', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                                       body: JSON.stringify({days: plan.days})})
                        .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(EB.errorText(d, r.status)); return d; }); })
                        .then(function (d) {
                            m.body.innerHTML = '<div>Liberados <b>' + esc(EB.fmtBytes(d.freed_bytes)) + '</b> (' + d.sessions.count + ' sesiones, ' +
                                               d.jobs.count + ' flasheos).</div>' +
                                               (d.errors && d.errors.length ? '<div class="warn-box">' + d.errors.length + ' no se pudieron borrar: ' +
                                                                              esc(d.errors[0].error) + '</div>' : '');
                            m.box.querySelector('.ui-modal-acts').innerHTML = '<button class="pill" data-id="cancel">Cerrar</button>';
                            loadHealth();
                        })
                        .catch(function (e) { m.busy(false); m.error('No se pudo liberar espacio: ' + e.message); });
                    return false;
                }});
            m.box.querySelector('[data-id=go]').disabled = true;
        }

        // ── datos ──

        function loadHealth() {
            return getJson('api/bench/health').then(function (h) { st.health = h; renderHealth(); emit(); }).catch(function () {});
        }
        function loadUpdate() {
            return getJson('api/update').then(function (u) { st.update = u; renderHealth(); emit(); }).catch(function () {});
        }

        function refresh() {
            var v = getJson('api/version').then(function (v) {
                st.version = v;
                $('name').textContent = v.name || 'bench';
                $('sub').textContent = 'Versión ' + v.version;
                // Bench sin `location` en /api/version (anterior a 0.41): sin el botón.
                if ('location' in v && !EBMeta.editing()) { st.location = v.location || null; renderLocation(); }
                if (opts.onVersion) opts.onVersion(v);
                emit();
            }).catch(function () {});
            // wifi después de la versión: con `features` no se pide a un bench que no lo tiene
            return Promise.all([v.then(loadWifi), loadHealth(), loadUpdate()]);
        }

        refresh();
        setInterval(refresh, opts.poll || 15000);

        return {
            refresh: refresh, askUpdate: askUpdate, askCleanup: askCleanup, updText: updText,
            wifiPanel: function (host) { host.classList.add('wifi-menu', 'inline'); var c = wifiController(host, true); c.draw(); return c; },
            version: function () { return st.version; }, update: function () { return st.update; },
            health: function () { return st.health; }, wifi: function () { return st.wifi; },
            on: function (fn) { listeners.push(fn); }
        };
    }

    window.EBBench = {mount: mount};
})();
