/*
 * nav.js — navegación de la app de bench-master (D14, window.EBNav): rutas, menú lateral y migas.
 *
 * Rutas de la app (el master en la raíz del host):
 *   /                    Placas (todas)          /benches             lista de benches
 *   /benches/<n>         un bench (?tab=)        /benches/<n>/<tty>   el monitor de una placa
 *   /reservas  /alertas  /ajustes  /perfil (se llega por el chip de usuario del pie del menú)
 *
 * Lo sin DOM (route, hrefs, migas, el HTML del menú) se testea con node (tests/js/test_nav.js). mount()
 * pone el menú en la página. En la Pi (dashboard de respaldo, sin master) route() da null: device.html
 * carga este archivo igual y no dibuja nada.
 */
(function (root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.EBNav = factory();
})(this, function () {
    'use strict';

    var ITEMS = [
        {id: 'placas', label: 'Placas', icon: 'cpu', href: '/'},
        {id: 'benches', label: 'Benches', icon: 'server-2', href: '/benches'},
        {id: 'reservas', label: 'Reservas', icon: 'lock', href: '/reservas'},
        {id: 'alertas', label: 'Alertas', icon: 'bell', href: '/alertas'},
        {id: 'ajustes', label: 'Ajustes', icon: 'settings', href: '/ajustes'}
    ];

    // Pestañas de la página de un bench (?tab=; sin tab, Resumen).
    var BENCH_TABS = [
        ['resumen', 'Resumen', 'info-circle'], ['placas', 'Placas', 'cpu'], ['wifi', 'WiFi', 'wifi'],
        ['propiedades', 'Propiedades', 'tags'], ['mantenimiento', 'Mantenimiento', 'tools']
    ];

    function esc(s) {
        return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function dec(s) {
        try { return decodeURIComponent(s); } catch (e) { return s; }
    }

    /*
     * Qué página de la app es `pathname` → {page, item, bench, tty}, o null si no es de la app (la Pi).
     * page: placas | benches | bench | monitor | reservas | alertas | ajustes; item: la entrada del menú.
     */
    function route(pathname) {
        var p = String(pathname || '');
        if (p === '/' || p === '/index.html') return {page: 'placas', item: 'placas', bench: null, tty: null};
        var m = /^\/(reservas|alertas|ajustes)\/?$/.exec(p);
        if (m) return {page: m[1], item: m[1], bench: null, tty: null};
        if (/^\/perfil\/?$/.test(p)) return {page: 'perfil', item: 'perfil', bench: null, tty: null};
        if (/^\/benches\/?$/.test(p)) return {page: 'benches', item: 'benches', bench: null, tty: null};
        m = /^\/benches\/([^/]+)\/?$/.exec(p);
        if (m) return {page: 'bench', item: 'benches', bench: dec(m[1]), tty: null};
        m = /^\/benches\/([^/]+)\/([^/]+)$/.exec(p);
        if (m) return {page: 'monitor', item: 'benches', bench: dec(m[1]), tty: dec(m[2])};
        return null;
    }

    function benchHref(bench, tab) {
        return '/benches/' + encodeURIComponent(bench) + (tab && tab !== 'resumen' ? '?tab=' + encodeURIComponent(tab) : '');
    }

    // El monitor de una placa adentro de la app; con un evento ({cursor, type}) abre el visor en ese punto.
    function monitorHref(bench, tty, ev) {
        var h = '/benches/' + encodeURIComponent(bench) + '/' + encodeURIComponent(tty);
        if (ev && ev.cursor) {
            h += '?at=' + encodeURIComponent(ev.cursor) +
                 (ev.type ? '&ev=' + encodeURIComponent(String(ev.type).replace(/[^\w-]/g, '')) : '');
        }
        return h;
    }

    // Pestaña de un bench desde ?tab= (una que no existe: Resumen).
    function benchTab(search) {
        var t = null;
        try { t = new URLSearchParams(search || '').get('tab'); } catch (e) { t = null; }
        return BENCH_TABS.some(function (x) { return x[0] === t; }) ? t : 'resumen';
    }

    /*
     * Migas de la página: [{label, href}] (la última sin href: es donde estás). `label`: el nombre de la
     * placa en el monitor (si no, el tty).
     */
    function crumbs(r, label) {
        if (!r) return [];
        if (r.page === 'bench') return [{label: 'Benches', href: '/benches'}, {label: r.bench, href: null}];
        if (r.page === 'monitor') {
            return [{label: 'Benches', href: '/benches'}, {label: r.bench, href: benchHref(r.bench, 'placas')},
                    {label: label || r.tty, href: null}];
        }
        if (r.page === 'perfil') return [{label: 'Perfil', href: null}];
        var it = ITEMS.filter(function (i) { return i.id === r.item; })[0];
        return it ? [{label: it.label, href: null}] : [];
    }

    function crumbsHtml(list) {
        return '<nav class="crumbs" aria-label="Dónde estás">' + list.map(function (c, i) {
            var sep = i ? '<i class="ti ti-chevron-right" aria-hidden="true"></i>' : '';
            return sep + (c.href ? '<a href="' + esc(c.href) + '">' + esc(c.label) + '</a>'
                                 : '<span class="cur" aria-current="page">' + esc(c.label) + '</span>');
        }).join('') + '</nav>';
    }

    // Menú lateral. badges: {alertas: 3} (0 o nada: sin número).
    function sidebarHtml(active, badges) {
        badges = badges || {};
        return '<a class="nav-brand" href="/" title="Bench Master"><i class="ti ti-topology-star-3" aria-hidden="true"></i><span>Bench Master</span></a>' +
            ITEMS.map(function (it) {
                var n = badges[it.id];
                return '<a class="nav-item' + (it.id === active ? ' on' : '') + '" href="' + it.href + '"' +
                       (it.id === active ? ' aria-current="page"' : '') + ' title="' + esc(it.label) + '" data-nav="' + it.id + '">' +
                       '<i class="ti ti-' + it.icon + '" aria-hidden="true"></i><span class="lbl">' + esc(it.label) + '</span>' +
                       '<b class="nav-badge">' + (n ? esc(n > 99 ? '99+' : n) : '') + '</b></a>';
            }).join('') +
            '<div class="nav-foot"><span class="eb-user-slot" data-eb-user></span>' +       // quién soy (auth.js, F1)
            '<button class="icon-btn" data-theme-toggle aria-label="Cambiar tema"><i class="ti ti-moon"></i></button></div>';
    }

    // ── DOM ──

    // Pone el menú lateral (una vez). r: route(location.pathname); sin ruta de la app, nada.
    function mount(r) {
        if (typeof document === 'undefined' || !r || document.querySelector('.app-nav')) return null;
        var nav = document.createElement('nav');
        nav.className = 'app-nav';
        nav.setAttribute('aria-label', 'Bench Master');
        nav.innerHTML = sidebarHtml(r.item);
        document.body.insertBefore(nav, document.body.firstChild);
        document.body.classList.add('with-nav');
        if (window.EBTheme) EBTheme.sync();
        if (window.EBAuth && EBAuth.mountWho) EBAuth.mountWho();
        return nav;
    }

    function setBadge(id, n) {
        if (typeof document === 'undefined') return;
        var b = document.querySelector('.app-nav [data-nav="' + id + '"] .nav-badge');
        if (b) b.textContent = n ? (n > 99 ? '99+' : String(n)) : '';
    }

    return {
        ITEMS: ITEMS, BENCH_TABS: BENCH_TABS, route: route, benchHref: benchHref, monitorHref: monitorHref,
        benchTab: benchTab, crumbs: crumbs, crumbsHtml: crumbsHtml, sidebarHtml: sidebarHtml,
        mount: mount, setBadge: setBadge
    };
});
