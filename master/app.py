"""
app.py — bench-master: todos los benches de espbench en un solo lugar.

Corre local en la máquina del dev (127.0.0.1:8090). No guarda nada en disco:
pollea los benches que encuentra client/benches.py (Tailscale + config) y arma

- GET  /api/benches         estado de cada bench (online, versión, visto hace...)
- GET  /api/devices         los devices de todos los benches, con su campo `bench`
- GET  /api/resolve/{key}   en qué bench está una placa (device_key, SN, MAC, <bench>/<tty>)
- POST /api/rescan          buscar benches ya, sin esperar al próximo poll
- /bench/<nombre>/...       proxy HTTP + WebSocket a la API de ese bench (api/, ws/);
                            los .js/.css de la UI los sirve el master (D13)
- /, /benches, /benches/<n>, /benches/<n>/<tty>, /reservas, /alertas, /ajustes, /perfil
                            la app (D14): una sola UI para todos los benches, con
                            menú lateral; el monitor de una placa abre adentro
- GET/PATCH /api/me, POST /api/me/reset-key   el perfil del propio usuario (profile.py)
- GET/PUT /api/users, GET /api/whoami   usuarios (docs/specs/bench-v3.md §7.4): el master
                            recibe el mismo users.json que los benches y, si algún bench
                            está en mode required (o el suyo lo está), pide login también
                            para leer su API propia. El proxy reenvía Authorization y el
                            ?ticket= del WebSocket: cada bench valida solo.

Un bench que deja de contestar queda en la lista como offline, con el último
snapshot de sus devices (en memoria, se pierde al reiniciar el master).
"""
import asyncio
import dataclasses
import datetime
import functools
import hmac
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
from typing import Callable, Dict, List, Optional, Set
from urllib.parse import quote, urlencode, urlsplit

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import common  # noqa: E402
from master import queue  # noqa: E402
from client import benches  # noqa: E402
from client.benches import Bench  # noqa: E402
from master import archive  # noqa: E402
from master import people as mpeople  # noqa: E402
from master import profile as mprofile  # noqa: E402
sys.path.insert(0, str(REPO_DIR / "remote"))
from server import tsid  # noqa: E402

DASHBOARD_DIR = pathlib.Path(__file__).resolve().parent / "dashboard"
SHARED_DIR = REPO_DIR / "remote" / "dashboard"   # espbench.js + style.css del dashboard de los benches

# Headers que no se reenvían: hop-by-hop, y los que httpx recalcula (descomprime el body).
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
        "transfer-encoding", "upgrade", "host", "content-length", "content-encoding"}


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _not_forwarded(name: str) -> bool:
    """Headers que el proxy no le pasa al bench: hop-by-hop, el On-Behalf (solo lo pone el master) y los de
    identidad de `tailscale serve` (Tailscale-User-*): el bench, si corre en el mismo equipo que el master, vería al
    master como "el propio nodo" y les creería; uno inventado por un miembro llegaría como verdadero (D15)."""
    n = name.lower()
    return n in _HOP or n == "x-espbench-on-behalf" or n.startswith("tailscale-")


def _hostname(host_header: str) -> str:
    """"localhost:8090" → "localhost", "[::1]:8090" → "::1"."""
    try:
        return urlsplit("//" + host_header).hostname or ""
    except ValueError:
        return ""


class _OnlyFromThisPage:
    """El proxy le da a cualquiera que llegue al master la consola serie y los resets
    de todos los benches. Escuchando en localhost alcanza con que llegue el browser
    del dev, así que se cierran dos caminos para que una página web cualquiera lo use:

    - DNS rebinding: un dominio ajeno que resuelve a 127.0.0.1. Se rechaza todo Host
      que no esté en `allowed` (None = sin chequeo, para --host 0.0.0.0).
    - CSRF: un form o fetch cross-site. Escrituras (todo lo que no es GET/HEAD) y
      WebSockets con un Origin distinto del propio master se rechazan."""

    def __init__(self, app, allowed: Optional[Set[str]]):
        self.app = app
        self.allowed = allowed

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
            host = headers.get("host", "")
            origin = headers.get("origin")
            unsafe = scope["type"] == "websocket" or scope["method"] not in ("GET", "HEAD", "OPTIONS")
            reason = None
            if self.allowed is not None and _hostname(host) not in self.allowed:
                reason = f"host no permitido: {host}"
            elif unsafe and origin and urlsplit(origin).netloc != host and not (
                    # detrás de `tailscale serve` (HTTPS, espbench-master https on) el Host puede llegar cambiado:
                    # vale un Origin https cuyo nombre sea uno de los permitidos (sigue sin valer un sitio ajeno)
                    self.allowed is not None and urlsplit(origin).scheme == "https"
                    and _hostname(urlsplit(origin).netloc) in self.allowed):
                reason = f"origin no permitido: {origin}"
            if reason:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 4403})
                else:
                    await PlainTextResponse(reason, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class MasterUsers:
    """La copia de users.json del master (`--users-file`): la valida él, sin preguntarle a los benches. Se relee si
    cambia el archivo. Sin archivo (path None o inexistente): None."""

    def __init__(self, path: Optional[pathlib.Path]):
        self.path = pathlib.Path(path) if path else None
        self._lock = threading.Lock()
        self._cache = (None, None)

    def load(self) -> Optional[dict]:
        if self.path is None:
            return None
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return None
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        with self._lock:
            if self._cache[0] == key:
                return self._cache[1]
        try:
            doc = common.validate_users_doc(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as e:
            print(f"[bench-master] {self.path} roto: {e}", file=sys.stderr)
            doc = {"version": -1, "mode": "required", "users": {}}       # falla cerrado
        with self._lock:
            self._cache = (key, doc)
        return doc

    def verify(self, authorization) -> Optional[dict]:
        """{user, agent?, role} si el Bearer usuario:clave vale contra esta copia; None si no."""
        doc = self.load()
        if not doc or not isinstance(authorization, str):
            return None
        scheme, _, value = authorization.strip().partition(" ")
        name, sep, key = value.strip().partition(":")
        if scheme.lower() != "bearer" or not sep:
            return None
        entry = doc["users"].get(name)
        expected = (entry or {}).get("key_sha256") or "0" * 64        # sin clave (solo Tailscale, D15): nunca
        ok = hmac.compare_digest(common.hash_user_key(key).encode(), expected.encode())
        if not ok or entry is None or entry.get("disabled") or not entry.get("key_sha256"):
            return None
        return {"user": name, "role": entry["role"]}

    @staticmethod
    def verify_doc(doc: dict, authorization) -> Optional[dict]:
        """verify contra un documento suelto (el que llega en el primer PUT)."""
        tmp = MasterUsers(None)
        tmp.load = lambda: doc
        return tmp.verify(authorization)

    def replace(self, doc: dict) -> dict:
        """PUT /api/users: solo una versión mayor (ValueError con el motivo si no)."""
        if self.path is None:
            raise ValueError("este master corre sin --users-file: no guarda usuarios")
        cur = self.load()
        if cur is not None and doc["version"] <= cur["version"]:
            raise ValueError(f"el master ya tiene la versión {cur['version']} (llegó la {doc['version']})")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".users.", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        return doc


def _login_required(users: "MasterUsers", cache: "BenchCache") -> bool:
    """D3 / §7.4: el master pide login si su users.json está en required o si algún bench lo está (sus datos
    pasan por acá)."""
    doc = users.load()
    if doc is not None and doc.get("mode") == "required":
        return True
    return any((st.bench.users or {}).get("mode") == "required" for st in cache.states())


class _MasterLogin:
    """Con login obligatorio, la API propia del master (/api/*: devices, benches, resolve...) pide un usuario de su
    users.json. Abiertos: /api/version (le dice al dashboard que pida login), /api/whoami y /api/users (con su
    propio chequeo). El proxy (/bench/...)
    no se toca: lo valida cada bench con el Authorization que se reenvía. Lo estático (el login) tampoco."""

    # /api/users chequea solo (bootstrap incluido); pedir acceso es justamente para quien no tiene usuario (D15)
    OPEN = ("/api/version", "/api/whoami", "/api/users", "/api/access/request")

    def __init__(self, app, users: "MasterUsers", cache: "BenchCache", people=None):
        self.app = app
        self.users = users
        self.cache = cache
        self.people = people

    async def __call__(self, scope, receive, send):
        path = scope.get("path") or ""
        if (scope["type"] == "http" and path.startswith("/api/") and path not in self.OPEN
                and scope.get("method") != "OPTIONS" and _login_required(self.users, self.cache)):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
            peer = (scope.get("client") or (None,))[0]
            who = (await asyncio.to_thread(self.people.who, headers, peer) if self.people is not None
                   else self.users.verify(headers.get("authorization")))
            if who is None:
                msg = ("este master pide usuario (Authorization: Bearer <usuario>:<clave>)" if self.users.load()
                       else "algún bench pide usuario y este master no tiene users.json: `espbench users push`")
                body = json.dumps({"detail": {"error": "auth", "message": msg}}).encode()
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"),
                                        (b"content-length", str(len(body)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def _now_iso() -> str:
    # Hora local sin zona, como los timestamps de los benches (EB.relTime los entiende igual).
    return datetime.datetime.now().replace(microsecond=0).isoformat()


@dataclasses.dataclass
class BenchState:
    bench: Bench                 # último snapshot bueno (devices incluidos)
    online: bool
    last_seen: Optional[str]     # último poll que contestó bien
    error: Optional[str] = None

    def summary(self) -> dict:
        b = self.bench
        return {"name": b.name, "id": b.id, "location": b.location, "url": b.url, "address": b.address,
                "port": b.port, "source": b.source,
                "version": b.version, "online": self.online, "last_seen": self.last_seen,
                "error": self.error, "device_count": len(b.devices)}


class BenchCache:
    """Estado de todos los benches conocidos, por nombre. Se actualiza con cada scan."""

    def __init__(self, scan: Optional[Callable[[], List[Bench]]] = None, now: Callable[[], str] = _now_iso,
                 authorization: Optional[str] = None):
        """`authorization`: el Bearer con que lee los benches (el usuario benchmaster, rol archiver: un bench en
        mode required no da /api/devices sin usuario). Sin `scan`, benches.scan con ese header."""
        if scan is None:
            scan = (functools.partial(benches.scan, get_json=benches.authed_get_json({"Authorization": authorization}))
                    if authorization else benches.scan)
        self._scan = scan
        self._now = now
        self._states: Dict[str, BenchState] = {}
        self.last_scan: Optional[str] = None

    def update(self, found: List[Bench]) -> None:
        """Por identidad del bench (MAC del host, `Bench.key`), no por nombre: un bench
        renombrado sigue siendo el mismo, con el nombre nuevo."""
        now = self._now()
        seen = set()
        for b in found:
            k = b.key
            seen.add(k)
            # El mismo host bajo otra clave: un bench viejo (sin id, por nombre) que se
            # actualizó o se renombró contesta desde la misma URL. Si no se borra, queda
            # como caído con la foto vieja de sus placas (duplicadas en la grilla).
            for old in [o for o, st in self._states.items() if o != k and st.bench.url == b.url]:
                del self._states[old]
            prev = self._states.get(k)
            if b.ok:
                self._states[k] = BenchState(b, online=True, last_seen=now)
            elif prev:
                # Contestó /api/version pero no /api/devices: se queda el snapshot anterior.
                prev.online, prev.error = False, b.error
            else:
                self._states[k] = BenchState(b, online=False, last_seen=None, error=b.error)
        for k, st in self._states.items():
            if k not in seen:
                st.online, st.error = False, "no responde"
        self._unique_names()
        self.last_scan = now

    def _unique_names(self) -> None:
        """El nombre va en las URLs (/bench/<nombre>/): dos máquinas que se llaman igual
        (el hostname por defecto, por ejemplo) se distinguen con el final de su MAC."""
        by_name: Dict[str, List[BenchState]] = {}
        for st in self._states.values():
            by_name.setdefault(st.bench.name, []).append(st)
        for name, group in by_name.items():
            if len(group) > 1:
                for st in group:
                    if st.bench.id:
                        st.bench.name = f"{name}-{st.bench.id.replace(':', '')[-4:]}"

    async def refresh(self) -> None:
        self.update(await asyncio.get_running_loop().run_in_executor(None, self._scan))

    def get(self, name: str) -> Optional[BenchState]:
        for st in self._states.values():
            if st.bench.name == name:
                return st
        return None

    def states(self) -> List[BenchState]:
        # Online primero, después por nombre.
        return sorted(self._states.values(), key=lambda s: (not s.online, s.bench.name))

    def devices(self) -> List[dict]:
        out = []
        for st in self.states():
            for d in st.bench.devices:
                out.append(dict(d, bench=st.bench.name, bench_url=st.bench.url, bench_online=st.online,
                                bench_last_seen=st.last_seen, bench_location=benches.location_label(st.bench.location)))
        return out


# D13: la UI de los benches la sirve el master, de su propio clone (una sola versión para todos los benches).
# Por /bench/<n>/ solo pasan al bench los datos (api/, ws/) y lo que no esté en esta lista.
_UI_FILE = re.compile(r"[A-Za-z0-9_-]+\.(js|css)")
_UI_PAGES = ("", "index.html", "device.html")       # → a su página en la app (D14)
_APP_PAGES = {"reservas": "reservas.html", "alertas": "alertas.html", "ajustes": "ajustes.html", "perfil": "perfil.html"}


def _bench_base(name: str) -> str:
    return f"/bench/{quote(name, safe='')}/"


def _page(path: pathlib.Path, base: Optional[str] = None) -> HTMLResponse:
    """Una página de la app. `base`: <base href> de las páginas de un bench (/benches/<n>, el monitor): sus URLs
    relativas (api/, ws/, los .js) van a /bench/<n>/, como si estuvieran ahí (EB.basePath hace lo mismo)."""
    html = path.read_text(encoding="utf-8")
    if base:
        html = html.replace("<head>", f'<head>\n    <base href="{base}">', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


class _NoCacheStatic(StaticFiles):
    """Estáticos con revalidación en cada carga (como en los benches): después de un
    pull no queda JS/CSS viejo en el navegador."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _version() -> str:
    try:
        return (REPO_DIR / "VERSION").read_text().strip()
    except OSError:
        return "dev"


def create_app(cache: Optional[BenchCache] = None, poll_s: float = 5.0,
               http: Optional[httpx.AsyncClient] = None, ws_connect: Callable = websockets.connect,
               allowed_hosts: Optional[Set[str]] = LOCAL_HOSTS, users_file: Optional[pathlib.Path] = None,
               archiver: Optional["archive.Archiver"] = None, archive_dir=None,
               scheduler_auth: Optional[str] = None, master_auth: Optional[str] = None, tailscale=None,
               admin_login: Optional[str] = None) -> FastAPI:
    """`poll_s=0` no arranca el poll (tests). `http` y `ws_connect` son inyectables para
    probar el proxy contra un bench falso. `allowed_hosts`: ver _OnlyFromThisPage. `users_file`: la copia de
    users.json del master (PUT /api/users la escribe; sin él, el master no guarda usuarios).
    `archiver`: el hilo del archivo (master/archive.py; arranca con la app). `archive_dir`: leer el archivo de los
    benches offline sin archiver (default: el del archiver). `scheduler_auth`: el Bearer de rol `scheduler` con que
    la cola (queue.py, D11) pone y saca los holds en los benches. D15 (people.py): `master_auth` es la credencial de
    rol `master` del master (`Bearer benchmaster:<clave>`: lee los benches, reparte users.json y habla por una
    persona con X-Espbench-On-Behalf); `tailscale`: la identidad por Tailscale (tsid; default: ESPBENCH_TAILSCALE_ID);
    `admin_login`: un admin por ese login de Tailscale si nadie lo tiene (bootstrap)."""
    cache = cache if cache is not None else BenchCache()
    http = http if http is not None else httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))
    users = MasterUsers(users_file)
    app = FastAPI(title="bench-master")
    app.state.cache = cache
    app.state.users = users
    wait_queue = queue.Queue(cache, http, scheduler_auth)
    app.state.queue = wait_queue
    people = mpeople.People(users, cache, http, master_auth, tailscale if tailscale is not None else tsid.from_env())
    app.state.people = people
    app.add_middleware(_MasterLogin, users=users, cache=cache, people=people)

    def _hdrs(request) -> dict:
        return {k.lower(): v for k, v in request.headers.items()}

    def _peer(request) -> Optional[str]:
        return getattr(getattr(request, "client", None), "host", None)

    async def master_who(request) -> Optional[dict]:
        """Quién es (D15): Bearer contra la copia del master, o la persona de Tailscale con usuario."""
        return await asyncio.to_thread(people.who, _hdrs(request), _peer(request))
    app.add_middleware(_OnlyFromThisPage, allowed=allowed_hosts)

    async def _poll():
        while True:
            try:
                await cache.refresh()
                await wait_queue.tick()     # la cola de espera: retener placas que se liberaron (D11)
                await people.reconcile()    # users.json: a los benches atrasados, cada 10 min (D15)
            except RuntimeError:     # el loop se está cerrando (shutdown)
                return
            except Exception as e:   # un scan roto no puede matar el poll
                print(f"[bench-master] scan falló: {e}", file=sys.stderr)
            await asyncio.sleep(poll_s)

    @app.on_event("startup")
    async def _startup():
        if people.ensure(admin_login):              # su propio usuario (rol master) y el admin del bootstrap
            people._last_reconcile = 0.0
        if poll_s > 0:
            app.state.poller = asyncio.create_task(_poll())
        if archiver is not None:
            archiver.start()

    @app.on_event("shutdown")
    async def _shutdown():
        task = getattr(app.state, "poller", None)
        if task:
            task.cancel()
        if archiver is not None:
            archiver.stop()
        await http.aclose()

    # ---------- API propia ----------

    @app.get("/api/version")
    async def version():
        doc = users.load()
        return {"app": "bench-master", "version": _version(),
                "users": {"mode": doc["mode"], "version": doc["version"]} if doc else None,
                "login": _login_required(users, cache)}

    # ---------- usuarios (spec bench-v3 §7.4) ----------

    def _auth_fail(status: int, error: str, message: str):
        raise HTTPException(status_code=status, detail={"error": error, "message": message})

    @app.get("/api/whoami")
    async def whoami(request: Request):
        """Quién soy para el master: el usuario (por clave o por Tailscale), el rol, y la persona de Tailscale aunque
        no tenga usuario (con su pedido de acceso, si hizo uno)."""
        authz = request.headers.get("authorization")
        who = await master_who(request)
        if authz and who is None and users.load() is not None:
            # La clave no vale (p. ej. una guardada en el navegador de antes de D15, y el usuario ya entra solo por
            # Tailscale). `bad_key` (no `auth`) y quién es por Tailscale: el navegador descarta la clave y sigue así.
            person = await asyncio.to_thread(people.person, _hdrs(request), _peer(request))
            ts_user = common.user_by_tailscale(users.load(), person.login) if person is not None else None
            raise HTTPException(status_code=401, detail={
                "error": "bad_key", "message": "usuario o clave incorrectos (contra el users.json del master)" +
                (f": por Tailscale sos {ts_user}, sin clave" if ts_user else ""),
                "tailscale": person.public() if person is not None else None, "tailscale_user": ts_user})
        person = (who or {}).get("person") or (None if authz else
                                                await asyncio.to_thread(people.person, _hdrs(request), _peer(request)))
        agent = (who or {}).get("agent")
        principal = f"{who['user']}/{agent}" if who and agent else (who or {}).get("user")
        doc = users.load()
        req = people.request_for(person.login) if person is not None and who is None else None
        return {"ok": True, "principal": principal, "user": (who or {}).get("user"), "agent": agent,
                "role": (who or {}).get("role"), "auth": "user" if who else None, "via": (who or {}).get("via"),
                "tailscale": person.public() if person is not None else None,
                "request": {k: req.get(k) for k in ("id", "user", "state", "created")} if req else None,
                "mode": doc["mode"] if doc else None, "login": _login_required(users, cache)}

    async def _admin(request) -> dict:
        who = await master_who(request)
        if who is None:
            _auth_fail(401, "auth", "hace falta un admin (Tailscale o Authorization: Bearer <usuario>:<clave>)")
        if who["role"] != "admin":
            _auth_fail(403, "forbidden", f"{who['user']} no es admin")
        return who

    def _access(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except mpeople.AccessError as e:
            _auth_fail(e.status, e.error, e.message)
        except ValueError as e:
            _auth_fail(409, "stale_version", str(e))

    @app.get("/api/users")
    async def get_users(request: Request):
        who = await master_who(request)
        if who is None or who["role"] not in ("user", "admin"):
            _auth_fail(401 if who is None else 403, "auth" if who is None else "forbidden",
                       "hace falta un usuario con rol user o admin")
        doc = users.load()
        if doc is None:
            _auth_fail(404, "not_found", "este master no tiene users.json")
        out = common.users_public(doc)
        out["sync"] = people.sync_view()
        return out

    @app.put("/api/users")
    async def put_users(request: Request):
        """Reemplaza el users.json del master (el canónico, D15) y lo reparte a los benches. Con archivo: un admin de
        esa copia; sin archivo (bootstrap): un admin del archivo que llega. Solo una versión mayor."""
        try:
            new = common.validate_users_doc(await request.json())
        except (ValueError, common.UsersError) as e:
            _auth_fail(400, "bad_request", str(e))
        authz = request.headers.get("authorization")
        who = await master_who(request) if users.load() is not None else MasterUsers.verify_doc(new, authz)
        if who is None:
            _auth_fail(401, "auth", "hace falta un admin (Authorization: Bearer <usuario>:<clave>)")
        if who["role"] != "admin":
            _auth_fail(403, "forbidden", f"{who['user']} no es admin")
        try:
            doc = users.replace(new)
        except ValueError as e:
            _auth_fail(409, "stale_version", str(e))
        except OSError as e:
            _auth_fail(500, "unexpected", f"no se pudo guardar users.json: {e}")
        pushed = await people.push_all()
        return {"ok": True, "version": doc["version"], "mode": doc["mode"], "users": len(doc["users"]),
                "pushed": pushed}

    # ---------- personas: pedir acceso, aprobar, administrar usuarios (D15, people.py) ----------

    @app.post("/api/access/request")
    async def access_request(request: Request):
        """Una persona de Tailscale sin usuario pide uno (`user` propuesto; por defecto, la parte local del login)."""
        body = await _json(request)
        person = await asyncio.to_thread(people.person, _hdrs(request), _peer(request))
        r = _access(people.request_access, person, body.get("user"), body.get("note"))
        return {"ok": True, "request": r}

    @app.get("/api/access/requests")
    async def access_requests(request: Request):
        await _admin(request)
        return {"requests": people.requests()}

    @app.post("/api/access/requests/{rid}/approve")
    async def access_approve(rid: str, request: Request):
        who = await _admin(request)
        body = await _json(request)
        r = _access(people.approve, rid, body.get("role") or "user", who["user"], body.get("user"))
        r["pushed"] = await people.push_all()
        return {"ok": True, **r}

    @app.post("/api/access/requests/{rid}/reject")
    async def access_reject(rid: str, request: Request):
        who = await _admin(request)
        return {"ok": True, "request": _access(people.reject, rid, who["user"])}

    async def _user_change(request, op: str, name: str, **kw) -> dict:
        who = await _admin(request)
        if op in ("rm", "role") and name == who["user"] and kw.get("role") != "admin":
            _auth_fail(409, "bad_request", "no te podés sacar el admin a vos mismo (que lo haga otro admin)")
        doc, key = _access(people.change, op, name, who["user"], **kw)
        out = {"ok": True, "version": doc["version"], "pushed": await people.push_all()}
        if key:
            out["key"] = key
        return out

    @app.post("/api/users/{name}/role")
    async def user_role(name: str, request: Request):
        body = await _json(request)
        if body.get("role") == "master":
            _auth_fail(400, "bad_request", "el rol master es del propio bench-master")
        return await _user_change(request, "role", name, role=body.get("role"))

    @app.delete("/api/users/{name}")
    async def user_delete(name: str, request: Request):
        return await _user_change(request, "rm", name)

    @app.post("/api/users/{name}/reset-key")
    async def user_reset_key(name: str, request: Request):
        """Clave nueva (se muestra una sola vez): para el CLI y los agentes de esa persona (`espbench login`)."""
        return await _user_change(request, "reset", name)

    @app.post("/api/users/{name}/tailscale")
    async def user_tailscale(name: str, request: Request):
        body = await _json(request)
        logins = body.get("logins")
        if not isinstance(logins, list):
            _auth_fail(400, "bad_request", "logins: una lista de logins de Tailscale")
        return await _user_change(request, "tailscale", name, tailscale=logins)

    @app.post("/api/users/mode")
    async def users_mode(request: Request):
        body = await _json(request)
        return await _user_change(request, "mode", str(body.get("mode") or ""))

    mprofile.install(app, people, master_who, users)     # /api/me y el perfil de otro para un admin (profile.py)

    async def _json(request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    @app.get("/api/benches")
    async def list_benches():
        return {"last_scan": cache.last_scan, "benches": [s.summary() for s in cache.states()]}

    @app.get("/api/devices")
    async def list_devices():
        return cache.devices()

    @app.post("/api/rescan")
    async def rescan():
        await cache.refresh()
        return {"ok": True, "last_scan": cache.last_scan, "benches": len(cache.states())}

    @app.get("/api/resolve/{key:path}")
    async def resolve(key: str):
        """Solo entre benches online: una placa en un bench caído no se puede flashear."""
        online = [s.bench for s in cache.states() if s.online]
        hits = benches.find(key, online)
        if not hits:
            raise HTTPException(status_code=404, detail=f"'{key}' no está en ningún bench online")
        if len(hits) > 1:
            raise HTTPException(status_code=409, detail={
                "error": "ambiguous", "matches": [f"{b.name}/{d.get('tty_name')}" for b, d in hits]})
        b, d = hits[0]
        return {"bench": b.name, "url": b.url, "address": b.address, "port_tcp": d.get("port_tcp"),
                "tty_name": d.get("tty_name"), "device": d}

    # ---------- la app (D14) y la UI de los benches (D13) ----------
    # Antes del proxy: estas rutas le ganan a /bench/{name}/{path:path}.

    @app.get("/benches")
    @app.get("/benches/")
    async def benches_page():
        return _page(DASHBOARD_DIR / "benches.html")

    @app.get("/benches/{name}")
    @app.get("/benches/{name}/")
    async def bench_page(name: str):
        """Un bench (pestañas Resumen, Placas, WiFi, Propiedades, Mantenimiento). Un bench que el master no
        conoce (todavía no lo encontró) también: la página lo dice."""
        return _page(DASHBOARD_DIR / "bench.html", base=_bench_base(name))

    @app.get("/benches/{name}/{tty}")
    async def monitor_page(name: str, tty: str):
        """El monitor de una placa adentro de la app: el device.html de remote/dashboard (el de este clone)."""
        return _page(SHARED_DIR / "device.html", base=_bench_base(name))

    for _slug, _file in _APP_PAGES.items():
        app.add_api_route(f"/{_slug}", (lambda f: lambda: _page(DASHBOARD_DIR / f))(_file), methods=["GET"])

    @app.get("/bench/{name}/")
    async def bench_home_redirect(name: str, request: Request):
        return _to_app(name, "", request)

    @app.api_route("/bench/{name}/{file}", methods=["GET", "HEAD"])
    async def bench_ui(name: str, file: str, request: Request):
        """D13: index.html y device.html van a su página de la app; los .js y .css salen de remote/dashboard/
        de este clone (aunque el bench tenga otra versión). Lo demás (api/, ws/, otros archivos) sigue al bench."""
        if file in _UI_PAGES:
            return _to_app(name, file, request)
        if _UI_FILE.fullmatch(file) and (SHARED_DIR / file).is_file():
            return FileResponse(SHARED_DIR / file, headers={"Cache-Control": "no-cache"})
        return await proxy(name, file, request)

    def _to_app(name: str, file: str, request: Request) -> RedirectResponse:
        """El home y el monitor del bench por la URL de antes (links viejos, `espbench open`) → la app."""
        q = dict(request.query_params)
        tty = q.pop("tty", None) if file == "device.html" else None
        url = f"/benches/{quote(name, safe='')}"
        if tty:
            url += "/" + quote(tty, safe="")
        elif file == "device.html":
            q["tab"] = "placas"
        return RedirectResponse(url + ("?" + urlencode(q) if q else ""))

    # ---------- proxy a los benches ----------

    def _state_or_404(name: str) -> BenchState:
        st = cache.get(name)
        if st is None:
            raise HTTPException(status_code=404, detail=f"bench '{name}' desconocido")
        return st

    async def _on_behalf(request) -> dict:
        """D15: una persona que el master reconoce por Tailscale (y que no mandó su propio Authorization) llega al
        bench como ella: la credencial de rol master + X-Espbench-On-Behalf (+ su agente, que ya viaja)."""
        if request.headers.get("authorization") or not master_auth:
            return {}
        who = await master_who(request)
        if who is None or who.get("via") != "tailscale":
            return {}
        return {"Authorization": master_auth, "X-Espbench-On-Behalf": who["user"]}

    @app.get("/bench/{name}")
    async def bench_root(name: str):
        _state_or_404(name)
        return RedirectResponse(f"/bench/{name}/")

    @app.api_route("/bench/{name}/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy(name: str, path: str, request: Request):
        if not getattr(cache.get(name), "online", False):       # bench offline: el historial, del archivo (§7.1)
            fallback = await app.state.archive_read(name, path, request)
            if fallback is not None:
                return fallback
        st = _state_or_404(name)
        url = f"{st.bench.url}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        headers = {k: v for k, v in request.headers.items() if not _not_forwarded(k)}
        headers.update(await _on_behalf(request))
        try:
            r = await http.request(request.method, url, headers=headers, content=await request.body())
        except httpx.HTTPError as e:
            fallback = await app.state.archive_read(name, path, request)
            if fallback is not None:
                return fallback
            raise HTTPException(status_code=502, detail=f"bench '{name}' no responde: {e}")
        out = {k: v for k, v in r.headers.items() if k.lower() not in _HOP}
        loc = r.headers.get("location")
        if loc and loc.startswith("/"):
            out["location"] = f"/bench/{name}{loc}"
        return Response(content=r.content, status_code=r.status_code, headers=out)

    @app.websocket("/bench/{name}/ws/{path:path}")
    async def ws_proxy(ws: WebSocket, name: str, path: str):
        st = cache.get(name)
        if st is None:
            await ws.close(code=4404)
            return
        target = "ws" + st.bench.url[len("http"):] + "/ws/" + path
        if ws.url.query:                     # ?ticket= del bench (mode required): pasa tal cual
            target += "?" + ws.url.query
        extra = {}
        if ws.headers.get("authorization"):  # el CLI manda el header en vez del ticket
            extra["additional_headers"] = {"Authorization": ws.headers["authorization"]}
        else:
            ob = await _on_behalf(ws)
            if ob:
                extra["additional_headers"] = ob
        await ws.accept()
        try:
            async with ws_connect(target, open_timeout=5, max_size=None, **extra) as upstream:
                async def downstream():
                    async for msg in upstream:
                        if isinstance(msg, bytes):
                            await ws.send_bytes(msg)
                        else:
                            await ws.send_text(msg)

                async def upstream_pump():
                    while True:
                        m = await ws.receive()
                        if m["type"] == "websocket.disconnect":
                            return
                        if m.get("text") is not None:
                            await upstream.send(m["text"])
                        elif m.get("bytes") is not None:
                            await upstream.send(m["bytes"])

                tasks = [asyncio.ensure_future(downstream()), asyncio.ensure_future(upstream_pump())]
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                for t in done:
                    t.exception()   # consumir: un corte de cualquiera de los dos lados es normal
        except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException):
            pass
        finally:
            try:
                await ws.close()
            except RuntimeError:
                pass   # el browser ya cerró

    archive.install(app, cache, archiver, archive_dir)      # /api/archive/status, /api/board/{key}/history
    queue.install(app, wait_queue, lambda request: people.who(_hdrs(request), _peer(request)))   # /api/queue

    # ---------- frontend ----------
    app.mount("/shared", _NoCacheStatic(directory=str(SHARED_DIR)), name="shared")
    app.mount("/", _NoCacheStatic(directory=str(DASHBOARD_DIR), html=True), name="static")
    return app
