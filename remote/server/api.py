"""
api.py — backend del dashboard: FastAPI con la API REST, el WebSocket de logs
y los archivos estáticos de remote/dashboard/.

Corre como servicio aparte (dashboard.service, `uvicorn server.api:app`), no
dentro de los procesos de los devices: todo lo que sabe de ellos lo lee de
disco (DeviceRegistry: run/<tty>.json + devices.json; LogStreamer: el log que
publica cada device). Antes se llamaba dashboard.py y chocaba de nombre con
remote/dashboard/, que es el frontend.
"""
import asyncio
import contextlib
import dataclasses
import json
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Optional
from urllib.parse import unquote

from fastapi import Body, FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from server import auth, board_meta, events, history, locks, logrange, notes, paths, runstate, sessions, taglog, tsid
from server import users
import common  # noqa: E402  (en el path: lo pone users.py)
from server import update as bench_update
from server import archive, benchinfo, benchwifi, cleanup, geo, logcat, testrun
from server.device_registry import DeviceRegistry, DevicesFile, DevicesFileCorrupt
from server.log_streamer import LogStreamer

TAG = "api"
BASE_DIR = pathlib.Path(__file__).parent.parent
DASHBOARD_DIR = BASE_DIR / "dashboard"

@contextlib.asynccontextmanager
async def _lifespan(_app):
    """Al arrancar: la ubicación por IP en un thread, sin frenar el arranque ni los pedidos (geo.py); el WiFi del
    banco retoma su vencimiento o se apaga si venció (benchwifi.resume; sin wifi.conf no hace nada)."""
    geo.start_background()
    threading.Thread(target=_wifi_resume, name="wifi-resume", daemon=True).start()
    reaper = asyncio.create_task(_reaper())
    try:
        yield
    finally:
        reaper.cancel()


async def _reaper() -> None:
    """Cada 30 s, las sesiones de agente muertas (sin señal más que lease + gracia) sueltan sus placas (F2), y las
    notas atadas a una reserva que ya no está o vencidas se borran (notes.py)."""
    while True:
        await asyncio.sleep(sessions.REAP_EVERY_S)
        try:
            await asyncio.to_thread(sessions.reap)
        except Exception as e:       # el reaper no puede frenar el dashboard
            taglog.error(TAG, f"reaper de sesiones: {e}")
        await asyncio.to_thread(notes.sweep, _devices_file)


def _wifi_resume() -> None:
    try:
        benchwifi.resume()
    except Exception as e:          # el WiFi no puede frenar el dashboard
        taglog.error(TAG, f"wifi resume: {e}")


app = FastAPI(lifespan=_lifespan)
registry = DeviceRegistry()
streamer = LogStreamer()
app.include_router(archive.router)       # /api/archive/*: el archivo para bench-master (archive.py)


def _read_first_line(path: pathlib.Path) -> str:
    try:
        return path.read_text().strip() if path.exists() else ""
    except OSError:
        return ""


# Lo que esta API soporta (D13): bench-master sirve una sola UI para benches de versiones distintas y la UI
# decide qué mostrar con esto en vez de adivinar por 404. Solo se agregan: un feature que sale es un cambio de API.
FEATURES = (
    "props",         # nota y propiedades (PATCH /api/devices/{mac}, /api/properties)
    "ack",           # ACK de panics (PATCH /api/devices/{mac} {ack})
    "location",      # ubicación del bench (PATCH /api/bench, /api/bench/location/refresh)
    "health",        # /api/bench/health
    "activity",      # /api/activity (barras por hora, hasta 168 h)
    "update",        # /api/update (GET y POST)
    "cleanup",       # /api/bench/cleanup
    "wifi",          # WiFi del banco (/api/wifi, /api/wifi/config)
    "wifi-degrade",  # /api/wifi/degrade
    "test",          # espbench test (/api/device/{tty}/test, /api/board/{key}/test)
    "logcat",        # /api/log-categories
    "reserve",       # /api/device/{tty}/reserve y release
    "users",         # usuarios (F1): /api/whoami, /api/users, /api/ws-ticket (personas por Tailscale)
    "sessions",      # sesiones de agente (F2): X-Espbench-Session, /api/sessions, lock_kind/lock_session, handoff_note
    "note-life",     # la nota se va con la reserva; note_ttl_s / note_keep; note_expires / note_on_release
    "hold",          # lock de espera de la cola (D11): /api/device/{tty}/hold
    "tailscale",     # identidad por Tailscale y On-Behalf del master (D15): el master puede escribirle por una persona
    "tailscale-only",  # las personas solo por Tailscale: un Bearer usuario:clave de persona es 401 (2026-12-09)
    "master-adopt",  # PUT /api/users: adopta el users.json de bench-master (tag:benchmaster) sin import a mano
)


@app.get("/api/version")
async def get_version():
    """También es la identidad del bench para bench-master: `app` dice que es un
    espbench (lo distingue de otros hosts de la tailnet), `name`, cómo se llama, e
    `id`, la MAC de la máquina (lo que lo identifica aunque cambie de nombre o de IP).
    `location`: dónde está (geo.location(): {label, city, region, country, lat, lon, tz, source
    auto|manual, ts, stale}, o None).
    `auth`: la Pi tiene token de la API o usuarios (el dashboard muestra "Forzar" solo si lo
    hay: `unlock` forzado lo exige). `users`: {mode, version} de users.json, o None sin usuarios
    (el dashboard pide login y el ticket del WebSocket con mode required).
    `features`: lo que soporta esta API (FEATURES)."""
    try:
        has_token = bool(auth.read_token())
    except auth.AuthConfigError:
        has_token = True        # falla cerrado: hay archivo, ilegible
    users_info = _users_info()
    return {
        "app": "espbench",
        "version": _read_first_line(paths.version_file()) or "dev",
        "name": _read_first_line(paths.bench_name_file()) or socket.gethostname(),
        "id": benchinfo.this_host_id(),
        "location": geo.location(),
        "auth": has_token or users_info is not None,
        "users": users_info,
        "features": list(FEATURES),
    }


def _users_info() -> Optional[dict]:
    try:
        doc = users.load()
    except users.UsersConfigError:
        return {"mode": "required", "version": None, "error": "users.json roto o ilegible"}
    return {"mode": doc["mode"], "version": doc["version"]} if doc else None


# ---------- usuarios (docs/specs/bench-v3.md §4) ----------

ws_tickets = auth.WsTickets()
# D15: la persona detrás de cada pedido por Tailscale (whois de la IP del que llama). ESPBENCH_TAILSCALE_ID=off la
# apaga. Si tailscaled no contesta, sin identidad: las personas quedan anónimas (las claves son solo del sistema).
auth.tailscale = tsid.from_env()


@app.get("/api/whoami")
async def whoami(authorization: Optional[str] = Header(None), request: Request = None):
    """Quién es el pedido: principal, rol, cómo se identificó (`auth`: user | token | null; `via`: tailscale | key |
    master | token), la persona de Tailscale y el `mode` del bench. Sin credencial contesta igual (anónimo); con una
    que no vale (una clave de persona, de antes), 401."""
    ident = _who(authorization, request, "read") if _mode_required() else _identify_http(authorization, request)
    return {"ok": True, **ident.public()}


def _mode_required() -> bool:
    return users.mode() == "required"


def _identify_http(authorization, request) -> auth.Identity:
    return _request_identity(authorization, request)


@app.post("/api/ws-ticket")
async def ws_ticket(authorization: Optional[str] = Header(None), request: Request = None):
    """Ticket de un solo uso (vence en 30 s) para abrir `ws/device/<tty>?ticket=<ticket>`: el navegador no puede
    mandar Authorization en un WebSocket. Lo pide quien puede leer."""
    ident = _who(authorization, request, "read")
    return {"ok": True, "ticket": ws_tickets.issue(ident), "expires_in": int(auth.TICKET_TTL_S)}


@app.get("/api/users")
async def get_users(authorization: Optional[str] = Header(None), request: Request = None):
    """users.json sin hashes (nombre, rol, avatar, deshabilitado), `version` y `mode`. Rol user o admin."""
    _who(authorization, request, "users_read")
    try:
        doc = users.load()
    except users.UsersConfigError as e:
        _fail(500, "auth_config", str(e))
    if doc is None:
        _fail(404, "not_found", "este bench no tiene users.json")
    return common.users_public(doc)


@app.put("/api/users")
async def put_users(body: dict = Body(...), authorization: Optional[str] = Header(None), request: Request = None):
    """Reemplaza users.json entero (`espbench users push`). Rol admin del archivo que ya hay (o el api_token). Solo
    si `version` es mayor que la del bench (409 stale_version si no: un push viejo no pisa uno nuevo).
    Bootstrap, sin users.json: con el api_token si el bench lo tiene; si no, bench-master (su cuenta `master` del
    archivo que llega, con su clave) o una persona que ese archivo hace admin, por Tailscale (D15).
    Adopción (auth.adopt_by_master): un users.json sin usuario de rol `master` acepta el del master si el pedido viene
    de un equipo con `tag:benchmaster` y el Bearer es el `master` del archivo que llega (sin import a mano)."""
    try:
        cur = users.load()
    except users.UsersConfigError:
        cur = None
    try:
        new = common.validate_users_doc(body)
    except common.UsersError as e:
        _fail(400, "bad_request", str(e))
    adopted = auth.adopt_by_master(cur, new, authorization if isinstance(authorization, str) else None,
                                   auth._peer(request))
    if adopted is not None:
        ident = adopted
        node = auth.tailscale.node(auth._peer(request))
        taglog.info(TAG, f"users.json: adopción por bench-master ({adopted.user} desde {node.name if node else '?'}, "
                         f"{auth.master_tag()}): v{cur['version'] if cur else '-'} → v{new['version']}")
    elif cur is not None:
        ident = _who(authorization, request, "users")
    else:
        ident = _identify_http(authorization, request)
        if ident.method != "token":
            if ident.has_token:
                _fail(401, "auth", "sin users.json, el primer push va con el token de la API de este bench")
            ident = _bootstrap_pusher(new, authorization, request, ident)
    try:
        doc = users.replace(new, by=ident.principal)
    except users.StaleVersion as e:
        _fail(409, "stale_version", str(e))
    except OSError as e:
        _fail(500, "unexpected", f"no se pudo escribir users.json: {e}")
    return {"ok": True, "version": doc["version"], "mode": doc["mode"], "users": len(doc["users"])}


def _bootstrap_pusher(new: dict, authorization, request, ident: auth.Identity) -> auth.Identity:
    """Sin users.json en el bench: quién sube el primero. bench-master con la clave de su cuenta (rol master) del
    archivo que llega, o una persona que ese archivo hace admin y que Tailscale reconoce (ident.person)."""
    value = auth.bearer_value(authorization if isinstance(authorization, str) else None) or ""
    if value:
        name, _, key = value.partition(":")
        try:
            boot = auth.check_user(new, name, key)
        except auth.Denied as e:
            _fail(401, "auth", f"sin users.json en el bench, el push va como bench-master del archivo que se sube: "
                               f"{e.message}")
        if boot.role != "master":
            _fail(403, "forbidden", f"{name} no es bench-master en el archivo que se sube")
        return boot
    name = common.user_by_tailscale(new, ident.person.login) if ident.person else None
    entry = new["users"].get(name) if name else None
    if entry is None or entry.get("disabled"):
        _fail(401, "auth", "sin users.json en el bench, el primer push lo hace bench-master o un admin del archivo "
                           "que se sube, reconocido por Tailscale")
    if entry["role"] != "admin":
        _fail(403, "forbidden", f"{name} no es admin en el archivo que se sube")
    return auth.Identity("user", user=name, role="admin", via="tailscale", person=ident.person)


@app.get("/api/devices")
async def get_devices():
    return [dataclasses.asdict(d) for d in registry.list_devices()]


@app.get("/api/device/by-key/{device_key:path}")
async def get_device_by_key(device_key: str):
    device = registry.get_device_by_key(device_key)
    if device is None:
        raise HTTPException(status_code=404, detail=f"Device con key '{device_key}' no encontrado")
    return dataclasses.asdict(device)


# ---------- historial y consola ----------
# Van antes de /api/device/{tty:path}: ese path se come todo lo que sigue.

_TTY_RE = re.compile(r"(ttyUSB|esp-slot)\d+")
SEND_MAX = 256
BUSY_STATES = ("flashing", "erasing")
RESERVE_DEFAULT_S = 1800
# Tope de una reserva: 24 h. Más es un banco bloqueado por un agente que se
# olvidó de soltarla (y sin api_token nadie la puede forzar). Pasarse → 400
# (sin clamp: que el pedido no reserve algo distinto de lo que se pidió).
RESERVE_MAX_S = 24 * 3600


def _fail(status: int, error: str, message: str):
    """Error con `error` estable (el contrato del CLI, docs/specs/agents-cli.md
    §8.3) y un mensaje para humanos: {"detail": {"error", "message"}}."""
    raise HTTPException(status_code=status, detail={"error": error, "message": message})


def _agent_of(request) -> Optional[str]:
    """X-Espbench-Agent del pedido. Llamado directo (tests) puede no haber request, o ser un namespace con headers."""
    headers = getattr(request, "headers", None)
    try:
        return headers.get("x-espbench-agent") if headers is not None else None
    except AttributeError:
        return None


def _header(request, name: str) -> Optional[str]:
    headers = getattr(request, "headers", None)
    try:
        v = headers.get(name) if headers is not None else None
    except AttributeError:
        return None
    return v if isinstance(v, str) and v.strip() else None


def _request_identity(authorization, request) -> auth.Identity:
    """auth.identify_request con lo del pedido: Authorization (el parámetro: los tests lo pasan aparte), agente,
    On-Behalf y la persona de Tailscale del par (D15). Denied / AuthConfigError como HTTPException."""
    headers = getattr(request, "headers", None)
    try:
        headers.get("x")
    except AttributeError:
        headers = {}
    try:
        return auth.identify_request(headers, auth._peer(request),
                                     authorization=authorization if isinstance(authorization, str) else "")
    except auth.Denied as e:
        _fail(e.status, e.error, e.message)
    except auth.AuthConfigError as e:
        _fail(500, "auth_config", f"auth del bench: {e}")


def _who(authorization, request=None, need: str = "write") -> auth.Identity:
    """Quién hace el pedido y si puede (auth: rol y modo de users.json, api_token, la persona de Tailscale, el
    On-Behalf de bench-master). Llamado directo (tests), el default de Header() no es un str: cuenta como ausente.
    Con usuario y `X-Espbench-Session` (F2), la sesión del agente: el pedido es su heartbeat (sessions.touch; la
    registra si es nueva) y va en `ident.session`."""
    ident = _request_identity(authorization, request)
    denied = auth.allowed(ident, need)
    if denied is not None:
        _fail(denied.status, denied.error, denied.message)
    sid = _header(request, "x-espbench-session")
    if sid and ident.is_user:
        try:
            sessions.touch(sid.strip(), ident.principal, purpose=_header(request, "x-espbench-purpose"),
                           host=_header(request, "x-espbench-host"))
        except sessions.SessionError as e:
            _fail(e.status, e.error, e.message)
        ident = dataclasses.replace(ident, session=sid.strip())
    return ident


def _require_auth(authorization, request=None, need: str = "write") -> auth.Identity:
    """Alias de _who (nombre de antes de los usuarios)."""
    return _who(authorization, request, need)


def _check_tty(tty: str) -> None:
    if not _TTY_RE.fullmatch(tty):
        _fail(400, "bad_request", f"tty no válido: {tty}")


def _creds(body: dict, required: bool = True):
    user = str(body.get("lock_user") or "").strip()
    token = str(body.get("lock_token") or "").strip()
    if required and (not user or not token):
        _fail(400, "bad_request", "lock_user y lock_token requeridos (o un usuario, reconocido por Tailscale)")
    if any(v and not locks.valid_credential(v) for v in (user, token)):
        _fail(400, "bad_request", "lock_user y lock_token no pueden tener saltos de línea (ni ser '~auth')")
    return user, token


def _holder(ident: auth.Identity, body: dict, required: bool = True):
    """(user, token) del lock: con usuario, el principal y el centinela `~auth` (el par del body no cuenta);
    sin usuario, el par lock_user/lock_token de siempre."""
    holder = ident.lock_holder()
    if holder is not None:
        return holder
    return _creds(body, required=required)


def _who_detail(ident: auth.Identity, body: dict) -> dict:
    """`user` (el principal, o el lock_user del par) y `auth` (user | pair | token) para los eventos (§4.10)."""
    if ident.is_user:
        return {"user": ident.principal, "auth": "user"}
    pair_user = str(body.get("lock_user") or "").strip() or None
    if pair_user:
        return {"user": pair_user, "auth": "pair"}
    if ident.method == "token":
        return {"user": None, "auth": "token"}
    return {"user": None}


def _check_expect_mac(state: dict, expect_mac) -> None:
    """La escritura es para una placa (por MAC) y el tty puede tener otra (replug,
    renumeración): 409 device_changed."""
    if not expect_mac:
        return
    if locks.normalize_mac(state.get("mac")) != locks.normalize_mac(str(expect_mac)):
        _fail(409, "device_changed", f"en este tty está {state.get('mac') or 'una placa sin MAC'}, "
                                     f"no {expect_mac}")


def _forced(body: dict) -> bool:
    """Solo el booleano true fuerza ("false", 1 o "yes" no). El CLI nunca lo manda."""
    return body.get("force") is True


def _forced_by(body: dict, request, ident: Optional[auth.Identity] = None) -> dict:
    """Quién forzó, para el evento: el principal (o el lock_user del pedido, si vino) y el host.
    Llamado directo (tests, benchsim) no hay request."""
    client = getattr(request, "client", None)
    by = ident.principal if ident is not None and ident.is_user else str(body.get("lock_user") or "").strip() or None
    return {"forced": True, "by_user": by, "by_host": getattr(client, "host", None)}


def _check_can_force(ident: auth.Identity) -> None:
    """Forzar sobre lo de otro es de admin (§4.3). Sin usuario, como siempre (el dashboard después de confirmar)."""
    if ident.is_user and not ident.is_admin:
        _fail(403, "forbidden", f"forzar es de admin ({ident.principal} es {ident.role}): que lo suelte su dueño")


def _sibling_message(lock: locks.Lock) -> str:
    return f"la tiene tu agente '{lock.user}'" + (f" hasta {lock.expires_iso()}" if lock.expires else "") + \
        ": entre agentes del mismo usuario no se pisan (que la suelte, o soltala vos como su usuario)"


def _check_reservation(tty: str, body: dict, ident: Optional[auth.Identity] = None) -> bool:
    """A3: una reserva (lock con vencimiento) bloquea send/command de otros. El
    lock permanente del flash no (si no, la consola del dashboard muere en toda
    placa flasheada). `force: true` la saltea (el dashboard, después de
    confirmar; con usuario, solo admin). `require_reservation: true` (el CLI): la
    escritura solo sale si el pedido tiene la reserva vigente (suya, de su usuario
    o de su agente: locks.relation), en el mismo pedido (sin carrera entre
    chequear y escribir) → 423 reservation_lost. Devuelve True si forzó."""
    ident = ident if ident is not None else auth.Identity("none")
    lock = locks.read(tty)
    user, token = _holder(ident, body, required=False)
    rel = locks.relation(lock, user, token) if lock is not None else None
    if body.get("require_reservation") is True:
        if lock is None or not lock.reservation or rel not in locks.MINE:
            _fail(423, "reservation_lost", _lost_message(lock, user, rel))
        return False
    if lock is None or not lock.reservation or rel in locks.MINE:
        return False
    if _forced(body):
        _check_can_force(ident)
        return True
    if rel == locks.SIBLING:
        _fail(409, "locked", _sibling_message(lock))
    _fail(423, "locked", f"reservada por '{lock.user}' hasta {lock.expires_iso()}")


def _lost_message(lock: Optional[locks.Lock], user: str, rel: Optional[str] = None) -> str:
    if lock is None:
        return "la reserva venció o la soltaron (no hay lock)"     # el CLI agrega cómo volver a reservar
    if not lock.reservation:
        return f"no hay reserva: hay un lock de flash de '{lock.user}' (sin vencimiento)"
    if rel == locks.SIBLING:
        return _sibling_message(lock)
    if lock.user == user:
        return f"la reserva es de '{lock.user}' pero con otro lock_token (hasta {lock.expires_iso()})"
    return f"la reserva ya no es tuya: la tiene '{lock.user}' hasta {lock.expires_iso()}"


def _tmux_failed(tty: str, stderr: str):
    """tmux sin la sesión del device: el proceso de la placa no corre (o se
    está relanzando). session_down, no un error interno."""
    _fail(502, "session_down", f"la sesión esp32_{tty} no responde ({stderr}): el proceso de la placa no "
                               "corre; `espbench restart-session` o esperar a que esp32_tmux.sh la relance")


async def _run(cmd: list):
    """subprocess.run en un thread: un handler async que lo llama directo frena
    el event loop entero (los demás pedidos, el WebSocket del vivo) mientras dura
    (`devremote --reset` tarda segundos)."""
    return await asyncio.to_thread(subprocess.run, cmd, capture_output=True, text=True)


def _record(state: dict, type_: str, detail: dict, cursor: Optional[str] = None) -> Optional[str]:
    """Evento del api en el events.jsonl de la placa que está en el tty. Que no se
    pueda registrar no rompe la escritura."""
    log_path = state.get("log_path")
    if not log_path:
        return None
    try:
        if cursor is None:
            ev = events.record(log_path, type_, detail)
            return ev["cursor"] if ev else None
        events.append(paths.events_file_beside(log_path), events.make(type_, cursor, detail, by="api"))
        return cursor
    except OSError:
        return None


# ---------- lecturas por placa (device_key, SN o MAC) ----------
# Funcionan con la placa desconectada: los datos viven en devices/<MAC>/. La
# sesión "actual" de una placa desconectada es la última (su output.log).
# Handlers sync: leen archivos, FastAPI los corre en un threadpool.

_RANGE_STATUS = {"bad_anchor": 400, "bad_request": 400, "cursor_expired": 410, "not_found": 404}


def _board_mac(key: str) -> str:
    mac = DevicesFile().resolve_board(key)
    if mac is None or not paths.device_home(mac).is_dir():
        _fail(404, "not_found", f"no hay placa '{key}' (device_key, SN o MAC)")
    return mac


def _board_live(mac: str) -> bool:
    """Hay un proceso vivo escribiendo el output.log de esa placa."""
    log = str(paths.device_output_log(mac))
    # run/<tty>.json queda en "disconnected" a propósito (esp32_tmux.sh): si la
    # placa volvió en otro tty hay dos con el mismo log_path.
    return any(state.get("log_path") == log and state.get("state") != "disconnected"
               and runstate.pid_alive(state.get("pid"))
               for state in runstate.list_all().values())


def _range_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except logrange.RangeError as e:
        _fail(_RANGE_STATUS.get(e.error, 400), e.error, e.message)


@app.get("/api/board/{key}/log")
def board_log(key: str, since: Optional[str] = None, until: Optional[str] = None,
              around: Optional[str] = None, before: Optional[str] = None, after: Optional[str] = None,
              max_lines: Optional[str] = None, grep: Optional[str] = None, src: Optional[str] = None,
              raw: bool = False, echo: Optional[str] = None, cat: Optional[str] = None,
              level: Optional[str] = None):
    """Rango del log (docs/specs/agents-cli.md §5 y §7.3). `cat`/`level`: filtro por categoría y nivel
    (logcat; la respuesta trae `filter` si se pidió, así un cliente sabe que el bench filtra)."""
    mac = _board_mac(key)
    return _range_call(logrange.read_range, paths.device_home(mac), since=since, until=until, around=around,
                       before=before, after=after, max_lines=max_lines, grep=grep, src=src, raw=raw,
                       echo=echo, live=_board_live(mac), cat=cat, level=level)


def _board_names() -> dict:
    """MAC (sin separadores) → nombre de la placa, para las placas conectadas al WiFi del banco."""
    return {locks.normalize_mac(d.mac): d.device_key or d.sn or d.mac
            for d in registry.list_devices() if d.mac}


@app.get("/api/wifi")
def wifi_status():
    """WiFi del banco (benchwifi, docs/specs/bench-wifi.md): `available` false sin dongle configurado."""
    return benchwifi.status(_board_names())


@app.post("/api/wifi")
async def wifi_change(body: dict = Body(...), authorization: Optional[str] = Header(None), request: Request = None):
    """Prende (`action: on`, `for_s` opcional: default 8 h, máx 12 h) o apaga el WiFi del banco. 423 si una
    placa está reservada por otro (salvo `force`), 409 unsupported sin WiFi. Evento `wifi` en cada placa."""
    ident = _who(authorization, request)
    lock_user, lock_token = _holder(ident, body, required=False)
    try:
        user = ident.principal if ident.is_user else (board_meta.clean_user(body.get("user")) or lock_user or None)
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    if _forced(body):
        _check_can_force(ident)
    forced_by = _forced_by(body, request, ident) if _forced(body) else None
    try:
        return await asyncio.get_running_loop().run_in_executor(None, lambda: benchwifi.change(
            body.get("action"), body.get("for_s"), user=user, lock_user=lock_user, lock_token=lock_token,
            force=_forced(body), forced_by=forced_by, boards=_board_names()))
    except benchwifi.WifiError as e:
        _fail(e.status, e.error, e.message)


@app.post("/api/wifi/degrade")
async def wifi_degrade(body: dict = Body(...), authorization: Optional[str] = Header(None), request: Request = None):
    """Degrada el WiFi de una placa del banco por MAC (`action: set`: `mac`, `delay_ms`, `jitter_ms`, `loss_pct`,
    `rate_kbit`, `limit`, `for_s`; vence solo) o la restaura (`action: clear`, con `mac` o sin ella para todas). 409
    `wifi_off` con el WiFi apagado, 423 si la placa está reservada por otro (salvo `force`). Evento `wifi` en cada placa."""
    ident = _who(authorization, request)
    lock_user, lock_token = _holder(ident, body, required=False)
    try:
        user = ident.principal if ident.is_user else (board_meta.clean_user(body.get("user")) or lock_user or None)
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    if _forced(body):
        _check_can_force(ident)
    forced_by = _forced_by(body, request, ident) if _forced(body) else None
    try:
        return await asyncio.get_running_loop().run_in_executor(None, lambda: benchwifi.degrade(
            body.get("action"), body.get("mac"), delay_ms=body.get("delay_ms"), jitter_ms=body.get("jitter_ms"),
            loss_pct=body.get("loss_pct"), rate_kbit=body.get("rate_kbit"), limit=body.get("limit"),
            for_s=body.get("for_s"), user=user, lock_user=lock_user, lock_token=lock_token,
            force=_forced(body), forced_by=forced_by, boards=_board_names()))
    except benchwifi.WifiError as e:
        _fail(e.status, e.error, e.message)


@app.post("/api/wifi/config")
async def wifi_config(body: dict = Body(...), authorization: Optional[str] = Header(None), request: Request = None):
    """SSID, clave (vacía o ausente = la que ya estaba) y canal de la red del bench (benchwifi.configure). La clave
    nunca se devuelve. Con la red prendida y una placa reservada por otro: 423 (salvo `force`)."""
    ident = _who(authorization, request)
    lock_user, lock_token = _holder(ident, body, required=False)
    try:
        user = ident.principal if ident.is_user else (board_meta.clean_user(body.get("user")) or lock_user or None)
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    if _forced(body):
        _check_can_force(ident)
    forced_by = _forced_by(body, request, ident) if _forced(body) else None
    try:
        return await asyncio.get_running_loop().run_in_executor(None, lambda: benchwifi.configure(
            body.get("ssid"), body.get("password"), body.get("channel"), user=user, lock_user=lock_user,
            lock_token=lock_token, force=_forced(body), forced_by=forced_by, boards=_board_names()))
    except benchwifi.WifiError as e:
        _fail(e.status, e.error, e.message)


@app.get("/api/log-categories")
def log_categories():
    """Catálogo de categorías del log (logcat): el del bench (meta/log_categories.json) o el default,
    con banco y otros al final. `error` si el archivo del bench está roto (se usa el default)."""
    return logcat.public(logcat.load())


@app.get("/api/board/{key}/events")
def board_events(key: str, type: Optional[str] = None, since: Optional[str] = None,
                 limit: Optional[str] = None, order: Optional[str] = None, counts: bool = False):
    """Eventos de la placa (events.jsonl), por (sesión, offset): los últimos
    `limit`, o los primeros desde since con order=asc; `more` si quedaron más.
    counts=1: además el conteo por tipo de todos (para los chips del dashboard)."""
    mac = _board_mac(key)
    return _range_call(logrange.list_events, paths.device_home(mac), types=type, since=since, limit=limit,
                       order=order, counts=counts)


@app.get("/api/board/{key}/test")
def board_test(key: str):
    """La última corrida de `espbench test` de la placa, con cada caso (testrun.py). null si nunca corrió una."""
    return {"run": testrun.detail(_board_mac(key), time.time())}


@app.get("/api/device/{tty}/jobs")
async def device_jobs(tty: str, limit: int = 30):
    _check_tty(tty)
    return history.list_jobs(tty, registry._get_tty_mac(tty), limit=max(1, min(limit, 200)))


@app.get("/api/device/{tty}/jobs/{job_id}/log", response_class=PlainTextResponse)
async def device_job_log(tty: str, job_id: str):
    _check_tty(tty)
    text = history.job_log(tty, registry._get_tty_mac(tty), job_id)
    if text is None:
        raise HTTPException(status_code=404, detail=f"job '{job_id}' sin log")
    return text


@app.get("/api/device/{tty}/sessions")
async def device_sessions(tty: str):
    _check_tty(tty)
    return history.list_sessions(tty, registry._get_tty_mac(tty))


@app.get("/api/device/{tty}/sessions/{name}")
async def device_session(tty: str, name: str, download: bool = False):
    _check_tty(tty)
    mac = registry._get_tty_mac(tty)
    path = history.session_path(tty, mac, name)
    if path is None:
        raise HTTPException(status_code=404, detail=f"sesión '{name}' no encontrada")
    if download:
        return FileResponse(path, media_type="text/plain", filename=f"{tty}_{name}")
    return PlainTextResponse(history.read_session(tty, mac, name) or "")


def send_keys_cmds(session: str, text: str, enter: bool) -> list:
    """Comandos tmux para escribir `text` en la consola del monitor. `-l`: literal,
    así "C-r" o "Enter" dentro del texto no se interpretan como teclas."""
    cmds = []
    if text:
        cmds.append(["tmux", "send-keys", "-t", session, "-l", text])
    if enter:
        cmds.append(["tmux", "send-keys", "-t", session, "Enter"])
    return cmds


@app.post("/api/device/{tty}/send")
async def device_send(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                      request: Request = None):
    """Manda texto por el serial del device (a través del monitor en tmux).
    Devuelve el cursor del log previo al envío (desde ahí se busca la
    respuesta) y lo registra como evento `send`."""
    ident = _who(authorization, request)
    _check_tty(tty)
    text = str(body.get("text", ""))
    enter = bool(body.get("enter", True))
    if len(text) > SEND_MAX:
        _fail(400, "bad_request", f"texto de más de {SEND_MAX} caracteres")
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        _fail(400, "bad_request", "caracteres de control no permitidos")
    if not text and not enter:
        _fail(400, "bad_request", "nada para mandar")
    _creds(body, required=False)
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    if state.get("state") in BUSY_STATES:
        _fail(409, "busy", f"device ocupado ({state['state']})")
    forced = _check_reservation(tty, body, ident)
    cursor = events.log_end_cursor(state["log_path"]) if state.get("log_path") else None
    session = f"esp32_{tty}"
    for cmd in send_keys_cmds(session, text, enter):
        try:
            r = await _run(cmd)
        except FileNotFoundError:
            _fail(502, "unexpected", "tmux no disponible")
        if r.returncode != 0:
            _tmux_failed(tty, r.stderr.strip() or str(r.returncode))
    if cursor is not None:
        detail = {"text": text, "enter": enter, **_who_detail(ident, body)}
        if forced:
            detail.update(_forced_by(body, request, ident))
        _record(state, "send", detail, cursor)
    return {"ok": True, "session": session, "sent": text, "enter": enter, "cursor": cursor}


@app.post("/api/device/{tty}/test")
async def device_test(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                      request: Request = None):
    """Aviso de `espbench test` (client/unity_runner.py): phase start | case | result | end de una corrida. Actualiza
    la corrida de la placa (testrun.py: progreso y resultado para la card; dentro de la ventana, reinicios y panics
    no son problemas) y lo registra como evento `test` con el cursor del log al recibirlo. Como send: expect_mac y
    una reserva ajena bloquea (423)."""
    ident = _who(authorization, request)
    _check_tty(tty)
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    if not state.get("mac"):
        _fail(409, "busy", f"la placa de {tty} todavía no tiene MAC ({state.get('state') or 'sin proceso'})")
    _check_reservation(tty, body, ident)
    cursor = events.log_end_cursor(state["log_path"]) if state.get("log_path") else None
    try:
        detail = testrun.apply(state["mac"], body, time.time(), cursor)
    except testrun.TestRunError as e:
        _fail(404 if e.error == "not_found" else 400, e.error, e.message)
    if not detail.get("repeated"):
        cursor = _record(state, "test", detail, cursor) if cursor else _record(state, "test", detail)
    return {"ok": True, "cursor": cursor, "run": testrun.view(state["mac"], time.time())}


@app.post("/api/device/{tty}/reserve")
async def device_reserve(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                         request: Request = None):
    """Reserva con vencimiento (docs/specs/agents-cli.md §6): con usuario, a nombre del principal; si no, con el
    par lock_user/lock_token (el mismo que el flash). Volver a reservar renueva el vencimiento; el usuario sobre
    una placa de su agente (o el agente sobre una de su usuario, D4) la renueva sin cambiar de dueño."""
    ident = _who(authorization, request)
    _check_tty(tty)
    user, token = _holder(ident, body)
    try:
        ttl = int(RESERVE_DEFAULT_S if body.get("ttl_s") is None else body["ttl_s"])
    except (TypeError, ValueError):
        _fail(400, "bad_request", "ttl_s tiene que ser un entero")
    if not 1 <= ttl <= RESERVE_MAX_S:
        _fail(400, "bad_request", f"ttl_s entre 1 y {RESERVE_MAX_S} (24 h): para más, renová la reserva")
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    if not state.get("mac"):
        # Sin MAC la reserva no puede atarse a la placa (replug/renumeración)
        _fail(409, "busy", f"la placa de {tty} todavía no tiene MAC ({state.get('state') or 'sin proceso'}): "
                           "reintentar cuando esté en monitoring")
    with locks.exclusive(tty):
        lock = locks.read(tty)
        holder = (user, token)
        session = ident.session
        if lock is not None:
            rel = locks.relation(lock, user, token)
            if rel == locks.MISMATCH:
                _fail(403, "token_mismatch", "par user/token incorrecto")
            if rel == locks.SIBLING:
                _fail(409, "locked", _sibling_message(lock))
            if rel == locks.OTHER:
                _fail(409, "locked", _locked_message(lock, tty))
            if rel in (locks.OWNER, locks.AGENT) and not lock.hold:
                holder = (lock.user, lock.token)        # renueva: sigue siendo de quien la tenía (un hold se reclama)
                session = lock.session if lock.kind is None else session
        new = locks.Lock(holder[0], holder[1], int(time.time()) + ttl, locks.normalize_mac(state.get("mac")), session)
        locks.write(tty, new)
    # Con la zona de la Pi (como lock_expires de /api/devices): el que lo lee puede estar en otra
    detail = {**_who_detail(ident, body), "expires": new.expires_iso_tz()}
    if detail.get("user") is None:
        detail["user"] = user
    if new.user != detail["user"]:
        detail["holder"] = new.user
    if new.session:
        detail["session"] = new.session
    if lock is not None and lock.hold:
        detail["claimed_hold"] = True
    _record(state, "reserve", detail)
    return {"ok": True, "tty": tty, "user": new.user, "expires": new.expires_iso_tz(), "mac": state.get("mac"),
            "session": new.session}


def _locked_message(lock: locks.Lock, tty: str) -> str:
    if lock.hold:
        return f"en espera para '{lock.user}' (cola de bench-master) hasta {lock.expires_iso()}"
    if lock.reservation:
        return f"la tiene '{lock.user}' hasta {lock.expires_iso()}"
    if lock.expires is not None:
        return (f"lock del flash de '{lock.user}' (vence {lock.expires_iso()}): que lo suelte con unlock/release, "
                f"o `espbench-admin unlock {tty}` en la Pi")
    return (f"lock permanente de '{lock.user}' (de su último flash): que lo suelte "
            f"con unlock/release, o `espbench-admin unlock {tty}` en la Pi")


@app.post("/api/device/{tty}/release")
async def device_release(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                         request: Request = None):
    """Suelta el lock (reserva o el del flash): el mismo principal o par, el usuario sobre su agente o el agente
    sobre su usuario (locks.relation). Evento `release` con el dueño que tenía (`user`) y quién la soltó
    (`by_user`) si es otro. `handoff_note` (§5.5, opcional): texto = la nota de la placa pasa a ser ese, para
    siempre; "" o null = se borra; sin el campo, la nota queda como estaba salvo que estuviera atada a esta reserva
    (notes.py): esa se borra."""
    ident = _who(authorization, request)
    _check_tty(tty)
    user, token = _holder(ident, body)
    note = None
    if "handoff_note" in body:
        try:
            note = board_meta.clean_note(body.get("handoff_note")) or ""
        except board_meta.MetaError as e:
            _fail(400, "bad_request", str(e))
    lock = _drop_lock(tty, user, token)
    if lock is None:
        return {"ok": True, "message": "no estaba bloqueado"}
    state = runstate.read(tty) or {}
    _record(state, "release", _release_detail(ident, body, lock, user))
    out = {"ok": True, "message": "liberado", "user": lock.user}
    mac = state.get("mac") or lock.mac
    if note is not None and mac:
        out["note"] = _handoff_note(mac, note, ident.principal if ident.is_user else user)
    notes.sweep(_devices_file)          # la nota atada a esta reserva (sin traspaso) se va con ella
    return out


def _handoff_note(mac: str, note: str, by: str) -> Optional[str]:
    """La nota al liberar (traspaso, §5.5). Que no se pueda guardar no frena el release."""
    bare = locks.normalize_mac(mac)
    mac_norm = ":".join(bare[i:i + 2] for i in range(0, 12, 2))
    try:
        r = _devices_file.set_meta(mac_norm, by, note=note, note_life={})
    except (KeyError, board_meta.MetaError, DevicesFileCorrupt, OSError) as e:
        taglog.warn(TAG, f"nota de traspaso de {mac_norm} no guardada: {e}")
        return None
    if r["note_changed"]:
        try:
            events.record(str(paths.device_output_log(mac_norm)), "note", {"text": note or None, "user": by,
                                                                          "handoff": True})
        except OSError:
            pass
    return r["entry"].get("note")


def _release_detail(ident: auth.Identity, body: dict, lock: locks.Lock, user: str) -> dict:
    who = _who_detail(ident, body)
    detail = {"user": lock.user, "expires": lock.expires_iso_tz()}
    if who.get("auth"):
        detail["auth"] = who["auth"]
    if (who.get("user") or user) != lock.user:
        detail["by_user"] = who.get("user") or user
    return detail


def _drop_lock(tty: str, user: str, token: str) -> Optional[locks.Lock]:
    """Borra el lock vigente si el pedido puede soltarlo (locks.MINE; 403/409 si no). None si no había."""
    with locks.exclusive(tty):
        lock = locks.read(tty)          # uno vencido no existe
        if lock is None:
            return None
        rel = locks.relation(lock, user, token)
        if rel == locks.SIBLING:
            _fail(409, "locked", _sibling_message(lock))
        if rel not in locks.MINE:
            if lock.token == locks.AUTH_TOKEN:
                _fail(403, "token_mismatch", f"la tiene '{lock.user}': solo su dueño la suelta (o un admin, Forzar)")
            _fail(403, "token_mismatch", "par user/token incorrecto")
        locks.remove(tty)
        return lock


# ---------- sesiones de agente (F2, spec bench-v3 §5) ----------

HOLD_MAX_S = 300


def _session_owner_ok(ident: auth.Identity, s: dict) -> bool:
    """El principal de la sesión, su usuario, o un admin."""
    return ident.is_admin or (ident.is_user and (ident.principal == s.get("principal")
                                                 or ident.user == locks.owner_of(s.get("principal") or "")))


@app.get("/api/sessions")
async def list_sessions(user: Optional[str] = None, authorization: Optional[str] = Header(None),
                        request: Request = None):
    """Sesiones vivas o sin señal (`status`: alive | stale), con sus placas (`boards`), `silent_s`, `stale_in` y
    `expires_in` (cuándo las suelta el reaper). `user`: solo las de ese usuario (y sus agentes)."""
    _who(authorization, request, "read")
    now = time.time()
    out = [sessions.view(x, now) for x in sessions.list_all(now)]
    if user:
        out = [x for x in out if locks.owner_of(x.get("principal") or "") == user]
    return {"sessions": out, "lease_s": sessions.LEASE_S, "grace_s": sessions.GRACE_S}


@app.post("/api/sessions/{sid}/heartbeat")
async def session_heartbeat(sid: str, body: Optional[dict] = Body(None), authorization: Optional[str] = Header(None),
                            request: Request = None):
    """`espbench agent ping`: la sesión sigue viva (la registra si es nueva). Solo el principal de la sesión."""
    ident = _who(authorization, request, "write")
    if not ident.is_user:
        _fail(401, "auth", "las sesiones son de un usuario, reconocido por Tailscale (+ X-Espbench-Agent)")
    body = body if isinstance(body, dict) else {}
    try:
        s = sessions.touch(sid, ident.principal, purpose=body.get("purpose"), host=body.get("host"))
    except sessions.SessionError as e:
        _fail(e.status, e.error, e.message)
    return {"ok": True, "session": sessions.view(s)}


@app.post("/api/sessions/{sid}/keep")
async def session_keep(sid: str, authorization: Optional[str] = Header(None), request: Request = None):
    """"Mantener" (D6): el dueño (o un admin) renueva una sesión de su agente que quedó sin señal."""
    ident = _who(authorization, request, "write")
    s = sessions.get(sid)
    if s is None:
        _fail(404, "not_found", f"no hay sesión {sid}")
    if not _session_owner_ok(ident, s):
        _fail(403, "forbidden", f"la sesión es de {s.get('principal')}: la mantiene su usuario o un admin")
    try:
        s = sessions.keep(sid, ident.principal or "admin-token")
    except sessions.SessionError as e:
        _fail(e.status, e.error, e.message)
    return {"ok": True, "session": sessions.view(s)}


@app.delete("/api/sessions/{sid}")
async def session_end(sid: str, authorization: Optional[str] = Header(None), request: Request = None):
    """`espbench agent stop`: suelta todo lo de la sesión (evento `release` con `reason: session_end`) y la borra.
    El principal de la sesión, su usuario o un admin."""
    ident = _who(authorization, request, "write")
    s = sessions.get(sid)
    if s is None:
        return {"ok": True, "released": [], "message": "no había sesión"}
    if not _session_owner_ok(ident, s):
        _fail(403, "forbidden", f"la sesión es de {s.get('principal')}: la termina él, su usuario o un admin")
    released = await asyncio.to_thread(sessions.end, sid, ident.principal or "admin-token")
    await asyncio.to_thread(notes.sweep, _devices_file)
    return {"ok": True, "released": released}


# ---------- lock de espera de la cola (D11, spec bench-v3 §7.5) ----------

@app.post("/api/device/{tty}/hold")
async def device_hold(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                      request: Request = None):
    """bench-master (rol `scheduler`, o un admin) retiene una placa libre para el primero de su cola: un lock
    `hold` a nombre de `principal`, de hasta 5 min. Nadie más la reserva ni le escribe; el principal (o su usuario)
    la reclama con POST /reserve. 409 `locked` si ya tiene cualquier lock. Evento `hold`."""
    ident = _who(authorization, request, "hold")
    _check_tty(tty)
    principal = str(body.get("principal") or "").strip()
    owner, _, agent = principal.partition("/")
    if not common.valid_user_name(owner) or (agent and not common.valid_agent_name(agent)):
        _fail(400, "bad_request", "principal inválido (usuario o usuario/agente)")
    try:
        ttl = int(body.get("ttl_s") or HOLD_MAX_S)
    except (TypeError, ValueError):
        _fail(400, "bad_request", "ttl_s tiene que ser un entero")
    if not 1 <= ttl <= HOLD_MAX_S:
        _fail(400, "bad_request", f"ttl_s entre 1 y {HOLD_MAX_S}")
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    if not state.get("mac"):
        _fail(409, "busy", f"la placa de {tty} todavía no tiene MAC")
    with locks.exclusive(tty):
        lock = locks.read(tty)
        if lock is not None:
            _fail(409, "locked", _locked_message(lock, tty))
        new = locks.Lock(principal, locks.AUTH_TOKEN, int(time.time()) + ttl, locks.normalize_mac(state.get("mac")),
                         kind=locks.HOLD)
        locks.write(tty, new)
    _record(state, "hold", {"user": principal, "expires": new.expires_iso_tz(), "by": ident.principal,
                            "queue": body.get("queue")})
    return {"ok": True, "tty": tty, "user": principal, "expires": new.expires_iso_tz(), "mac": state.get("mac")}


@app.delete("/api/device/{tty}/hold")
async def device_hold_drop(tty: str, authorization: Optional[str] = Header(None), request: Request = None):
    """Saca el hold (la entrada de la cola se canceló o venció). Solo un hold: una reserva no se toca."""
    ident = _who(authorization, request, "hold")
    _check_tty(tty)
    with locks.exclusive(tty):
        lock = locks.read(tty)
        if lock is None or not lock.hold:
            return {"ok": True, "message": "no había hold"}
        locks.remove(tty)
    _record(runstate.read(tty) or {}, "release", {"user": lock.user, "expires": lock.expires_iso_tz(),
                                                   "reason": "hold_dropped", "by_user": ident.principal})
    notes.sweep(_devices_file)
    return {"ok": True, "message": "hold sacado", "user": lock.user}


@app.get("/api/device/{tty:path}")
async def get_device(tty: str):
    device = registry.get_device(tty)
    if device is None:
        raise HTTPException(status_code=404, detail=f"Device '{tty}' not found")
    return dataclasses.asdict(device)


_devices_file = DevicesFile()


@app.get("/api/properties")
async def get_properties():
    """Propiedades de las placas: categorías fijas y los valores de este bench."""
    return {"categories": board_meta.catalog()}


@app.post("/api/properties/{cat}/values")
async def add_property_value(cat: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                             request: Request = None):
    """Agrega un valor a una categoría existente: {id, label?, desc?, warn?, exclude_pick?}
    (warn / exclude_pick solo en `estado`)."""
    _who(authorization, request, "meta")
    try:
        entry = board_meta.add_value(cat, body.get("id"), label=body.get("label"), desc=body.get("desc"),
                                     warn=body.get("warn") is True, exclude_pick=body.get("exclude_pick") is True)
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    taglog.info(TAG, f"propiedad nueva: {cat}={entry['id']}")
    return {"ok": True, "category": cat, "value": entry}


@app.delete("/api/properties/{cat}/values/{value}")
async def delete_property_value(cat: str, value: str, authorization: Optional[str] = Header(None),
                                request: Request = None):
    """Borra un valor si ninguna placa lo usa (409 in_use con cuáles). Rol admin."""
    _who(authorization, request, "admin")
    try:
        # Con el flock de devices.json: un PATCH que lo pone en el medio espera, y después
        # lo valida contra el catálogo ya sin el valor (set_meta valida con el mismo lock).
        _devices_file.locked(lambda data: board_meta.remove_value(
            cat, value, lambda c, v: _devices_file.props_in_use(c, v, data)))
    except DevicesFileCorrupt as e:
        _fail(500, "unexpected", str(e))
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    except board_meta.NotFoundError as e:
        _fail(404, "not_found", str(e))
    except board_meta.InUseError as e:
        _fail(409, "in_use", str(e))
    taglog.info(TAG, f"propiedad borrada: {cat}={value}")
    return {"ok": True}


@app.patch("/api/devices/{mac:path}")
async def patch_device(mac: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                       request: Request = None):
    """Datos de la placa en devices.json, por MAC. Cualquier combinación de:
    - `device_key`: renombrar.
    - `note`: texto corto (aviso, no lock); "" o null la borra. Evento `note`. Cuánto vive (notes.py): con una
      reserva vigente, hasta que se suelte; `note_ttl_s` (60 s a 30 días) = vence a esa hora; `note_keep: true` =
      para siempre (lo mismo que en una placa libre sin note_ttl_s).
    - `props` {cat: valor | [valores] | null}, `props_add` / `props_remove` {cat: valor(es)}:
      valores del catálogo (GET /api/properties); quitar vale para cualquiera. Evento `props`.
    - `ack: true`: da por vistos los panics y reinicios hasta ahora (ack_at, ack_by). Evento `ack`. `ack_note`
      (opcional, solo con ack): qué pasó ("panic esperado, probando OTA", "bug conocido, issue X"); va en el
      evento y en ack_note, y pisa la del ACK anterior.
    `user`: quién (va en note_by y en los eventos); con usuario, el principal (el `user` del body no cuenta);
    sin él, `<via>@<host>` (el dashboard manda via "dashboard") o el host del pedido."""
    ident = _who(authorization, request, "meta")
    bare = unquote(mac).upper().replace("-", "").replace(":", "")
    if not re.fullmatch(r"[0-9A-F]{12}", bare):
        _fail(400, "bad_request", f"MAC inválida: {mac}")
    mac_norm = ":".join(bare[i:i + 2] for i in range(0, 12, 2))
    wants_key = "device_key" in body
    wants_note = "note" in body
    wants_props = any(k in body for k in ("props", "props_add", "props_remove"))
    wants_ack = body.get("ack") is True
    if "ack_note" in body and not wants_ack:
        _fail(400, "bad_request", "ack_note va con ack: true")
    if not (wants_key or wants_note or wants_props or wants_ack):
        _fail(400, "bad_request", "nada para cambiar: device_key, note, props, props_add, props_remove o ack")
    device_key = str(body.get("device_key") or "").strip()
    if wants_key and not device_key:
        _fail(400, "bad_request", "device_key requerido")
    try:
        note = board_meta.clean_note(body.get("note")) if wants_note else None
        ack_note = board_meta.clean_text(body.get("ack_note"), "la nota del ACK", board_meta.NOTE_MAX) or None
        ttl_s, keep = notes.parse_life(body.get("note_ttl_s"), body.get("note_keep"))
        user = board_meta.clean_user(body.get("user"))
        board_meta.plan_props(body.get("props"), body.get("props_add"), body.get("props_remove"))   # antes de renombrar
    except (board_meta.MetaError, notes.NoteLifeError) as e:
        _fail(400, "bad_request", str(e))
    if ident.is_user:
        user = ident.principal
    if user is None:       # sin user: quién lo mandó ("dashboard@10.0.0.9") o solo el host
        host = getattr(getattr(request, "client", None), "host", None)
        via = str(body.get("via") or "")
        user = f"{via}@{host}" if re.fullmatch(r"[a-z][a-z0-9-]{0,15}", via) and host else host
    if wants_key:
        try:
            _devices_file.update_device_key(mac_norm, device_key)
        except Exception as e:
            _fail(500, "unexpected", str(e))
    out = {"ok": True}
    if wants_note or wants_props or wants_ack:
        try:
            r = _devices_file.set_meta(mac_norm, user, note=note, props=body.get("props"),
                                       props_add=body.get("props_add"), props_remove=body.get("props_remove"),
                                       ack=wants_ack, ack_note=ack_note,
                                       note_life=notes.life(mac_norm, ttl_s, keep) if note else None)
        except KeyError:
            _fail(404, "not_found", f"no hay placa {mac_norm} en devices.json")
        except board_meta.MetaError as e:
            _fail(400, "bad_request", str(e))
        except DevicesFileCorrupt as e:
            _fail(500, "unexpected", f"{e} (no se escribió nada: revisarlo en la Pi)")
        except OSError as e:
            _fail(500, "unexpected", f"no se pudo escribir devices.json: {e}")
        entry = r["entry"]
        log = str(paths.device_output_log(mac_norm))
        how = _who_detail(ident, body).get("auth")
        who = {"user": user, **({"auth": how} if how else {})}
        try:
            if r["note_changed"]:
                life = {"expires": entry["note_expires"]} if entry.get("note_expires") else \
                    {"until": "release"} if entry.get("note_lock") else {}
                events.record(log, "note", {"text": note, **who, **life})
            if r["props_changes"]:
                events.record(log, "props", {"changes": r["props_changes"], **who})
            if wants_ack:
                events.record(log, "ack", {**who, **({"note": ack_note} if ack_note else {})})
        except OSError:
            pass        # que no se pueda registrar no rompe la escritura
        out.update(note=entry.get("note"), note_by=entry.get("note_by"), note_at=entry.get("note_at"),
                   note_expires=entry.get("note_expires"), note_on_release=bool(entry.get("note_lock")),
                   props=dict(entry.get("props") or {}), ack_at=entry.get("ack_at"), ack_by=entry.get("ack_by"),
                   ack_note=entry.get("ack_note"))
    return out


@app.post("/api/device/{tty}/unlock")
async def device_unlock(tty: str, body: dict = Body(...), authorization: Optional[str] = Header(None),
                        request: Request = None):
    """Suelta el lock como release. `force: true` (solo el booleano; el dashboard,
    después de confirmar) lo suelta aunque sea de otro: con usuario, rol admin (el
    dueño sobre sus agentes no necesita forzar); sin usuario, **exige** que la Pi
    tenga /opt/esp/api_token (y el Bearer): sin token cualquiera en la red robaría
    una reserva → 403 force_disabled. Queda un evento `release` con el dueño
    anterior (`user`) y, si se forzó, quién (`by_user`, `by_host`)."""
    ident = _who(authorization, request)
    _check_tty(tty)
    forced = _forced(body)
    holder = ident.lock_holder()
    if forced and holder is not None and not ident.is_admin:
        lock = locks.read(tty)
        if lock is not None and locks.relation(lock, *holder) in locks.MINE:
            forced = False                  # lo suyo o de sus agentes: un release común
        else:
            _check_can_force(ident)
    if forced:
        if not ident.authenticated:
            try:
                has_token = bool(auth.read_token())
            except auth.AuthConfigError:
                has_token = True        # _who ya habría fallado
            if not has_token:
                _fail(403, "force_disabled", "forzar requiere /opt/esp/api_token o un usuario admin: que el dueño "
                                             "la suelte, o `espbench-admin unlock` en la Pi")
        with locks.exclusive(tty):
            lock = locks.read(tty)
            if lock is not None:
                locks.remove(tty)
    else:
        user, token = _holder(ident, body)
        lock = _drop_lock(tty, user, token)
    if lock is None:
        return {"ok": True, "message": "no estaba bloqueado"}
    if forced:
        detail = {"user": lock.user, "expires": lock.expires_iso_tz(), **_forced_by(body, request, ident)}
        how = _who_detail(ident, body).get("auth")
        if how:
            detail["auth"] = how
    else:
        detail = _release_detail(ident, body, lock, _holder(ident, body)[0])
    _record(runstate.read(tty) or {}, "release", detail)
    notes.sweep(_devices_file)
    return {"ok": True, "message": "desbloqueado", "user": lock.user, "forced": forced}


_COMMANDS = {
    "reset":      ["C-t", "C-r"],  # Ctrl+T Ctrl+R — reset via RTS
    "bootloader": ["C-t", "C-p"],  # Ctrl+T Ctrl+P — reset into bootloader
}

@app.post("/api/device/{tty}/command/{command}")
async def device_command(tty: str, command: str, body: Optional[dict] = Body(None),
                         authorization: Optional[str] = Header(None), request: Request = None):
    """Teclas al monitor (reset / bootloader). Body opcional: expect_mac,
    lock_user/lock_token (dueño de la reserva), force."""
    ident = _who(authorization, request)
    _check_tty(tty)
    if command not in _COMMANDS:
        _fail(400, "bad_request", f"Comando desconocido: {command}")
    body = body if isinstance(body, dict) else {}
    _creds(body, required=False)
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    if state.get("state") in BUSY_STATES:
        _fail(409, "busy", f"device ocupado ({state['state']})")
    forced = _check_reservation(tty, body, ident)
    # Cursor ANTES de las teclas, como en send: el rst: de un reset sale en ms y
    # quedaría antes del cursor (reset --verify, que busca el boot desde ahí, no lo vería).
    cursor = events.log_end_cursor(state["log_path"]) if state.get("log_path") else None
    session = f"esp32_{tty}"
    for key in _COMMANDS[command]:
        try:
            r = await _run(["tmux", "send-keys", "-t", session, key])
        except FileNotFoundError:
            _fail(502, "unexpected", "tmux no disponible")
        if r.returncode != 0:
            _tmux_failed(tty, r.stderr.strip() or str(r.returncode))
        await asyncio.sleep(0.05)
    detail = {"command": command, **_who_detail(ident, body)}
    if forced:
        detail.update(_forced_by(body, request, ident))
    cursor = _record(state, "command", detail, cursor)
    return {"ok": True, "command": command, "session": session, "cursor": cursor}


@app.post("/api/device/{tty}/devremote-reset")
async def devremote_reset(tty: str, body: Optional[dict] = Body(None), authorization: Optional[str] = Header(None),
                          request: Request = None):
    """Mata y relanza el proceso de la placa. Como send/command: una reserva
    ajena lo bloquea (423, `force` del dashboard), `require_reservation` y
    `expect_mac` del CLI. Queda un evento `command` (command=restart-session,
    con quién forzó si se forzó), con el cursor previo: es el fin de esa sesión."""
    ident = _who(authorization, request)
    _check_tty(tty)   # ttyUSBN o esp-slotK: devremote resuelve el nombre.
    body = body if isinstance(body, dict) else {}
    state = runstate.read(tty) or {}
    _check_expect_mac(state, body.get("expect_mac"))
    forced = _check_reservation(tty, body, ident)
    _creds(body, required=False)
    cursor = events.log_end_cursor(state["log_path"]) if state.get("log_path") else None
    result = await _run(["/usr/local/bin/devremote", "--reset", tty])
    if result.returncode == 0 and cursor is not None:
        detail = {"command": "restart-session", **_who_detail(ident, body)}
        if forced:
            detail.update(_forced_by(body, request, ident))
        _record(state, "command", detail, cursor)
    return {"ok": result.returncode == 0, "stdout": result.stdout, "stderr": result.stderr}


# ---------- el bench entero: salud de la máquina y actividad de las placas ----------

@app.get("/api/bench/health")
async def bench_health():
    """Temperatura, RAM, disco, carga y uptime de la máquina del bench."""
    return await asyncio.to_thread(benchinfo.health)


@app.patch("/api/bench")
async def patch_bench(body: dict = Body(...), authorization: Optional[str] = Header(None), request: Request = None):
    """Override manual de la ubicación: `location` (texto hasta 60 caracteres, `source: "manual"`; p. ej.
    si la IP sale por una VPN y da otra ciudad); "" o null lo borra y vuelve la automática (geo.py). Rol admin."""
    _who(authorization, request, "admin")
    if "location" not in body:
        _fail(400, "bad_request", "nada para cambiar: location")
    try:
        geo.set_manual(body.get("location"))
    except board_meta.MetaError as e:
        _fail(400, "bad_request", str(e))
    except OSError as e:
        _fail(500, "unexpected", f"no se pudo guardar la ubicación: {e}")
    loc = geo.location()
    taglog.info(TAG, f"ubicación del bench: {(loc or {}).get('label') or '(sin ubicación)'} "
                     f"({(loc or {}).get('source') or '-'})")
    return {"ok": True, "location": loc}


@app.post("/api/bench/location/refresh")
async def refresh_bench_location(authorization: Optional[str] = Header(None), request: Request = None):
    """Vuelve a averiguar la ubicación por IP ya, sin esperar al próximo arranque o a las 24 h (geo.py).
    Si hay override manual, se actualiza la automática guardada pero `location` sigue siendo la fija.
    409 si la geolocalización está desactivada; 502 si los servicios no contestan (queda la guardada). Rol admin."""
    _who(authorization, request, "admin")
    if geo.disabled():
        _fail(409, "geo_disabled", "la geolocalización está desactivada en este bench (/opt/esp/geo_disabled)")
    d = await asyncio.to_thread(geo.refresh)
    if not d or d.get("stale"):
        _fail(502, "unexpected", "no pude averiguar la ubicación por IP (sin red o los servicios no contestan)")
    return {"ok": True, "location": geo.location()}


def _cleanup_days(days) -> int:
    try:
        days = int(days)
    except (TypeError, ValueError):
        _fail(400, "bad_request", "days tiene que ser un entero")
    if not cleanup.MIN_DAYS <= days <= cleanup.MAX_DAYS:
        _fail(400, "bad_request", f"days entre {cleanup.MIN_DAYS} y {cleanup.MAX_DAYS}")
    return days


@app.get("/api/bench/cleanup")
async def get_cleanup(days: int = cleanup.DEFAULT_DAYS):
    """Vista previa de la limpieza (cleanup.py): cuántas sesiones de log rotadas y flasheos de más de `days` días se
    borrarían y cuánto pesan. Solo lee."""
    days = _cleanup_days(days)
    items = await asyncio.to_thread(cleanup.plan, days)
    return cleanup.summary(items, days)


@app.post("/api/bench/cleanup")
async def post_cleanup(body: Optional[dict] = Body(None), authorization: Optional[str] = Header(None),
                       request: Request = None):
    """Borra las sesiones de log rotadas y los flasheos de más de `days` días (default 14); de cada placa queda el
    último flasheo y la sesión en curso. Como root (`sudo -n`): devices/<MAC>/ no es del api. Rol admin."""
    _who(authorization, request, "admin")
    body = body if isinstance(body, dict) else {}
    days = _cleanup_days(body.get("days", cleanup.DEFAULT_DAYS))
    cmd = ["sudo", "-n", sys.executable, "-m", "server.cleanup", "--days", str(days), "--json",
           "--base", str(paths.esp_base())]
    try:
        r = await _run(cmd)
    except FileNotFoundError as e:
        _fail(502, "cleanup_unavailable", f"no se pudo lanzar la limpieza: {e}")
    try:
        res = json.loads(r.stdout)
    except ValueError:
        res = None
    if r.returncode != 0 or not isinstance(res, dict):
        _fail(502, "cleanup_unavailable", f"la limpieza falló: {(r.stderr or r.stdout).strip()[-500:]}")
    taglog.info(TAG, f"limpieza > {days} días: {res['sessions']['count']} sesiones, {res['jobs']['count']} jobs, "
                     f"{res['freed_bytes'] / 1e6:.1f} MB liberados, {len(res.get('errors') or [])} errores")
    return {"ok": True, **res}


@app.get("/api/activity")
async def bench_activity(hours: int = 24):
    """Por placa: reinicios, panics, flashes, boot loops y reservas por hora, y
    los eventos recientes que merecen un aviso."""
    hours = max(1, min(hours, 168))
    devices = [dataclasses.asdict(d) for d in registry.list_devices()]
    return await asyncio.to_thread(benchinfo.activity, devices, hours)


# ---------- update del bench (espbench-update) ----------

@app.get("/api/update")
async def get_update():
    """Último espbench-update (`status`, None si nunca corrió) y si el bench está
    fijo en una rama/tag/commit (`pin`; None = sigue los releases)."""
    return {"version": _read_first_line(paths.version_file()) or "dev",
            "pin": bench_update.read_pin(), "status": bench_update.read_status()}


@app.post("/api/update")
async def post_update(body: Optional[dict] = Body(None), authorization: Optional[str] = Header(None),
                      request: Request = None):
    """Actualiza el bench en segundo plano. `{"ref": "<rama|tag|commit>"}` lo deja
    fijo ahí (para probar algo sin release); sin `ref`, al último release y sigue
    los releases. Reinicia el dashboard: el resultado se ve en GET /api/update. Rol admin."""
    _who(authorization, request, "admin")
    body = body if isinstance(body, dict) else {}
    ref = str(body.get("ref") or "").strip()
    force = body.get("force") is True
    if ref and not bench_update.valid_ref(ref):
        _fail(400, "bad_request", f"ref no válida: {ref!r}")
    st = bench_update.read_status() or {}
    if st.get("state") == "running":
        _fail(409, "busy", f"ya hay un update corriendo ({st.get('message', '')})")
    if not force:
        reason = bench_update.busy_reason()
        if reason:
            _fail(409, "busy", f"bench ocupado: {reason} (force: true para actualizar igual)")
    unit = f"espbench-update-manual-{int(time.time())}"
    try:
        r = await _run(bench_update.start_command(ref or None, force=force, unit=unit))
    except FileNotFoundError as e:
        _fail(502, "update_unavailable", f"no se pudo lanzar el update: {e}")
    if r.returncode != 0:
        _fail(502, "update_unavailable", f"no se pudo lanzar el update: {(r.stderr or r.stdout).strip()}")
    taglog.info(TAG, f"update pedido: {ref or 'último release'} (unit {unit})")
    return {"ok": True, "ref": ref or None, "unit": unit}


@app.websocket("/ws/device/{tty:path}")
async def ws_device(websocket: WebSocket, tty: str):
    await streamer.subscribe(tty, websocket)


class _RequireLogin:
    """D3: con users.json en mode required, toda la API (también leer) y el WebSocket piden usuario. Los handlers de
    escritura chequean su rol; esto cubre las lecturas, que no lo hacen. Abiertos siempre: /api/version (la
    identidad del bench para el discovery, y le dice al dashboard que pida login) y /api/whoami (chequea solo).
    El WebSocket acepta `?ticket=` (POST /api/ws-ticket, un solo uso) o el header Authorization (el CLI). Lo
    estático (el dashboard, que tiene el login) no se toca. Sin users.json o en optional, no hace nada."""

    OPEN = ("/api/version", "/api/whoami")

    def __init__(self, app, tickets: Optional[auth.WsTickets] = None):
        self.app = app
        self.tickets = tickets

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path") or ""
            guarded = (path.startswith("/api/") or path.startswith("/ws/")) and path not in self.OPEN
            if guarded and not (scope["type"] == "http" and scope.get("method") == "OPTIONS") and _mode_required():
                denied = await asyncio.to_thread(self._check, scope)        # el whois de Tailscale puede tardar
                if denied is not None:
                    if scope["type"] == "websocket":
                        await send({"type": "websocket.close", "code": 4401})
                        return
                    body = json.dumps({"detail": {"error": denied.error, "message": denied.message}}).encode()
                    await send({"type": "http.response.start", "status": denied.status,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"content-length", str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
            if guarded and scope["type"] == "http" and scope.get("method") in ("GET", "HEAD"):
                await asyncio.to_thread(self._heartbeat, scope)
        await self.app(scope, receive, send)

    @staticmethod
    def _heartbeat(scope) -> None:
        """F2: una lectura con X-Espbench-Session también es señal de vida de la sesión (las escrituras la tocan en
        _who). Best effort: un error acá no frena la lectura."""
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        sid = (headers.get("x-espbench-session") or "").strip()
        if not sid:
            return
        try:
            ident = auth.identify_request(headers, (scope.get("client") or (None,))[0])
            if ident.is_user:
                sessions.touch(sid, ident.principal, purpose=headers.get("x-espbench-purpose"),
                               host=headers.get("x-espbench-host"))
        except (auth.Denied, auth.AuthConfigError, sessions.SessionError, OSError):
            pass

    def _check(self, scope) -> Optional[auth.Denied]:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        if scope["type"] == "websocket":
            from urllib.parse import parse_qs
            ticket = (parse_qs((scope.get("query_string") or b"").decode("latin-1")).get("ticket") or [None])[0]
            tickets = self.tickets if self.tickets is not None else ws_tickets
            if ticket is not None:
                return None if tickets.consume(ticket) is not None else \
                    auth.Denied(401, "auth", "ticket del WebSocket inválido o vencido: pedir otro (POST /api/ws-ticket)")
        try:
            auth.require(auth.identify_request(headers, (scope.get("client") or (None,))[0]), "read")
        except auth.Denied as e:
            return e
        except auth.AuthConfigError as e:
            return auth.Denied(500, "auth_config", f"auth del bench: {e}")
        return None


app.add_middleware(_RequireLogin)


class _RevalidatedStaticFiles(StaticFiles):
    """Estáticos con `Cache-Control: no-cache`: el navegador revalida (ETag, 304)
    en cada carga. Sin esto, después de un update seguía usando el JS/CSS viejo."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", _RevalidatedStaticFiles(directory=str(DASHBOARD_DIR), html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
