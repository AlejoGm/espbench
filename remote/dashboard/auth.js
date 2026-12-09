/*
 * auth.js — quién soy en el dashboard (window.EBAuth): usuario + clave (F1, docs/specs/bench-v3.md §4.9) o el token
 * de la API de antes.
 *
 * - Con usuarios en el bench (/api/version `users`; en bench-master, `users` o `login`): login inline (barra abajo,
 *   como la del token) con usuario y clave, guardados en localStorage `eb.auth` **por origen**: a través de
 *   bench-master todos los benches comparten origen y la misma clave sirve en todos (la lista es la misma).
 * - Sin usuarios: el token de la API como siempre (`eb.apiToken`, por bench: `eb.apiToken:/bench/<n>/`).
 * - EBAuth.fetch: escrituras con `Authorization: Bearer usuario:clave` (o el token); ante un 401 pide el login y
 *   reintenta. Además, todo `fetch` relativo de la página (las lecturas: api/devices, api/board/...) sale con el
 *   mismo Authorization si hay login: con mode required el bench no contesta sin él (D3). Un 401 de una lectura
 *   abre el login (una vez).
 * - EBAuth.wsUrl(url): con mode required, pide un ticket de un solo uso (POST api/ws-ticket) y lo agrega como
 *   `?ticket=` (el navegador no puede mandar Authorization en un WebSocket). Promise.
 * - Arriba a la derecha (o en un `[data-eb-user]` si la página lo tiene): el muñequito y el usuario, con un menú
 *   (rol, salir); sin login, "Entrar".
 *
 * La lógica sin DOM (makeAuth) se exporta para node: tests/js/test_auth.js.
 */
(function (root) {
    'use strict';

    // env: {fetch, storage, base, version(): Promise<objeto de api/version>, ask(mode): Promise<bool>, onChange(),
    //       blocked(version, response): el aviso de un bench que no acepta ninguna clave de acá (D15), o null}
    function makeAuth(env) {
        var EBl = env.EB;
        var BASE = env.base || '/';
        var TOKEN_KEY = 'eb.apiToken' + (BASE === '/' ? '' : ':' + BASE);
        var AUTH_KEY = 'eb.auth';
        var pending = null;
        var modeP = null;
        var dismissed = false;      // se canceló el login que abrió una lectura: no se vuelve a abrir solo

        function read(k) { try { return env.storage.getItem(k) || ''; } catch (e) { return ''; } }
        function write(k, v) { try { if (v) env.storage.setItem(k, v); else env.storage.removeItem(k); } catch (e) {} }

        // D15: la persona que el master (o el bench) reconoce por Tailscale, sin clave: lo que dijo api/whoami.
        var tsIdentity = null;

        function login() { return EBl.parseStoredAuth(read(AUTH_KEY)); }
        function token() { return read(TOKEN_KEY); }
        function header() { return EBl.authHeader(login(), token()); }
        function user() {
            var a = login();
            if (a) return a.user;
            return tsIdentity && tsIdentity.principal ? tsIdentity.principal : '';
        }
        // whoami sin Authorization: si dice que soy alguien por Tailscale (o por el master), ese soy (sin login).
        function setIdentity(w) {
            tsIdentity = w && w.principal && (w.via === 'tailscale' || w.via === 'master') ? w : null;
            return tsIdentity;
        }
        function identity() { return tsIdentity; }

        var versionP = null;
        function versionInfo() {
            if (!versionP) versionP = Promise.resolve().then(env.version).then(null, function () { return null; });
            return versionP;
        }
        function mode() {
            if (!modeP) modeP = versionInfo().then(EBl.authMode);
            return modeP;
        }

        // Un bench con usuarios anterior a D15 (por el master): ninguna clave de esta barra sirve. env.blocked muestra el
        // aviso de actualizarlo y no se pide nada.
        function blocked(why) {
            return versionInfo().then(function (v) { return env.blocked ? env.blocked(v, why) || null : null; });
        }

        function withAuth(opts, value) {
            var out = Object.assign({}, opts || {});
            var h = Object.assign({}, out.headers || {});
            var has = Object.keys(h).some(function (k) { return k.toLowerCase() === 'authorization'; });
            if (value && !has) h.Authorization = value;
            out.headers = h;
            return out;
        }

        // Una barra a la vez: resuelve true si se guardó algo (login o token), false si se canceló.
        function ask(why) {
            if (pending) return pending;
            pending = blocked(why).then(function (n) {
                if (n) return null;
                return mode().then(function (m) { return env.ask(m.users ? 'login' : 'token', why); });
            })
                .then(function (res) {
                    pending = null;
                    if (!res) { dismissed = true; return false; }
                    dismissed = false;
                    if (res.user && res.key) write(AUTH_KEY, JSON.stringify({user: res.user, key: res.key}));
                    else if (res.token) write(TOKEN_KEY, res.token);
                    if (env.onChange) env.onChange();
                    return true;
                }, function () { pending = null; return false; });
            return pending;
        }

        function authFetch(url, opts) {
            return env.fetch(url, withAuth(opts, header())).then(function (r) {
                if (r.status === 403) return blocked(r).then(function () { return r; });
                if (r.status !== 401) return r;
                return ask(r).then(function (ok) { return ok ? env.fetch(url, withAuth(opts, header())) : r; });
            });
        }

        // Para el wrapper de window.fetch: agrega el Authorization. Una lectura de fondo (los polls) solo abre el login
        // si de verdad falta: nadie me reconoce (ni clave ni Tailscale/master) y el 401 es de la página misma. Si ya sé
        // quién soy, o el 401 viene de un bench por el proxy del master (anterior a D15, o con un users.json viejo que
        // no conoce al master), no es un login lo que falta: no se molesta (las escrituras sí avisan, en fetch).
        function passiveFetch(url, opts) {
            return env.fetch(url, withAuth(opts, header())).then(function (r) {
                if (r.status === 401 && !login() && !dismissed && !tsIdentity &&
                        !(env.isBenchUrl && env.isBenchUrl(url))) ask(r);
                return r;
            });
        }

        function wsUrl(url) {
            return mode().then(function (m) {
                if (!m.required) return url;
                return authFetch('api/ws-ticket', {method: 'POST'}).then(function (r) {
                    return r.ok ? r.json() : null;
                }).then(function (d) {
                    if (!d || !d.ticket) return url;
                    return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'ticket=' + encodeURIComponent(d.ticket);
                });
            });
        }

        function logout() {
            write(AUTH_KEY, '');
            if (env.onChange) env.onChange();
        }

        // Una clave nueva del mismo usuario (el perfil del master la genera): si entré con clave, sigo adentro con
        // la nueva (la vieja ya no vale). Por Tailscale (sin login guardado) no cambia nada.
        function setLogin(user, key) {
            var a = login();
            if (!a || a.user !== user || !key) return false;
            write(AUTH_KEY, JSON.stringify({user: user, key: key}));
            if (env.onChange) env.onChange();
            return true;
        }

        /*
         * api/whoami con la clave guardada. Si no vale (401, o vuelve sin usuario) y sin la clave el pedido es alguien
         * por Tailscale (o por el master), la clave guardada sobra (de antes de D15: ese usuario ya no tiene clave): se
         * descarta sola, se avisa (env.notice) y sigue por Tailscale. Si no, queda como estaba ({error: 401}).
         */
        function whoami() {
            return env.fetch('api/whoami', withAuth({}, header())).then(function (r) {
                if (!login()) return r.ok ? r.json() : {error: r.status};
                return r.json().catch(function () { return {}; }).then(function (w) {
                    if (r.ok && w && w.user) return w;
                    return env.fetch('api/whoami', {headers: {}}).then(function (r2) { return r2.ok ? r2.json() : null; })
                        .catch(function () { return null; }).then(function (w2) {
                            if (w2 && w2.principal && (w2.via === 'tailscale' || w2.via === 'master')) {
                                var old = login().user;
                                write(AUTH_KEY, '');
                                setIdentity(w2);
                                if (env.notice) env.notice('Tu clave guardada (' + old + ') ya no vale: seguís por Tailscale como ' + w2.principal + '.');
                                if (env.onChange) env.onChange();
                                return Object.assign({dropped_key: old}, w2);
                            }
                            return r.ok ? w : {error: r.status, detail: w && w.detail};
                        });
                });
            });
        }

        return {fetch: authFetch, passiveFetch: passiveFetch, blocked: blocked, whoami: whoami, token: token, header: header, user: user, login: login,
                setIdentity: setIdentity, identity: identity, setLogin: setLogin,
                mode: mode, wsUrl: wsUrl, ask: ask, logout: logout, withAuth: withAuth};
    }

    if (typeof module === 'object' && module.exports) {
        module.exports = {makeAuth: makeAuth};
        return;
    }

    // ── navegador ──────────────────────────────────────────────────────────
    var EB = root.EB;
    var nativeFetch = root.fetch.bind(root);
    var BASE = EB.basePath(location.pathname);

    function sameOrigin(url) {
        if (typeof url !== 'string') url = url && url.url;
        if (!url) return false;
        if (!/^[a-z]+:/i.test(url)) return true;          // relativa
        try { return new URL(url).origin === location.origin; } catch (e) { return false; }
    }

    // Barra inline (no prompt()): usuario + clave, o el token de antes.
    function askBar(kind) {
        return new Promise(function (resolve) {
            var bar = document.createElement('form');
            bar.className = 'token-bar';
            bar.innerHTML = kind === 'login'
                ? '<span>Entrá con tu usuario del bench.</span>' +
                  '<input name="user" placeholder="usuario" autocomplete="username" autocapitalize="off">' +
                  '<input name="key" type="password" placeholder="clave" autocomplete="current-password">' +
                  '<button type="submit" class="action-btn">Entrar</button>' +
                  '<button type="button" class="tool-btn">Cancelar</button>'
                : '<span>Esta Pi pide el token de la API para escribir.</span>' +
                  '<input name="token" type="password" placeholder="token" autocomplete="off">' +
                  '<button type="submit" class="action-btn">Guardar</button>' +
                  '<button type="button" class="tool-btn">Cancelar</button>';
            document.body.appendChild(bar);
            bar.querySelector('input').focus();
            function done(v) { bar.remove(); resolve(v); }
            bar.onsubmit = function (e) {
                e.preventDefault();
                if (kind === 'login') {
                    var u = bar.user.value.trim().toLowerCase(), k = bar.key.value.trim();
                    if (u && k) done({user: u, key: k});
                } else {
                    var t = bar.token.value.trim();
                    if (t) done({token: t});
                }
            };
            bar.querySelector('button[type=button]').onclick = function () { done(null); };
        });
    }

    // D15: el aviso (una vez por página) de un bench anterior a la identidad por Tailscale, en vez de la barra de clave.
    // De la página de un bench (por el master, base /bench/<n>/): su versión. De otra página del master (Placas):
    // la que conoce app.js de ese bench por la URL del pedido (EBAuth.blockedFor).
    var noticeShown = false;
    function blockedNotice(v, why) {
        var url = (why && why.url) || '';
        var n = (auth && auth.blockedFor && auth.blockedFor(url)) || (BASE.indexOf('/bench/') === 0 ? EB.blockedWriteNotice(v) : null);
        if (n && !noticeShown) {
            noticeShown = true;
            var bar = document.createElement('div');
            bar.className = 'token-bar eb-blocked';
            bar.setAttribute('role', 'alert');
            bar.innerHTML = '<i class="ti ti-alert-triangle" aria-hidden="true"></i><span><b>' + EB.escapeHtml(n.name) + ' (' +
                EB.escapeHtml(n.version) + ')</b>: ' + EB.escapeHtml(n.text) + '</span>' +
                '<a class="tool-btn" href="' + EB.escapeHtml(n.href) + '" target="_blank" rel="noopener">Ver los pasos</a>' +
                '<button type="button" class="tool-btn">Cerrar</button>';
            document.body.appendChild(bar);
            bar.querySelector('button').onclick = function () { bar.remove(); noticeShown = false; };
        }
        return n;
    }

    // Un aviso chico que se va solo (la clave guardada que se descartó).
    function smallNotice(text) {
        var bar = document.createElement('div');
        bar.className = 'token-bar eb-notice';
        bar.setAttribute('role', 'status');
        bar.innerHTML = '<i class="ti ti-info-circle" aria-hidden="true"></i><span>' + EB.escapeHtml(text) + '</span>';
        (document.body || document.documentElement).appendChild(bar);
        setTimeout(function () { bar.remove(); }, 8000);
    }

    var auth = makeAuth({
        EB: EB, base: BASE, fetch: nativeFetch, storage: root.localStorage, ask: askBar, blocked: blockedNotice,
        // ¿El pedido va a un bench por el proxy del master (/bench/<n>/...)? Con la <base> de la página de un bench,
        // también los relativos (api/...).
        isBenchUrl: function (url) {
            try { return new URL(String(url), document.baseURI).pathname.indexOf('/bench/') === 0; } catch (e) { return false; }
        },
        notice: function (t) {
            if (document.body) smallNotice(t);
            else document.addEventListener('DOMContentLoaded', function () { smallNotice(t); });
        },
        version: function () { return nativeFetch('api/version').then(function (r) { return r.ok ? r.json() : {}; }); },
        onChange: function () {
            whoCache = null;
            renderWho();
            try { root.dispatchEvent(new Event('eb-auth')); } catch (e) {}     // las páginas que muestran quién soy
        }
    });

    // Las lecturas de la página (fetch relativos) salen con el mismo Authorization.
    root.fetch = function (url, opts) {
        return sameOrigin(url) ? auth.passiveFetch(url, opts) : nativeFetch(url, opts);
    };

    // ── quién soy (arriba a la derecha) ──
    var whoCache = null;
    function whoami() {
        if (!whoCache) {
            // Siempre: sin login, el master (o el bench) puede reconocerme por Tailscale (D15)
            whoCache = auth.resolveWho()       // con una clave guardada que ya no vale y Tailscale: la descarta
                .catch(function () { return {}; })
                .then(function (w) {
                    var before = auth.user();
                    if (!auth.login()) auth.setIdentity(w);
                    if (auth.user() !== before) {
                        try { root.dispatchEvent(new Event('eb-auth')); } catch (e) {}
                    }
                    return w;
                });
        }
        return whoCache;
    }
    auth.resolveWho = auth.whoami;     // la de makeAuth (con el descarte de la clave vieja); auth.whoami queda cacheada
    auth.whoami = function (fresh) { if (fresh) whoCache = null; return whoami(); };

    function loadUsers() {
        if (!auth.user()) return;
        nativeFetch('api/users', auth.withAuth({}, auth.header()))
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (d) { if (d && d.users) EB.setKnownUsers(d.users); })
            .catch(function () {});
    }

    function renderWho() {
        auth.mode().then(function (m) {
            var slot = document.querySelector('[data-eb-user]');
            var el = document.querySelector('.eb-who');
            if (!m.users) { if (el) el.remove(); return; }
            if (el && slot && el.parentNode !== slot) {         // apareció el lugar (nav.js, bench.js): se muda
                el.classList.remove('eb-who-float');
                slot.appendChild(el);
            }
            if (!el) {
                el = document.createElement('button');
                el.type = 'button';
                el.className = 'eb-who' + (slot ? '' : ' eb-who-float');
                (slot || document.body).appendChild(el);
            }
            var u = auth.user();
            if (!u) {
                el.innerHTML = '<i class="ti ti-login" aria-hidden="true"></i> Entrar';
                el.title = 'Entrar con tu usuario del bench';
                el.onclick = function () { auth.ask(); };
                whoami().then(function (w) { if (auth.user()) renderWho(); });     // ¿me reconoce por Tailscale?
                return;
            }
            el.innerHTML = EB.avatarHtml(u) + '<span class="eb-who-name">' + EB.escapeHtml(u) + '</span><span class="chev"> ▾</span>';
            loadUsers();
            whoami().then(function (w) {
                if (w && w.error === 401) {           // la clave guardada ya no vale (reset, baja)
                    el.title = 'La clave guardada no vale en este bench';
                    el.classList.add('bad');
                } else {
                    el.title = u + (w && w.role ? ' · ' + w.role : '');
                    el.classList.remove('bad');
                }
                var ts = !auth.login() && auth.identity();
                if (ts && ts.tailscale) el.title += ' · por Tailscale (' + ts.tailscale.login + ')';
                el.onclick = function () {
                    var items = [{id: 'role', icon: 'user', label: (w && w.role ? 'Rol: ' + w.role : 'Rol: —')}];
                    // En la app de bench-master: su página de perfil (avatar, nombre, clave, preferencias)
                    if (document.querySelector('.app-nav')) items.unshift({id: 'profile', icon: 'user-circle', label: 'Mi perfil'});
                    if (ts) {
                        items.push({id: 'ts', icon: 'shield-check', label: 'Por Tailscale' + (ts.tailscale ? ': ' + ts.tailscale.login : '')});
                        items.push({id: 'login', icon: 'key', label: 'Entrar con clave…'});
                    } else {
                        items.push({id: 'logout', icon: 'logout', label: 'Salir'});
                    }
                    var pick = function (id) {
                        if (id === 'profile') location.href = '/perfil';
                        if (id === 'logout') auth.logout();
                        if (id === 'login') auth.ask();
                    };
                    if (root.EBUi && EBUi.menu) EBUi.menu(el, items, pick);
                    else if (confirm('¿Salir (' + u + ')?')) auth.logout();
                };
            });
        });
    }

    whoami();                       // temprano: el resto de la página ya sabe quién soy cuando lo pregunta
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', renderWho);
    else renderWho();

    auth.mountWho = renderWho;      // las páginas que dibujan un [data-eb-user] después de cargar lo llaman
    root.EBAuth = auth;
})(typeof window !== 'undefined' ? window : this);
