/*
 * ui.js — piezas de DOM compartidas por el bench, el monitor y bench-master (que lo sirve en /shared/ui.js):
 * un menú desplegable anclado a un botón, un modal propio (en vez de prompt/confirm/alert: andan mal en el
 * celular y a través del proxy) y copiar al portapapeles.
 */
(function () {
    'use strict';
    var esc = function (s) { return window.EB ? EB.escapeHtml(s) : String(s); };
    var openMenu = null;

    function closeMenu() {
        if (openMenu) { openMenu.remove(); openMenu = null; }
    }

    /*
     * Menú bajo `anchor`. items: [{id, label, icon, danger, hint, disabled}] o '-' (separador).
     * onPick(id) al elegir. Click afuera o Esc lo cierran.
     */
    function menu(anchor, items, onPick) {
        var again = openMenu && openMenu._anchor === anchor;
        closeMenu();
        if (again) return;
        var m = document.createElement('div');
        m.className = 'ui-menu';
        m.setAttribute('role', 'menu');
        m._anchor = anchor;
        m.innerHTML = items.map(function (it) {
            if (it === '-') return '<div class="ui-menu-sep"></div>';
            return '<button role="menuitem" data-id="' + esc(it.id) + '" class="' + (it.danger ? 'danger' : '') + '"' +
                   (it.disabled ? ' disabled' : '') + (it.title ? ' title="' + esc(it.title) + '"' : '') + '>' +
                   (it.icon ? '<i class="ti ti-' + esc(it.icon) + '" aria-hidden="true"></i>' : '') +
                   '<span>' + esc(it.label) + (it.hint ? '<small>' + esc(it.hint) + '</small>' : '') + '</span></button>';
        }).join('');
        document.body.appendChild(m);
        var r = anchor.getBoundingClientRect(), w = m.offsetWidth;
        var left = Math.min(Math.max(8, r.right - w), window.innerWidth - w - 8);
        m.style.left = (left + window.scrollX) + 'px';
        m.style.top = (r.bottom + window.scrollY + 6) + 'px';
        m.addEventListener('click', function (e) {
            e.stopPropagation();
            var b = e.target.closest('button[data-id]');
            if (!b || b.disabled) return;
            closeMenu();
            onPick(b.dataset.id);
        });
        openMenu = m;
        var first = m.querySelector('button:not([disabled])');
        if (first) first.focus();
    }

    document.addEventListener('click', function (e) {
        if (openMenu && !openMenu.contains(e.target) && !openMenu._anchor.contains(e.target)) closeMenu();
    });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeMenu(); });
    window.addEventListener('resize', closeMenu);

    /*
     * Modal. opts: {title, html (el cuerpo), actions: [{id, label, primary, danger}], onAction(id, box)}.
     * onAction devuelve false para dejarlo abierto (p. ej. una vista previa que se actualiza adentro).
     * Devuelve {box, close, body}. Esc o el fondo lo cierran (onAction('cancel')).
     */
    function modal(opts) {
        closeMenu();
        var wrap = document.createElement('div');
        wrap.className = 'ui-modal';
        wrap.innerHTML = '<div class="ui-modal-box" role="dialog" aria-modal="true" aria-label="' + esc(opts.title) + '">' +
            '<div class="ui-modal-h"><b>' + esc(opts.title) + '</b><button class="icon-btn" data-id="cancel" aria-label="Cerrar"><i class="ti ti-x"></i></button></div>' +
            '<div class="ui-modal-body"></div>' +
            '<div class="ui-modal-err" aria-live="polite"></div>' +
            '<div class="ui-modal-acts">' + (opts.actions || []).map(function (a) {
                return '<button class="pill' + (a.primary ? ' accent' : '') + (a.danger ? ' danger' : '') + '" data-id="' + esc(a.id) + '">' +
                       (a.icon ? '<i class="ti ti-' + esc(a.icon) + '" aria-hidden="true"></i>' : '') + esc(a.label) + '</button>';
            }).join('') + '</div></div>';
        var body = wrap.querySelector('.ui-modal-body');
        body.innerHTML = opts.html || '';
        document.body.appendChild(wrap);
        function close() { wrap.remove(); document.removeEventListener('keydown', onKey); }
        function act(id) {
            var keep = opts.onAction ? opts.onAction(id, api) : undefined;
            if (keep !== false || id === 'cancel') close();
        }
        function onKey(e) { if (e.key === 'Escape') act('cancel'); }
        document.addEventListener('keydown', onKey);
        wrap.addEventListener('click', function (e) {
            if (e.target === wrap) { act('cancel'); return; }
            var b = e.target.closest('[data-id]');
            if (b && !b.disabled) act(b.dataset.id);
        });
        var api = {box: wrap, body: body, close: close,
                   error: function (msg) { wrap.querySelector('.ui-modal-err').textContent = msg || ''; },
                   busy: function (on) { wrap.querySelectorAll('.ui-modal-acts button').forEach(function (b) { b.disabled = !!on; }); }};
        var f = body.querySelector('input, select, textarea') || wrap.querySelector('.ui-modal-acts .accent');
        if (f) f.focus();
        return api;
    }

    // Copiar: portapapeles, o un modal con el texto seleccionado si el navegador no deja (http sin localhost).
    function copy(text, btn) {
        function ok() {
            if (!btn) return;
            var old = btn.innerHTML;
            btn.innerHTML = '<i class="ti ti-check"></i>';
            setTimeout(function () { btn.innerHTML = old; }, 1500);
        }
        function fallback() {
            var m = modal({title: 'Copiar', html: '<textarea class="ui-copy" rows="6" readonly>' + esc(text) + '</textarea>',
                           actions: [{id: 'cancel', label: 'Cerrar'}]});
            var ta = m.body.querySelector('textarea');
            ta.focus(); ta.select();
        }
        if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(ok, fallback);
        else fallback();
    }

    /*
     * patch(el, html): como el.innerHTML = html, pero toca solo lo que cambió. Los polls vuelven a dibujar cards, filas,
     * KPIs y la matriz cada pocos segundos: con innerHTML el elemento bajo el mouse se reemplazaba y el resaltado del
     * hover parpadeaba (y un menú abierto quedaba anclado a un botón que ya no existía). Acá los nodos se reusan: se
     * actualizan textos y atributos, y los hijos se emparejan por clave (data-key, id, o data-bench + data-tty de una
     * placa) o, si no tienen, por posición. Los controles de formulario conservan su valor.
     */
    function nodeKey(n) {
        if (n.nodeType !== 1) return null;
        var k = n.getAttribute('data-key') || n.id;
        if (k) return k;
        var tty = n.getAttribute('data-tty');
        return tty ? (n.getAttribute('data-bench') || '') + '/' + tty : null;
    }

    function sameNode(a, b) {
        if (a.nodeType !== b.nodeType) return false;
        return a.nodeType !== 1 || (a.tagName === b.tagName && nodeKey(a) === nodeKey(b));
    }

    function morph(a, b) {
        if (a.nodeType !== 1) {
            if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
            return;
        }
        var i, at;
        for (i = a.attributes.length - 1; i >= 0; i--) {
            at = a.attributes[i];
            if (!b.hasAttribute(at.name)) a.removeAttribute(at.name);
        }
        for (i = 0; i < b.attributes.length; i++) {
            at = b.attributes[i];
            if (a.getAttribute(at.name) !== at.value) a.setAttribute(at.name, at.value);
        }
        if (/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return;
        morphChildren(a, b);
    }

    function morphChildren(from, to) {
        var a = from.firstChild, b = to.firstChild;
        while (b) {
            var nextB = b.nextSibling;
            if (a && sameNode(a, b)) {
                morph(a, b);
                a = a.nextSibling;
            } else {
                var k = nodeKey(b), found = null;
                if (k) for (var c = a; c; c = c.nextSibling) if (sameNode(c, b)) { found = c; break; }
                if (found) { from.insertBefore(found, a); morph(found, b); }
                else from.insertBefore(b, a);
            }
            b = nextB;
        }
        while (a) { var n = a.nextSibling; from.removeChild(a); a = n; }
    }

    function patch(el, html) {
        if (!el) return;
        var t = document.createElement('template');
        t.innerHTML = html;
        morphChildren(el, t.content);
    }

    /*
     * Avisos dentro de la página: lo que se usa cuando el navegador no deja notificaciones del sistema (la Notification
     * API solo existe en HTTPS o localhost; el master por http://sensibox no la tiene). Una tarjeta arriba a la derecha
     * (click: lleva a `href`; se va sola a los 30 s o con la ✕), "(N)" en el título de la pestaña hasta que se la mire, y
     * un sonido corto. El sonido necesita que el usuario haya tocado algo antes (lo habilita `unlockSound`, que se
     * llama desde el click del interruptor de avisos).
     */
    var toastBox = null, unseen = 0, baseTitle = null, audio = null;

    function unlockSound() {
        try {
            audio = audio || new (window.AudioContext || window.webkitAudioContext)();
            if (audio.state === 'suspended') audio.resume();
        } catch (e) { audio = null; }
    }

    function beep() {
        if (!audio) return;
        try {
            var o = audio.createOscillator(), g = audio.createGain(), t = audio.currentTime;
            o.frequency.value = 880;
            g.gain.setValueAtTime(0.0001, t);
            g.gain.exponentialRampToValueAtTime(0.15, t + 0.02);
            g.gain.exponentialRampToValueAtTime(0.0001, t + 0.25);
            o.connect(g); g.connect(audio.destination);
            o.start(t); o.stop(t + 0.3);
        } catch (e) { /* sin sonido */ }
    }

    function syncTitle() {
        if (baseTitle === null) baseTitle = document.title.replace(/^\(\d+\) /, '');
        document.title = (unseen ? '(' + unseen + ') ' : '') + baseTitle;
    }

    function pageNotify(title, body, href) {
        if (!toastBox) {
            toastBox = document.createElement('div');
            toastBox.className = 'ui-toasts';
            toastBox.setAttribute('aria-live', 'polite');
            document.body.appendChild(toastBox);
        }
        var t = document.createElement(href ? 'a' : 'div');
        t.className = 'ui-toast';
        if (href) t.href = href;
        t.innerHTML = '<i class="ti ti-bell-ringing" aria-hidden="true"></i><span><b>' + esc(title) + '</b>' +
                      (body ? '<small>' + esc(body) + '</small>' : '') + '</span>' +
                      '<button class="icon-btn" aria-label="Cerrar"><i class="ti ti-x"></i></button>';
        t.querySelector('button').onclick = function (e) { e.preventDefault(); e.stopPropagation(); t.remove(); };
        toastBox.insertBefore(t, toastBox.firstChild);
        while (toastBox.children.length > 5) toastBox.lastChild.remove();
        setTimeout(function () { t.remove(); }, 30000);
        if (document.hidden || !document.hasFocus()) { unseen++; syncTitle(); }
        beep();
    }

    function onSeen() { if (unseen) { unseen = 0; syncTitle(); } }
    window.addEventListener('focus', onSeen);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) onSeen(); });

    /*
     * Click en una fila con data-href (la tabla de placas): navega como un link. Con Ctrl/⌘/Shift o el botón del medio,
     * en otra pestaña. No hace nada si el click fue en un link o botón de la fila, o si se estaba seleccionando texto.
     * Devuelve true si se ocupó.
     */
    function rowLink(e) {
        var tr = e.target.closest && e.target.closest('[data-href]');
        if (!tr || e.target.closest('a, button, input, select, textarea, .lock, .prop-chip')) return false;
        if (window.getSelection && String(window.getSelection())) return false;
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.button === 1) window.open(tr.dataset.href, '_blank');
        else location.href = tr.dataset.href;
        return true;
    }
    document.addEventListener('auxclick', function (e) { if (e.button === 1 && e.target.closest && e.target.closest('tr[data-href]')) rowLink(e); });

    window.EBUi = {menu: menu, closeMenu: closeMenu, modal: modal, copy: copy, patch: patch, rowLink: rowLink,
                   pageNotify: pageNotify, unlockSound: unlockSound};
})();
