#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auth.py — quién hace cada pedido y qué puede hacer (docs/specs/bench-v3.md §4).

Dos fuentes, las dos opcionales y releídas en cada pedido (crearlas o cambiarlas no requiere reiniciar nada):

- `/opt/esp/api_token` (paths.api_token_file()): un token por bench. Sin users.json es lo de siempre: si existe,
  las escrituras piden `Authorization: Bearer <token>`. Con users.json vale como **admin heredado** (principal
  `admin-token`, §4.7). remote_esp32.py lo usa como token del flash cuando no viene --token.
- `meta/users.json` (users.py): usuarios con rol. Las **personas** (user, admin) se identifican solo por Tailscale
  (abajo); `Authorization: Bearer <usuario>:<clave>` vale solo para las **cuentas de sistema** (master, archiver,
  scheduler: bench-master, que corre en un nodo con tag). Un Bearer `usuario:clave` de una persona es 401 con un
  mensaje que dice que es por Tailscale (2026-12-09). `X-Espbench-Agent: <agente>`, opcional: el pedido lo hace un
  agente de ese usuario. El **principal** es `usuario` o `usuario/agente`; el dueño, siempre `usuario` (§4.3).

`identify(authorization, agent)` → Identity (o Denied si la credencial vino y está mal). `require(source, need)`
decide por rol y modo (tabla de §4.4):

    need       roles                      sin credencial
    read       todos (master incluido)    sí, salvo mode required
    write      user, admin                como siempre: si hay api_token, no (lo pide); sin token, sí (el par)
    meta       user, admin                ídem
    admin      admin                      ídem
    users_read user, admin, master        no
    users      admin, master              no   (master: el dueño de users.json, D15)
    archive    admin, archiver, master    no
    hold       admin, scheduler           no   (lock de espera de la cola, F4/D11)

`mode: required` → sin persona de Tailscale (ni cuenta de sistema, ni api_token) es 401, también para leer (D3).
Sin users.json, todo como antes.

Tailscale (D15, tsid.py): sin Bearer, la persona detrás del pedido sale de Tailscale (whois de la IP del que llama,
o los headers de `tailscale serve` si el pedido viene del propio nodo) y se busca en el `tailscale: [logins]` de
users.json. Un nodo con tag no es una persona. bench-master (rol `master`) habla por una persona con
`X-Espbench-On-Behalf: <usuario>` (+ `X-Espbench-Agent`): solo se acepta de ese rol. `identify_request(headers,
peer)` junta todo; `Identity.via` dice cómo se identificó: key (cuenta de sistema) | tailscale | master | token |
adopt.

Adopción de users.json por bench-master (`adopt_by_master`): un bench cuyo users.json no tiene ningún usuario de rol
`master` (los v12 de antes de D15) no conoce la credencial del master. Acepta su `PUT /api/users` igual si el pedido
viene de otro equipo de la tailnet con `tag:benchmaster` (whois de la IP; los tags los pone un admin de la tailnet:
docs/security.md) y el Bearer es un usuario de rol `master` **del archivo que llega**. Después de la adopción, el
master ya es un usuario del bench y todo sigue por la vía normal. `ESPBENCH_MASTER_TAG` cambia el tag (`off` la
apaga).
"""
import dataclasses
import hmac
import os
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

from server import paths, tsid, users
import common  # noqa: E402  (en el path: lo pone users.py, como protocol.py)

# Identidad por Tailscale del proceso (api.py lo prende con tsid.from_env(); los tests lo cambian). Apagada por
# defecto: el proceso de cada placa (protocol.py) y las herramientas no hacen whois si no se pide.
tailscale = tsid.DISABLED

ADMIN_TOKEN_PRINCIPAL = "admin-token"
# Lo que se le dice a quien manda usuario + clave, o no se identificó en un bench que lo pide.
TAILSCALE_ONLY = ("las personas se identifican por Tailscale, sin clave: entrá desde un equipo de la tailnet con "
                  "tu login de Tailscale (sin Authorization; para un agente, ESPBENCH_USER + ESPBENCH_AGENT). Si no "
                  "tenés usuario: `espbench register` o \"Pedir acceso\" en bench-master")
MASTER_TAG = "tag:benchmaster"       # el tag del equipo de bench-master (docs/security.md)
TICKET_TTL_S = 30.0

_ROLES = {
    "read": ("user", "admin", "archiver", "scheduler", "master"),
    "write": ("user", "admin"),
    "meta": ("user", "admin"),
    "admin": ("admin",),
    "users_read": ("user", "admin", "master"),
    "users": ("admin", "master"),
    "archive": ("admin", "archiver", "master"),
    "hold": ("admin", "scheduler"),
}
# Sin credencial (y sin mode required): True = sí; "token" = como siempre (solo si el bench no tiene api_token);
# False = nunca.
_ANON = {"read": True, "write": "token", "meta": "token", "admin": "token", "users_read": False, "users": False,
         "archive": False, "hold": False}
NEEDS = tuple(_ROLES)


class AuthConfigError(Exception):
    """El archivo del token o users.json existe pero no se puede leer. Falla cerrado: sin poder leerlo no se
    escribe (y en users.json roto, tampoco se lee)."""


class Denied(Exception):
    """Pedido rechazado: status HTTP, `error` estable del contrato del CLI y mensaje."""

    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message


@dataclasses.dataclass(frozen=True)
class Identity:
    method: str                      # "user" (persona o cuenta de sistema) | "token" (api_token) | "none"
    user: Optional[str] = None       # dueño: el usuario, o "admin-token"
    agent: Optional[str] = None
    role: Optional[str] = None       # rol de users.json; "admin" para el api_token
    mode: Optional[str] = None       # mode de users.json al identificar (None = sin archivo)
    has_token: bool = False          # el bench tiene api_token
    session: Optional[str] = None    # sesión de agente (X-Espbench-Session, F2): la pone api._who
    via: Optional[str] = None        # key (cuenta de sistema) | tailscale | master (On-Behalf) | adopt (adopt_by_master)
    person: Optional[tsid.Person] = None   # la persona de Tailscale (aunque no tenga usuario: pedir acceso)

    @property
    def principal(self) -> Optional[str]:
        if self.user is None:
            return None
        return f"{self.user}/{self.agent}" if self.agent else self.user

    @property
    def authenticated(self) -> bool:
        return self.method in ("user", "token")

    @property
    def is_user(self) -> bool:
        return self.method == "user"

    @property
    def is_admin(self) -> bool:
        return self.authenticated and self.role == "admin"

    def lock_holder(self) -> Optional[Tuple[str, str]]:
        """(user, token) que va en el lock: el principal con el centinela `~auth` (locks.AUTH_TOKEN)."""
        if not self.is_user:
            return None
        from server import locks
        return self.principal, locks.AUTH_TOKEN

    def public(self) -> dict:
        return {"principal": self.principal, "user": self.user if self.authenticated else None, "agent": self.agent,
                "role": self.role, "auth": self.method if self.authenticated else None, "mode": self.mode,
                "via": self.via, "tailscale": self.person.public() if self.person else None}


def read_token() -> str:
    """El token, o "" si el archivo no existe (o está vacío) = sin auth.
    Cualquier otro error → AuthConfigError (nunca "sin token")."""
    path = paths.api_token_file()
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as e:
        raise AuthConfigError(f"no se pudo leer {path}: {e}")


def read_users() -> Optional[dict]:
    try:
        return users.load()
    except users.UsersConfigError as e:
        raise AuthConfigError(str(e))


def same_secret(given, expected: str) -> bool:
    """Comparación en tiempo constante, en bytes (con str no-ASCII,
    hmac.compare_digest levanta TypeError)."""
    if not isinstance(given, str):
        return False
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def bearer_value(authorization) -> Optional[str]:
    """El valor de `Authorization: Bearer <valor>`, o None (sin header, otro esquema)."""
    if not isinstance(authorization, str):
        return None
    scheme, _, value = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip()


def bearer_ok(authorization: Optional[str], token: Optional[str] = None) -> bool:
    """True si no hay token configurado o si el header trae el correcto.
    Levanta AuthConfigError si el archivo no se puede leer."""
    token = read_token() if token is None else token
    if not token:
        return True
    value = bearer_value(authorization)
    return value is not None and same_secret(value, token)


def check_user(doc: dict, name, key, agent=None, mode: Optional[str] = None, has_token: bool = False) -> Identity:
    """Cuenta de sistema + clave (+ agente) contra users.json → Identity, o Denied (401 auth, 400 agente inválido).
    Una persona con clave es 401 aunque la clave haya sido la suya: entra por Tailscale."""
    entry = users.verify(doc, name, key) if isinstance(name, str) and isinstance(key, str) else None
    person = (doc["users"].get(name) or {}).get("role") not in common.SYSTEM_ROLES if isinstance(name, str) else True
    if entry is None and person:
        raise Denied(401, "auth", f"usuario + clave ya no vale: {TAILSCALE_ONLY}")
    if entry is None:
        raise Denied(401, "auth", "clave incorrecta para la cuenta de sistema " + str(name))
    if entry.get("disabled"):
        raise Denied(401, "auth", f"el usuario {name} está deshabilitado")
    return Identity("user", user=name, agent=_clean_agent(agent), role=entry["role"], mode=mode, has_token=has_token,
                    via="key")


def _clean_agent(agent) -> Optional[str]:
    agent = agent.strip() or None if isinstance(agent, str) else None
    if agent is not None and not common.valid_agent_name(agent):
        raise Denied(400, "bad_request", f"nombre de agente inválido: {agent!r} (a-z, 0-9, '.', '_', '-'; hasta 48)")
    return agent


def _as_user(doc: dict, name: str, agent, mode, has_token, via: str, person=None) -> Identity:
    entry = doc["users"].get(name) if doc else None
    if entry is None or entry.get("disabled"):
        raise Denied(401, "auth", f"el usuario {name} no existe o está deshabilitado")
    return Identity("user", user=name, agent=_clean_agent(agent), role=entry["role"], mode=mode, has_token=has_token,
                    via=via, person=person)


def identify(authorization=None, agent=None, person=None, on_behalf=None) -> Identity:
    """Quién es el pedido. Denied si vino una credencial que no vale; AuthConfigError si el token o users.json
    no se pueden leer. `person`: la persona de Tailscale (o una función que la da: el whois solo corre si no hay
    Bearer). `on_behalf`: X-Espbench-On-Behalf (solo vale si el Bearer es de rol `master`)."""
    token = read_token()
    doc = read_users()
    mode = doc["mode"] if doc else None
    value = bearer_value(authorization)
    on_behalf = (on_behalf or "").strip() or None if isinstance(on_behalf, (str, type(None))) else None
    if value is None or value == "":
        if on_behalf:
            raise Denied(401, "auth", "X-Espbench-On-Behalf sin credencial: solo bench-master (rol master) lo manda")
        p = person() if callable(person) else person
        name = common.user_by_tailscale(doc, p.login) if (p is not None and doc) else None
        if name is not None and not doc["users"][name].get("disabled"):     # deshabilitado: como si no tuviera usuario
            return _as_user(doc, name, agent, mode, bool(token), "tailscale", p)     # un agente inválido: 400
        return Identity("none", mode=mode, has_token=bool(token), person=p)
    if token and same_secret(value, token):
        if on_behalf:
            raise Denied(403, "forbidden", "X-Espbench-On-Behalf es solo del rol master")
        return Identity("token", user=ADMIN_TOKEN_PRINCIPAL, role="admin", mode=mode, has_token=True, via="token")
    if doc is not None and ":" in value:
        name, _, key = value.partition(":")
        ident = check_user(doc, name, key, None if on_behalf else agent, mode, bool(token))
        if on_behalf:
            if ident.role != "master":
                raise Denied(403, "forbidden", f"X-Espbench-On-Behalf es solo del rol master ({name} es {ident.role})")
            if not common.valid_user_name(on_behalf):
                raise Denied(400, "bad_request", f"X-Espbench-On-Behalf inválido: {on_behalf!r}")
            return _as_user(doc, on_behalf, agent, mode, bool(token), "master")
        return ident
    if not token and doc is None:
        return Identity("none", mode=mode)          # como siempre: sin token configurado el Bearer no se mira
    if not token and mode == "optional":
        return Identity("none", mode=mode)          # un token viejo que el bench ya no tiene: como si no viniera
    raise Denied(401, "auth", "credencial incorrecta" + (" (ni el token de la API)" if token else "")
                              + f": {TAILSCALE_ONLY}")


def allowed(ident: Identity, need: str) -> Optional[Denied]:
    """None si `ident` puede hacer `need`; si no, el Denied a levantar."""
    if need not in _ROLES:
        raise ValueError(f"need desconocido: {need}")
    if ident.authenticated:
        if ident.role in _ROLES[need]:
            return None
        return Denied(403, "forbidden", f"{ident.principal} ({ident.role}) no puede hacer esto: hace falta rol "
                                        f"{' o '.join(_ROLES[need])}")
    if ident.mode == "required":
        seen = f" (te vemos como {ident.person.login}, sin usuario en este bench)" if ident.person else ""
        return Denied(401, "auth", f"este bench pide usuario (users.json en mode required){seen}: {TAILSCALE_ONLY}")
    anon = _ANON[need]
    if anon is True or (anon == "token" and not ident.has_token):
        return None
    if anon == "token":
        return Denied(401, "auth", "falta el token de la API (Authorization: Bearer <token>) o es incorrecto, "
                                   f"o un usuario: {TAILSCALE_ONLY}")
    return Denied(401, "auth", f"hace falta un usuario con rol {' o '.join(_ROLES[need])}: {TAILSCALE_ONLY}")


def master_tag() -> Optional[str]:
    """El tag de Tailscale que identifica al equipo de bench-master (`ESPBENCH_MASTER_TAG`, default
    `tag:benchmaster`); None si está apagado (`off`)."""
    tag = os.environ.get("ESPBENCH_MASTER_TAG", MASTER_TAG).strip()
    return None if tag.lower() in ("", "0", "off", "no") else tag


def knows_a_master(doc: Optional[dict]) -> bool:
    """users.json ya tiene un usuario de rol `master` (aunque esté deshabilitado: deshabilitarlo es la forma de
    desatar al bench del master, y la adopción no lo puede deshacer)."""
    return bool(doc) and any(u.get("role") == "master" for u in doc["users"].values())


def adopt_by_master(cur: Optional[dict], new: dict, authorization, peer: Optional[str]) -> Optional[Identity]:
    """La Identity del master si este `PUT /api/users` es la adopción de users.json por bench-master; si no, None
    (y el pedido sigue por la auth normal). Las tres cosas:

    - el users.json del bench (`cur`, None si no hay o está roto) no tiene ningún usuario de rol `master`;
    - el pedido viene de **otro** equipo de la tailnet con el tag del master (`master_tag()`), por el whois de su
      IP (`tailscale.node`): un proceso del propio bench no adopta, y un miembro de la tailnet no tiene ese tag;
    - el Bearer es `usuario:clave` de un usuario de rol `master` habilitado de `new` (el archivo que llega).

    La versión se mira después, como en todo PUT (`users.replace`: una menor no pisa una mayor)."""
    tag = master_tag()
    if tag is None or knows_a_master(cur):
        return None
    node = tailscale.node(peer)
    if node is None or tag not in node.tags:
        return None
    value = bearer_value(authorization) or ""
    name, sep, key = value.partition(":")
    if not sep:
        return None
    try:
        ident = check_user(new, name, key, mode=new.get("mode"))
    except Denied:
        return None
    if ident.role != "master":
        return None
    return dataclasses.replace(ident, via="adopt")


def identify_request(headers, peer: Optional[str] = None, authorization=None) -> Identity:
    """identify con todo lo del pedido: Authorization (o `authorization` si viene aparte), X-Espbench-Agent,
    X-Espbench-On-Behalf y la persona de Tailscale del par (`auth.tailscale`, solo si no hay Bearer). `headers`:
    cualquier mapping con nombres en minúsculas (los de Starlette lo son)."""
    headers = headers if headers is not None else {}
    get = headers.get
    authz = authorization if authorization is not None else get("authorization")
    return identify(authz, get("x-espbench-agent"), person=lambda: tailscale.identify(peer, headers),
                    on_behalf=get("x-espbench-on-behalf"))


def _peer(source) -> Optional[str]:
    client = getattr(source, "client", None)
    return getattr(client, "host", None)


def _source_headers(source) -> Tuple[Optional[str], Optional[str]]:
    """(authorization, agente) de un str (el header), un Request de FastAPI o cualquier cosa con .headers."""
    if source is None or isinstance(source, str):
        return source, None
    headers = getattr(source, "headers", None)
    if headers is None:
        return None, None
    return headers.get("authorization"), headers.get("x-espbench-agent")


def require(source=None, need: str = "read", agent=None) -> Identity:
    """Identifica y autoriza: `source` es una Identity ya resuelta, el header Authorization (str o None) o un
    Request (Authorization + X-Espbench-Agent). Levanta Denied (o AuthConfigError). Para routers de FastAPI:
    `require_http`."""
    if isinstance(source, Identity):
        ident = source
    elif source is not None and not isinstance(source, str) and getattr(source, "headers", None) is not None:
        ident = identify_request(source.headers, _peer(source))
    else:
        authorization, hdr_agent = _source_headers(source)
        ident = identify(authorization, agent if agent is not None else hdr_agent)
    denied = allowed(ident, need)
    if denied is not None:
        raise denied
    return ident


def require_http(source=None, need: str = "read", agent=None) -> Identity:
    """`require` con los errores como HTTPException ({"detail": {"error", "message"}}): para usar desde un handler
    o un router (`auth.require_http(request, "archive")`)."""
    from fastapi import HTTPException
    try:
        return require(source, need, agent)
    except Denied as e:
        raise HTTPException(status_code=e.status, detail={"error": e.error, "message": e.message})
    except AuthConfigError as e:
        raise HTTPException(status_code=500, detail={"error": "auth_config", "message": f"auth del bench: {e}"})


# ---------- tickets del WebSocket (el navegador no puede mandar Authorization en un WebSocket) ----------

class WsTickets:
    """De un solo uso, vencen en TICKET_TTL_S. En memoria del proceso del api (el que sirve el WebSocket)."""

    def __init__(self, ttl_s: float = TICKET_TTL_S, clock=time.monotonic):
        self.ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._items: Dict[str, Tuple[float, Identity]] = {}

    def issue(self, ident: Identity) -> str:
        ticket = secrets.token_urlsafe(18)
        now = self._clock()
        with self._lock:
            self._items = {t: v for t, v in self._items.items() if v[0] > now}
            self._items[ticket] = (now + self.ttl_s, ident)
        return ticket

    def consume(self, ticket) -> Optional[Identity]:
        if not isinstance(ticket, str) or not ticket:
            return None
        with self._lock:
            item = self._items.pop(ticket, None)
        if item is None or item[0] <= self._clock():
            return None
        return item[1]
