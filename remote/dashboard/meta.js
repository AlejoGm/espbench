/*
 * meta.js — editores de la nota y las propiedades de una placa (window.EBMeta),
 * compartidos por index.html (cards) y device.html (header), y de la ubicación del
 * bench (header de index.html). La lógica sin DOM (chips, validación, qué cambió)
 * está en espbench.js; acá solo se arma DOM.
 *
 * Escrituras por EBAuth.fetch: PATCH api/devices/{mac} {note | props | ack (+ ack_note), user},
 * POST api/properties/{cat}/values (valor nuevo) y PATCH api/bench {location} (override manual).
 * `user` = el lock_user recordado (eb.lockUser); sin él, el server pone el host del pedido.
 *
 * EBMeta es el del bench de la página (URLs relativas). bench-master edita placas de varios benches en la
 * misma página: EBMeta.forBench('/bench/<n>/', fetcher) da otro con las URLs y el catálogo de ese bench
 * (fetcher: el EBAuth.fetch con el token de ese bench). editing() y cancel() son de todos.
 */
(function () {
    'use strict';
    var esc = EB.escapeHtml;
    var open = 0;               // editores abiertos (de cualquier bench): las páginas no re-renderizan mientras tanto
    var closers = [];           // done(false) de cada editor abierto: cancel() los cierra

    function track(done) {
        open++;
        var closed = false;
        var close = function (changed) {
            if (closed) return;
            closed = true;
            open--;
            closers.splice(closers.indexOf(close), 1);
            done(changed);
        };
        closers.push(close);
        return close;
    }

    // Cierra los editores abiertos como si se cancelaran (p. ej. click fuera del popover del monitor).
    function cancel() {
        closers.slice().forEach(function (c) { c(false); });
    }

    function make(base, fetcher) {
        base = base || '';
        var catalog = null;         // GET api/properties (null: todavía no, o bench sin propiedades)
        var catalogP = null;
        var catalogStatus = null;   // HTTP de api/properties: 404 = bench viejo, sin nota ni propiedades (EB.metaSupported)

        function loadCatalog(force) {
            if (catalogP && !force) return catalogP;
            catalogP = fetch(base + 'api/properties')
                .then(function (r) { catalogStatus = r.status; return r.ok ? r.json() : null; })
                .then(function (d) { catalog = d ? d.categories || [] : null; return catalog; })
                .catch(function () { catalogP = null; return catalog; });
            return catalogP;
        }

        function user() {
            try { return localStorage.getItem('eb.lockUser') || ''; } catch (e) { return ''; }
        }

        function send(method, url, body) {
            return (fetcher || EBAuth.fetch)(base + url, {method: method, headers: {'Content-Type': 'application/json'},
                                      body: JSON.stringify(body)})
                .then(function (r) {
                    return r.json().catch(function () { return null; }).then(function (d) {
                        if (!r.ok) throw new Error(EB.errorText(d, r.status));
                        return d;
                    });
                });
        }

        function patch(device, body) {
            var u = user();
            if (u) body.user = u;
            else body.via = 'dashboard';        // note_by = dashboard@<ip> (lo arma el server)
            return send('PATCH', 'api/devices/' + encodeURIComponent(device.mac), body);
        }

        // ACK: da por vistos los panics y reinicios de la placa hasta ahora; note = qué pasó (opcional). Promise
        // (rechaza con el error del api).
        function ack(device, note) {
            note = (note || '').trim();
            return patch(device, note ? {ack: true, ack_note: note} : {ack: true});
        }

        // ACK con un modal que pide qué pasó. Promise: true = hecho, false = cancelado (los errores quedan en el modal).
        function ackDialog(device) {
            return new Promise(function (resolve) {
                var m = EBUi.modal({
                    title: 'ACK · ' + (device.device_key || device.tty_name),
                    html: '<div>Da por vistos los panics y reinicios hasta ahora. Los contadores siguen.</div>' +
                          '<label>¿Qué pasó?<input type="text" maxlength="200" placeholder="esperado: probando OTA · bug conocido: … · atendido: …"></label>' +
                          '<div class="note">Opcional. Lo ve quien mire la placa después, en la card y en los eventos.</div>',
                    actions: [{id: 'cancel', label: 'Cancelar'}, {id: 'ack', label: 'ACK', primary: true, icon: 'checks'}],
                    onAction: function (id, api) {
                        if (id !== 'ack') { resolve(false); return; }
                        api.busy(true);
                        api.error('');
                        ack(device, api.body.querySelector('input').value).then(function () { api.close(); resolve(true); },
                            function (e) { api.busy(false); api.error(e.message || 'Error de conexión'); });
                        return false;
                    }
                });
                m.body.querySelector('input').onkeydown = function (e) {
                    if (e.key === 'Enter') m.box.querySelector('[data-id="ack"]').click();
                };
            });
        }

        // Nota: input en `host` (reemplaza lo que tenga). onDone(changed) al guardar o cancelar.
        function noteEditor(host, device, onDone) {
            var done = track(onDone || function () {});
            var life = EB.noteLifeOptions(device);
            host.innerHTML =
                '<div class="meta-edit note-edit">' +
                    '<input class="note-input" maxlength="' + EB.NOTE_MAX + '" placeholder="Nota: testeando, no tocar, dev ana…">' +
                    '<select class="note-life" title="Cuánto dura la nota">' + life.options.map(function (o) {
                        return '<option value="' + esc(o.id) + '"' + (o.id === life.def ? ' selected' : '') + '>' +
                               esc(o.label) + '</option>';
                    }).join('') + '</select>' +
                    '<button class="rename-ok" title="Guardar (Enter)">✓</button>' +
                    '<button class="rename-cancel" title="Cancelar (Esc)">✗</button>' +
                    (device.note ? '<button class="meta-btn note-clear" title="Borrar la nota">borrar</button>' : '') +
                    '<span class="meta-err"></span>' +
                '</div>';
            var inp = host.querySelector('.note-input');
            var err = host.querySelector('.meta-err');
            inp.value = device.note || '';
            inp.focus();
            inp.select();
            function save(text) {
                var c = EB.noteCheck(text);
                if (!c.ok) { err.textContent = c.error; return; }
                var when = host.querySelector('.note-life').value;
                if (c.text === (device.note || '') && (!c.text || when === life.def)) { done(false); return; }
                err.textContent = '';
                var body = {note: c.text};
                if (c.text && when !== 'cur') {
                    var extra = EB.noteLifeBody(when);
                    Object.keys(extra).forEach(function (k) { body[k] = extra[k]; });
                }
                patch(device, body).then(function () { done(true); })
                    .catch(function (e) { err.textContent = e.message || 'Error de conexión'; });
            }
            host.querySelector('.rename-ok').onclick = function () { save(inp.value); };
            host.querySelector('.rename-cancel').onclick = function () { done(false); };
            var clear = host.querySelector('.note-clear');
            if (clear) clear.onclick = function () { save(''); };
            inp.onkeydown = function (e) {
                if (e.key === 'Enter') save(inp.value);
                if (e.key === 'Escape') done(false);
            };
        }

        // Propiedades: un panel en `host` con cada categoría (un valor: select; varios: checkboxes)
        // y "+ valor" para agregar uno nuevo al catálogo del bench.
        function propsEditor(host, device, onDone) {
            var done = track(onDone || function () {});
            var before = device.props || {};
            var selection = null;   // {cat: [ids]}: sobrevive a recargar el catálogo (valor nuevo)

            function current() {
                var sel = {};
                host.querySelectorAll('[data-cat]').forEach(function (el) {
                    var cat = el.dataset.cat;
                    sel[cat] = sel[cat] || [];
                    if (el.tagName === 'SELECT') { if (el.value) sel[cat].push(el.value); }
                    else if (el.checked) sel[cat].push(el.value);
                });
                return sel;
            }

            function render(cat) {
                if (!cat) {
                    host.innerHTML = '<div class="meta-edit props-edit"><span class="meta-err">Este bench no tiene ' +
                        'propiedades (actualizalo)</span> <button class="rename-cancel">✗</button></div>';
                    host.querySelector('.rename-cancel').onclick = function () { done(false); };
                    return;
                }
                var props = before;
                if (selection) {
                    props = {};
                    Object.keys(selection).forEach(function (k) { props[k] = selection[k]; });
                }
                var model = EB.propsEditModel(props, cat);
                host.innerHTML = '<div class="meta-edit props-edit">' + model.map(function (c) {
                    var field;
                    if (c.multi) {
                        field = c.values.map(function (v) {
                            return '<label class="prop-opt' + (v.warn ? ' prop-warn' : '') + '" title="' + esc(v.desc) + '">' +
                                   '<input type="checkbox" data-cat="' + esc(c.id) + '" value="' + esc(v.id) + '"' +
                                   (v.checked ? ' checked' : '') + '> ' + esc(v.label) + '</label>';
                        }).join('');
                    } else {
                        field = '<select data-cat="' + esc(c.id) + '"><option value="">—</option>' + c.values.map(function (v) {
                            return '<option value="' + esc(v.id) + '"' + (v.checked ? ' selected' : '') + '>' +
                                   esc(v.label) + (v.warn ? ' ⚠' : '') + '</option>';
                        }).join('') + '</select>';
                    }
                    return '<div class="prop-edit-row"><span class="prop-edit-label">' + esc(c.label) + '</span>' +
                           '<span class="prop-edit-field">' + field +
                           '<button class="meta-btn prop-new" data-new="' + esc(c.id) + '" title="Agregar un valor a ' +
                           esc(c.label) + ' (queda en el catálogo de este bench)">+ valor</button></span></div>';
                }).join('') +
                '<div class="prop-edit-actions"><button class="action-btn props-save">Guardar</button>' +
                '<button class="tool-btn props-cancel">Cancelar</button><span class="meta-err"></span></div></div>';
                var err = host.querySelector('.props-edit > .prop-edit-actions .meta-err');
                host.querySelector('.props-cancel').onclick = function () { done(false); };
                host.querySelector('.props-save').onclick = function () {
                    var body = EB.propsPatch(before, current(), cat);
                    if (!body) { done(false); return; }
                    patch(device, {props: body}).then(function () { done(true); })
                        .catch(function (e) { err.textContent = e.message || 'Error de conexión'; });
                };
                host.querySelectorAll('.prop-new').forEach(function (b) {
                    b.onclick = function () { newValue(b, b.dataset.new); };
                });
            }

            // Valor nuevo inline: id (slug) + opcional advertencia en `estado`.
            function newValue(btn, catId) {
                var row = btn.closest('.prop-edit-row');
                if (row.querySelector('.prop-new-form')) return;
                var f = document.createElement('span');
                f.className = 'prop-new-form';
                f.innerHTML = '<input placeholder="valor nuevo (ej. nb-iot)" maxlength="24">' +
                    (catId === 'estado' ? '<label class="prop-opt prop-warn" title="Advertencia: pick y ls --free no ' +
                        'eligen una placa con este estado"><input type="checkbox"> advertencia</label>' : '') +
                    '<button class="rename-ok" title="Agregar">✓</button><button class="rename-cancel">✗</button>' +
                    '<span class="meta-err"></span>';
                row.appendChild(f);
                var inp = f.querySelector('input');
                var err = f.querySelector('.meta-err');
                inp.focus();
                function add() {
                    var id = EB.propValueId(inp.value);
                    if (!id) { err.textContent = 'minúsculas, números, . _ - (hasta 24)'; return; }
                    var warn = catId === 'estado' && f.querySelector('input[type=checkbox]').checked;
                    var keep = current();
                    send('POST', 'api/properties/' + encodeURIComponent(catId) + '/values',
                         {id: id, label: inp.value.trim(), warn: warn, exclude_pick: warn})
                        .then(function () {
                            keep[catId] = (keep[catId] || []);
                            var multi = (catalog || []).some(function (c) { return c.id === catId && c.multi; });
                            keep[catId] = multi ? keep[catId].concat([id]) : [id];
                            selection = keep;
                            return loadCatalog(true);
                        })
                        .then(render)
                        .catch(function (e) { err.textContent = e.message || 'Error de conexión'; });
                }
                f.querySelector('.rename-ok').onclick = add;
                f.querySelector('.rename-cancel').onclick = function () { f.remove(); };
                inp.onkeydown = function (e) {
                    if (e.key === 'Enter') add();
                    if (e.key === 'Escape') f.remove();
                };
            }

            loadCatalog().then(render);
        }

        // Ubicación del bench (header del dashboard): override manual de la automática (geolocalización por
        // IP). PATCH api/bench {location}: un texto la fija; "" vuelve a la automática; "detectar de nuevo" (sin fija):
        // POST api/bench/location/refresh. loc: /api/version
        // location (o null). onDone(changed, location nueva) al guardar o cancelar.
        function locationEditor(host, loc, onDone) {
            var v = EB.locationView(loc);
            var saved = loc || null;
            var done = track(function (changed) { (onDone || function () {})(changed, saved); });
            host.innerHTML =
                '<div class="meta-edit bench-loc-edit">' +
                    '<input class="note-input" maxlength="' + EB.LOCATION_MAX + '" aria-label="Ubicación del bench" ' +
                    'placeholder="' + esc(v && v.source === 'auto' ? v.label + ' (automática): escribí otra para fijarla' :
                                         'Ubicación: Oficina BA, Lab Chile…') + '">' +
                    '<button class="rename-ok" title="Fijar esta ubicación (Enter)">✓</button>' +
                    '<button class="rename-cancel" title="Cancelar (Esc)">✗</button>' +
                    (v && v.source === 'manual' ? '<button class="meta-btn loc-auto" title="Sacar la fija y usar la ' +
                        'geolocalización por IP">automática</button>' :
                        '<button class="meta-btn loc-detect" title="Volver a averiguarla por la IP pública ' +
                        '(si el bench se mudó)">detectar de nuevo</button>') +
                    '<span class="meta-err"></span>' +
                '</div>';
            var inp = host.querySelector('input');
            var err = host.querySelector('.meta-err');
            inp.value = v && v.source === 'manual' ? v.label : '';
            inp.focus();
            inp.select();
            function save(text) {
                var c = EB.locationCheck(text);
                if (!c.ok) { err.textContent = c.error; return; }
                if (c.text && v && v.source === 'manual' && c.text === v.label) { done(false); return; }
                if (!c.text && !(v && v.source === 'manual')) { done(false); return; }   // nada fijo que sacar
                err.textContent = '';
                send('PATCH', 'api/bench', {location: c.text})
                    .then(function (r) { saved = r ? r.location : null; done(true); })
                    .catch(function (e) { err.textContent = e.message || 'Error de conexión'; });
            }
            host.querySelector('.rename-ok').onclick = function () { save(inp.value); };
            host.querySelector('.rename-cancel').onclick = function () { done(false); };
            var auto = host.querySelector('.loc-auto');
            if (auto) auto.onclick = function () { save(''); };
            var detect = host.querySelector('.loc-detect');
            if (detect) detect.onclick = function () {
                err.textContent = 'detectando…';
                detect.disabled = true;
                send('POST', 'api/bench/location/refresh', {})
                    .then(function (r) { saved = r ? r.location : saved; done(true); })
                    .catch(function (e) { detect.disabled = false; err.textContent = e.message || 'Error de conexión'; });
            };
            inp.onkeydown = function (e) {
                if (e.key === 'Enter') save(inp.value);
                if (e.key === 'Escape') done(false);
            };
        }

        return {
            loadCatalog: loadCatalog, catalog: function () { return catalog; },
            catalogStatus: function () { return catalogStatus; }, cancel: cancel,
            noteEditor: noteEditor, propsEditor: propsEditor, locationEditor: locationEditor,
            ack: ack, ackDialog: ackDialog, editing: function () { return open > 0; }
        };
    }

    var benches = {};
    var EBMeta = make('');
    // El de otro bench (bench-master): uno por base, con su catálogo cacheado.
    EBMeta.forBench = function (base, fetcher) {
        return benches[base] = benches[base] || make(base, fetcher);
    };
    window.EBMeta = EBMeta;
})();
