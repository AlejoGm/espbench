#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auth.py — quién hace cada pedido y qué puede hacer (docs/specs/bench-v3.md §4).

Dos fuentes, las dos opcionales y releídas en cada pedido (crearlas o cambiarlas no requiere reiniciar nada):

- `/opt/esp/api_token` (paths.api_token_file()): un token por bench. Sin users.json es lo de siempre: si existe,
  las escrituras piden `Authorization: Bearer <token>`. Con users.json vale como **admin heredado** (principal
  `admin-token`, §4.7). remote_esp32.py lo usa como token del flash cuando no viene --token.
- `meta/users.json` (users.py): usuarios fijos con clave y rol. `Authorization: Bearer <usuario>:<clave>` y,
  opcional, `X-Espbench-Agent: <agente>` (el pedido lo hace un agente de ese usuario). El **principal** es
  `usuario` o `usuario/agente`; el dueño, siempre `usuario` (§4.3).

`identify(authorization, agent)` → Identity (o Denied si la credencial vino y está mal). `require(source, need)`
decide por rol y modo (tabla de §4.4):

    need       roles                      sin credencial
    read       todos                      sí, salvo mode required
    write      user, admin                como siempre: si hay api_token, no (lo pide); sin token, sí (el par)
    meta       user, admin                ídem
    admin      admin                      ídem
    users_read user, admin                no
    users      admin                      no
    archive    admin, archiver            no
    hold       admin, scheduler           no   (lock de espera de la cola, F4/D11)

`mode: required` → toda credencial ausente es 401, también para leer (D3). Sin users.json, todo como antes.
"""
import dataclasses
import hmac
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

from server import paths, users
import common  # noqa: E402  (en el path: lo pone users.py, como protocol.py)

ADMIN_TOKEN_PRINCIPAL = "admin-token"
TICKET_TTL_S = 30.0

_ROLES = {
    "read": ("user", "admin", "archiver", "scheduler"),
    "write": ("user", "admin"),
    "meta": ("user", "admin"),
    "admin": ("admin",),
    "users_read": ("user", "admin"),
    "users": ("admin",),
    "archive": ("admin", "archiver"),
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
    method: str                      # "user" (usuario:clave) | "token" (api_token) | "none"
    user: Optional[str] = None       # dueño: el usuario, o "admin-token"
    agent: Optional[str] = None
    role: Optional[str] = None       # rol de users.json; "admin" para el api_token
    mode: Optional[str] = None       # mode de users.json al identificar (None = sin archivo)
    has_token: bool = False          # el bench tiene api_token
    session: Optional[str] = None    # sesión de agente (X-Espbench-Session, F2): la pone api._who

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
                "role": self.role, "auth": self.method if self.authenticated else None, "mode": self.mode}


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
    """usuario + clave (+ agente) contra users.json → Identity, o Denied (401 auth, 400 agente inválido)."""
    entry = users.verify(doc, name, key) if isinstance(name, str) and isinstance(key, str) else None
    if entry is None:
        raise Denied(401, "auth", "usuario o clave incorrectos")
    if entry.get("disabled"):
        raise Denied(401, "auth", f"el usuario {name} está deshabilitado")
    agent = agent.strip() or None if isinstance(agent, str) else None
    if agent is not None and not common.valid_agent_name(agent):
        raise Denied(400, "bad_request", f"nombre de agente inválido: {agent!r} (a-z, 0-9, '.', '_', '-'; hasta 48)")
    return Identity("user", user=name, agent=agent, role=entry["role"], mode=mode, has_token=has_token)


def identify(authorization=None, agent=None) -> Identity:
    """Quién es el pedido. Denied si vino una credencial que no vale; AuthConfigError si el token o users.json
    no se pueden leer."""
    token = read_token()
    doc = read_users()
    mode = doc["mode"] if doc else None
    value = bearer_value(authorization)
    if value is None or value == "":
        return Identity("none", mode=mode, has_token=bool(token))
    if token and same_secret(value, token):
        return Identity("token", user=ADMIN_TOKEN_PRINCIPAL, role="admin", mode=mode, has_token=True)
    if doc is not None and ":" in value:
        name, _, key = value.partition(":")
        return check_user(doc, name, key, agent, mode, bool(token))
    if not token and doc is None:
        return Identity("none", mode=mode)          # como siempre: sin token configurado el Bearer no se mira
    if not token and mode == "optional":
        return Identity("none", mode=mode)          # un token viejo que el bench ya no tiene: como si no viniera
    raise Denied(401, "auth", "credencial incorrecta: `Authorization: Bearer <usuario>:<clave>`"
                              + (" o el token de la API" if token else ""))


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
        return Denied(401, "auth", "este bench pide usuario (users.json en mode required): "
                                   "`Authorization: Bearer <usuario>:<clave>`")
    anon = _ANON[need]
    if anon is True or (anon == "token" and not ident.has_token):
        return None
    if anon == "token":
        return Denied(401, "auth", "falta el token de la API (Authorization: Bearer <token>) o es incorrecto, "
                                   "o un usuario (Bearer <usuario>:<clave>)")
    return Denied(401, "auth", f"hace falta un usuario con rol {' o '.join(_ROLES[need])} "
                               "(Authorization: Bearer <usuario>:<clave>)")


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
