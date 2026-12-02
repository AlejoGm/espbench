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

    window.EBUi = {menu: menu, closeMenu: closeMenu, modal: modal, copy: copy};
})();
