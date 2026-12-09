#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
espbench_lib.py — cliente de espbench para agentes (y para el CLI `espbench`).

Spec: docs/specs/agents-cli.md §8. Sin input(), sin rich, sin print: los
mensajes de progreso van a un callback (`log`). HTTP con urllib (sin
dependencias). Corre en la Mac del dev: Python 3.9+.

- Config: flags > env (ESPBENCH_HOST, ESPBENCH_TOKEN, ESPBENCH_USER, ESPBENCH_KEY,
  ESPBENCH_AGENT, ESPBENCH_LOCK_TOKEN) > ~/.config/espbench.json (perfiles) > .flashcfg.json.
  Con `user` + `key` (usuarios del bench, docs/specs/bench-v3.md §4): todo pedido va con
  `Authorization: Bearer user:key` (+ `X-Espbench-Agent`); sin ellos, el par lock_user/lock_token.
- Client.resolve(name): device_key, SN, MAC o tty, vía /api/devices.
- Client.read_range(...): rango del log con la espera del lado del cliente
  (poll desde `end`, `idle:`, `--for`, `--timeout`, eco). El `until` lo evalúa
  solo el server (§5, D6).
- Client.flash(...) / verify(...): flash por TCP (protocol.py) y verificación
  del arranque con ventana de asentamiento (§8.2, §12.1).
- collect_artifact / flash_one: el camino del flash con flasher_args.json del
  build dir. deploy.py los importa de acá.

Los errores llevan `error` estable (el contrato, §8.3) y su exit code.
"""
import dataclasses
import difflib
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Callable, Optional

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from common import recv_msg, send_msg, sha256_file  # noqa: E402
from client import benches as bench_discovery  # noqa: E402

try:                    # Windows no tiene fcntl: deploy.py y el CLI andan igual, sin el flock del registro local
    import fcntl
except ImportError:     # pragma: no cover - depende de la plataforma
    fcntl = None

DASHBOARD_PORT = 8080
POLL_S = 0.3
HTTP_TIMEOUT_S = 15.0
DEFAULT_TIMEOUT_S = 30.0         # espera de until / idle sin --timeout
VERIFY_WINDOW_S = 10.0           # ventana de asentamiento de --verify
VERIFY_TIMEOUT_S = 60.0          # hasta el primer boot después del flash/reset
READY_TIMEOUT_S = 10.0           # state == monitoring después del flash
DEFAULT_MAX_LINES = 200
BENCHES_TTL_S = 30.0             # cache de la lista de benches del discovery
HEAD_LINES = 50
CRASH_TYPES = ("panic", "boot_loop")

EXIT_CODES = {
    None: 0,
    "unexpected": 1, "bad_request": 1,
    "flash_failed": 2,
    "crashed": 3,
    "timeout": 4,
    "busy": 5, "in_use": 1, "unsupported": 1,
    "locked": 6, "reservation_lost": 6, "token_mismatch": 6,
    "not_found": 7, "device_changed": 7, "session_down": 7, "ambiguous": 7,
    "bad_anchor": 8, "cursor_expired": 8,
    "session_ended": 9,
    "network": 10, "auth": 10, "bad_key": 10, "auth_config": 10, "forbidden": 10, "stale_version": 1,
    "session_expired": 6, "session_mismatch": 6, "queue_timeout": 4,
    "no_tailscale": 10, "rejected": 10, "has_user": 1, "user_taken": 1,
    "tests_failed": 11,     # espbench test: corrió, y algún test falló, se colgó o tuvo un panic
}

# Errores del protocolo TCP del flash (protocol.py) → contrato del cliente.
_FLASH_ERRORS = {
    "unauthorized": "auth",
    "forbidden": "forbidden",
    "auth_config": "auth_config",
    "device_locked": "locked",
    "token_mismatch": "token_mismatch",
    "lock_credentials_required": "bad_request",
    "device_busy": "busy",
    "device_changed": "device_changed",
    "bad_action": "unexpected",
}

# Respuestas HTTP sin {"detail": {"error"}} (endpoints viejos, validación de FastAPI).
_HTTP_ERRORS = {400: "bad_request", 401: "auth", 403: "token_mismatch", 404: "not_found", 409: "busy",
                410: "cursor_expired", 422: "bad_request", 423: "locked"}

_DUR_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)?")
_DUR_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, None: 1}
_CURSOR_RE = re.compile(r"c:(\d{8}_\d{6}_\d+)(?::(\d+))?:(\d+)")
_TIME_LINE_RE = re.compile(r"\d\d:\d\d:\d\d\.\d{3} ")


class EspbenchError(Exception):
    """Error con `error` estable (§8.3). `data`: lo que se alcanzó a juntar."""

    def __init__(self, error: str, message: str, status: Optional[int] = None, data: Optional[dict] = None):
        super().__init__(message)
        self.error = error
        self.message = message
        self.status = status
        self.data = data or {}

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.error, 1)

    def to_dict(self) -> dict:
        return {**self.data, "ok": False, "error": self.error, "message": self.message}


def exit_code(error: Optional[str]) -> int:
    return EXIT_CODES.get(error, 1)


def parse_duration(text, what: str = "duración") -> float:
    """300ms, 10s, 5m, 2h, 1d o un número (segundos)."""
    if isinstance(text, (int, float)):
        return float(text)
    m = _DUR_RE.fullmatch(str(text or "").strip())
    if not m:
        raise EspbenchError("bad_request", f"{what} inválida: {text!r} (ej. 300ms, 10s, 5m)")
    return float(m.group(1)) * _DUR_UNITS[m.group(2)]


def parse_cursor(cursor: Optional[str]):
    """c:<sesión>[:<segmento>]:<offset> → (sesión, segmento, offset) (sin segmento, el 0), o None. Copia de
    server/events.parse_cursor (tests/test_contract_parity.py)."""
    m = _CURSOR_RE.fullmatch(cursor or "")
    return (m.group(1), int(m.group(2) or 0), int(m.group(3))) if m else None


def bare_mac(mac: Optional[str]) -> Optional[str]:
    if not mac:
        return None
    return mac.upper().replace(":", "").replace("-", "")


# ---------- config ----------

def _read_json(path: pathlib.Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise EspbenchError("bad_request", f"no se pudo leer {path}: {e}")
    return data if isinstance(data, dict) else None


def find_flashcfg(start: Optional[pathlib.Path] = None) -> Optional[pathlib.Path]:
    """.flashcfg.json del proyecto: en el directorio actual o el primero hacia arriba."""
    d = pathlib.Path(start or os.getcwd()).resolve()
    for cand in [d] + list(d.parents):
        p = cand / ".flashcfg.json"
        if p.is_file():
            return p
    return None


def _flashcfg_remote(cfg: dict, device: Optional[str]) -> dict:
    """La entrada de `remote` de un .flashcfg.json (dict o lista). Con lista, la
    que se llama como `device` (name o device_key); si no, la primera."""
    r = cfg.get("remote")
    if isinstance(r, dict):
        return r
    if isinstance(r, list) and r:
        for entry in r:
            if isinstance(entry, dict) and device and device in (entry.get("name"), entry.get("device_key")):
                return entry
        return r[0] if isinstance(r[0], dict) else {}
    return {}


@dataclasses.dataclass
class Config:
    host: Optional[str] = None
    token: str = ""
    user: str = ""                  # usuario del bench (users.json) — con key, reemplaza al par y al token
    key: str = ""
    agent: str = ""                 # el pedido lo hace un agente del usuario: principal user/agent
    session: str = ""               # sesión de agente (F2, `espbench agent start`): sus locks mueren con ella
    purpose: str = ""               # para qué es la sesión (lo muestra el master)
    lock_user: str = ""
    lock_token: str = ""
    profile: Optional[str] = None
    flashcfg: dict = dataclasses.field(default_factory=dict)      # .flashcfg.json entero (chip, baud...)
    flashcfg_path: Optional[pathlib.Path] = None
    sources: dict = dataclasses.field(default_factory=dict)       # campo → de dónde salió
    config_path: Optional[pathlib.Path] = None                     # ~/.config/espbench.json (o ESPBENCH_CONFIG)

    FIELDS = ("host", "token", "user", "key", "agent", "session", "purpose", "lock_user", "lock_token")
    # ESPBENCH_USER es el usuario y, sin ESPBENCH_KEY, sigue siendo el lock_user de antes (con ESPBENCH_LOCK_TOKEN).
    ENV = {"host": "ESPBENCH_HOST", "token": "ESPBENCH_TOKEN", "user": "ESPBENCH_USER", "key": "ESPBENCH_KEY",
           "agent": "ESPBENCH_AGENT", "session": "ESPBENCH_SESSION", "purpose": "ESPBENCH_PURPOSE",
           "lock_user": "ESPBENCH_USER", "lock_token": "ESPBENCH_LOCK_TOKEN"}

    @classmethod
    def load(cls, host: Optional[str] = None, profile: Optional[str] = None, token: Optional[str] = None,
             device: Optional[str] = None, env: Optional[dict] = None, cwd: Optional[pathlib.Path] = None,
             user_config: Optional[pathlib.Path] = None) -> "Config":
        """Precedencia: flags > env > ~/.config/espbench.json (perfil) > .flashcfg.json."""
        env = os.environ if env is None else env
        layers = [("flag", {"host": host, "token": token})]
        layers.append(("env", {k: env.get(v) for k, v in cls.ENV.items()}))

        ucfg_path = pathlib.Path(user_config or env.get("ESPBENCH_CONFIG")
                                 or pathlib.Path.home() / ".config" / "espbench.json")
        ucfg = _read_json(ucfg_path) or {}
        profile = profile or env.get("ESPBENCH_PROFILE") or ucfg.get("default_profile")
        profiles = ucfg.get("profiles") or {}
        if profile is not None and profile not in profiles:
            raise EspbenchError("bad_request", f"no hay perfil '{profile}' en {ucfg_path}")
        if profile is not None:
            layers.append((f"profile:{profile}", profiles[profile]))
        layers.append(("user_config", {k: ucfg.get(k) for k in cls.FIELDS}))

        fpath = find_flashcfg(cwd)
        fcfg = (_read_json(fpath) or {}) if fpath else {}
        layers.append((".flashcfg.json", _flashcfg_remote(fcfg, device)))

        out = cls(profile=profile, flashcfg=fcfg, flashcfg_path=fpath)
        for field in cls.FIELDS:
            for source, values in layers:
                value = values.get(field) if isinstance(values, dict) else None
                if value not in (None, ""):
                    setattr(out, field, str(value).strip())
                    out.sources[field] = source
                    break
        if (out.host or "").lower() == "auto":      # "host": "auto" = buscar la placa en los benches
            out.host = None
            out.sources["host"] = "auto"
        if out.user and not out.key and not out.lock_token:
            key = keyring_get(out.user, env)        # D15: `espbench login` la guardó en el Llavero / Secret Service
            if key:
                out.key, out.sources["key"] = key, "keyring"
        out.config_path = ucfg_path
        return out

    @property
    def discovery(self) -> bool:
        """Sin host configurado: los benches se encuentran solos (Tailscale + config)."""
        return not self.host

    @property
    def base_url(self) -> str:
        if not self.host:
            raise EspbenchError("bad_request", "falta el host de la Pi: --host, ESPBENCH_HOST, "
                                               "~/.config/espbench.json o remote.host en .flashcfg.json")
        h = self.host.rstrip("/")
        if "://" in h:
            return h
        if ":" in h and not h.startswith("["):
            return f"http://{h}"
        return f"http://{h}:{DASHBOARD_PORT}"

    @property
    def hostname(self) -> str:
        """Host sin esquema ni puerto (el flash va por TCP al puerto del device)."""
        return urllib.parse.urlsplit(self.base_url).hostname or ""

    @property
    def authenticated(self) -> bool:
        """Hay usuario y clave: los pedidos van como ese usuario (o su agente)."""
        return bool(self.user and self.key)

    @property
    def principal(self) -> str:
        return f"{self.user}/{self.agent}" if self.agent else self.user

    @property
    def tailscale_mode(self) -> bool:
        """Usuario sin clave ni lock_token (D15): el bench sabe quién soy por Tailscale (whois)."""
        return bool(self.user and not self.key and not self.lock_token)

    @property
    def me(self) -> str:
        """Cómo figuro como dueño de un lock: el principal con usuario (por clave o por Tailscale); si no, el
        lock_user."""
        return self.principal if (self.authenticated or self.tailscale_mode) else self.lock_user

    def authorization(self) -> Optional[str]:
        if self.authenticated:
            return f"Bearer {self.user}:{self.key}"
        if self.token:
            return f"Bearer {self.token}"
        return None

    def headers(self) -> dict:
        out = {}
        auth = self.authorization()
        if auth:
            out["Authorization"] = auth
        identified = self.authenticated or self.tailscale_mode     # por clave o por Tailscale (D15)
        if identified and self.agent:
            out["X-Espbench-Agent"] = self.agent
        if identified and self.session:
            out["X-Espbench-Session"] = self.session
            if self.purpose:
                out["X-Espbench-Purpose"] = self.purpose[:120]
        return out

    def creds(self) -> dict:
        """El par del lock. Con usuario, uno derivado de la clave (principal + hash): un bench con users.json lo
        ignora (manda el Bearer) y uno sin usuarios lo usa como el par de siempre."""
        if self.authenticated:
            return {"lock_user": self.principal, "lock_token": derived_lock_token(self.user, self.key)}
        if not self.lock_user or not self.lock_token:
            return {}
        return {"lock_user": self.lock_user, "lock_token": self.lock_token}

    def require_creds(self, what: str) -> dict:
        c = self.creds()
        if not c and self.tailscale_mode:
            return {}                               # el bench me reconoce por Tailscale: no hace falta el par
        if not c:
            raise EspbenchError("bad_request", f"{what} necesita usuario y clave (ESPBENCH_USER / ESPBENCH_KEY, o "
                                               "user/key en ~/.config/espbench.json) o el par lock_user/lock_token "
                                               "(ESPBENCH_LOCK_TOKEN, perfil o remote de .flashcfg.json)")
        return c


# ---------- la clave en el almacén del sistema (D15: espbench login) ----------

KEYRING_SERVICE = "espbench"


def _keyring(env=None):
    """La librería keyring (Llavero en Mac, Administrador de credenciales en Windows, Secret Service en Linux), o
    None si no está instalada o ESPBENCH_KEYRING=off (los tests)."""
    for e in (os.environ, env or {}):
        if str(e.get("ESPBENCH_KEYRING", "")).lower() in ("off", "0", "no"):
            return None
    try:
        import keyring
    except Exception:
        return None
    return keyring


def keyring_get(user: str, env=None) -> Optional[str]:
    kr = _keyring(env)
    if kr is None:
        return None
    try:
        return kr.get_password(KEYRING_SERVICE, user) or None
    except Exception:
        return None


def save_key(user: str, key: str, config_path: Optional[pathlib.Path] = None, env=None) -> str:
    """Guarda la clave: en el almacén del sistema (keyring) si se puede; si no, en ~/.config/espbench.json (600).
    El usuario va siempre al archivo (así el CLI sabe quién es). Devuelve dónde quedó: keyring | file."""
    where = "file"
    kr = _keyring(env)
    if kr is not None:
        try:
            kr.set_password(KEYRING_SERVICE, user, key)
            where = "keyring"
        except Exception:
            where = "file"
    update_user_config({"user": user, "key": key if where == "file" else None}, config_path)
    return where


def update_user_config(values: dict, config_path: Optional[pathlib.Path] = None) -> pathlib.Path:
    """Cambia claves sueltas de ~/.config/espbench.json (None las saca), sin tocar el resto. Queda 600."""
    path = pathlib.Path(config_path or os.environ.get("ESPBENCH_CONFIG")
                        or pathlib.Path.home() / ".config" / "espbench.json")
    data = _read_json(path) or {}
    for k, v in values.items():
        if v is None:
            data.pop(k, None)
        else:
            data[k] = v
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".espbench.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


def derived_lock_token(user: str, key: str) -> str:
    """lock_token estable a partir de la clave (para benches sin users.json): no la revela."""
    return "k-" + hashlib.sha256(f"espbench-lock:{user}:{key}".encode("utf-8")).hexdigest()[:24]


# ---------- placas ----------

@dataclasses.dataclass
class Board:
    """Una placa resuelta. `key` es lo que va en /api/board/{key} (la MAC si se
    conoce: no cambia con el tty ni con un rename)."""
    name: str
    key: str
    mac: Optional[str] = None
    sn: Optional[str] = None
    device_key: Optional[str] = None
    tty: Optional[str] = None
    state: Optional[str] = None
    port_tcp: Optional[int] = None
    lock_user: Optional[str] = None
    lock_expires: Optional[str] = None
    hw_model: Optional[str] = None
    info: dict = dataclasses.field(default_factory=dict)

    @property
    def live(self) -> bool:
        return bool(self.tty) and self.state not in (None, "disconnected")

    @property
    def label(self) -> str:
        return self.device_key or self.sn or self.mac or self.name

    @classmethod
    def from_info(cls, name: str, d: dict) -> "Board":
        mac = d.get("mac")
        return cls(name=name, key=bare_mac(mac) or name, mac=mac, sn=d.get("sn"),
                   device_key=d.get("device_key"), tty=d.get("tty_name"), state=d.get("state"),
                   port_tcp=d.get("port_tcp"), lock_user=d.get("lock_user"),
                   lock_expires=d.get("lock_expires"), hw_model=d.get("hw_model"), info=d)


# Valores que pick / ls --free no eligen si el bench no sirve /api/properties (bench viejo).
DEFAULT_EXCLUDE = {"estado": ("no-tocar", "roto")}


def _prop_values(v) -> list:
    return v if isinstance(v, list) else ([v] if v else [])


def summarize_device(d: dict, me: Optional[str] = None, exclude: Optional[dict] = None) -> dict:
    """Lo que le sirve a un agente de /api/devices, compacto (tokens).
    `available`: la placa está en monitoring, sin lock (o el lock es de `me`:
    un lock ajeno, aunque sea el permanente de un flash, no deja flashear ni
    reservar) y sin una propiedad que la excluye (`avoid`: estado no-tocar o
    roto, los valores con exclude_pick). La nota (`note`) es un aviso para
    leer: no cambia `available`."""
    exclude = DEFAULT_EXCLUDE if exclude is None else exclude
    health = d.get("health") or {}
    lock_user = d.get("lock_user")
    props = dict(d.get("props") or {})
    avoid = any(v in (exclude.get(cat) or ()) for cat, val in props.items() for v in _prop_values(val))
    out = {
        "key": d.get("device_key") or d.get("sn") or d.get("mac") or d.get("tty_name"),
        "device_key": d.get("device_key"), "sn": d.get("sn"), "mac": d.get("mac"),
        "tty": d.get("tty_name"), "state": d.get("state"),
        "available": d.get("state") == "monitoring" and (not lock_user or (bool(me) and lock_user == me))
                     and not avoid,
        "lock_user": lock_user, "lock_expires": d.get("lock_expires"),
        "hw_model": d.get("hw_model"), "fw_project": d.get("fw_project"), "fw_version": d.get("fw_version"),
        "props": props, "avoid": avoid,
        "note": d.get("note"), "note_by": d.get("note_by"), "note_at": d.get("note_at"),
        "note_expires": d.get("note_expires"), "note_on_release": bool(d.get("note_on_release")),
    }
    if health:
        out["health"] = {k: health.get(k) for k in ("boots", "panics", "boot_loop") if k in health}
    return out


_WHERE_RE = re.compile(r"([a-z][a-z0-9_]*)=([^=]*)")
_SET_RE = re.compile(r"([a-z][a-z0-9_]*)([+-]?=)(.*)")
_VALUE_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")


def parse_where(items) -> list:
    """`--where chip=esp32-s3` (repetible; varias separadas por espacio no) → [(cat, valor | None)].
    `cat=` = sin valor en esa categoría."""
    out = []
    for item in items or []:
        m = _WHERE_RE.fullmatch((item or "").strip())
        if not m:
            raise EspbenchError("bad_request", f"--where {item!r}: va como categoria=valor (ej. chip=esp32-s3)")
        out.append((m.group(1), m.group(2).strip().lower() or None))
    return out


def matches_where(summary: dict, where) -> bool:
    """La placa cumple todas las condiciones (AND). En una categoría de varios valores, alcanza con tenerlo."""
    props = summary.get("props") or {}
    for cat, val in where or ():
        have = _prop_values(props.get(cat))
        if (val is None and have) or (val is not None and val not in have):
            return False
    return True


def pick_order(summaries: list, where=None, me: Optional[str] = None, include_mine: bool = False) -> list:
    """Candidatas de `espbench pick`, en orden: cumplen `where`, `available` (libre, sin
    estado no-tocar/roto), con MAC y sin boot loop. Las que ya tiene `me` (lock propio)
    no, salvo include_mine: pick es para conseguir otra. Primero las que no tienen nota
    (una nota suele ser "estoy usando esta")."""
    ok = [s for s in summaries if s.get("mac") and s.get("available") and matches_where(s, where)
          and not (s.get("health") or {}).get("boot_loop")
          and (include_mine or not (me and s.get("lock_user") == me))]
    return sorted(ok, key=lambda s: bool(s.get("note")))


def parse_set_ops(ops) -> tuple:
    """`chip=esp32-s3`, `conectividad=wifi,lte`, `estado=` (quitar), `uso+=ci`, `uso-=ci`
    → (props, props_add, props_remove) para PATCH /api/devices/{mac}."""
    props, add, remove = {}, {}, {}
    for op in ops or []:
        m = _SET_RE.fullmatch((op or "").strip())
        if not m:
            raise EspbenchError("bad_request", f"{op!r}: va como categoria=valor, categoria+=valor, categoria-=valor "
                                               "o categoria= (quitar)")
        cat, kind, raw = m.group(1), m.group(2), m.group(3)
        vals = [v.strip().lower() for v in raw.split(",") if v.strip()]
        bad = [v for v in vals if not _VALUE_RE.fullmatch(v)]
        if bad:
            raise EspbenchError("bad_request", f"{op!r}: valor inválido {bad[0]!r} (minúsculas, números, '.', '_', '-')")
        dest = props if kind == "=" else add if kind == "+=" else remove
        if cat in dest:       # cat+=a cat-=b sí; cat+=a cat+=b no (va como cat+=a,b)
            raise EspbenchError("bad_request", f"{cat}{kind} aparece dos veces (varios valores: {cat}{kind}a,b)")
        if kind == "=":
            props[cat] = vals if len(vals) > 1 else (vals[0] if vals else None)
        elif not vals:
            raise EspbenchError("bad_request", f"{op!r}: falta el valor")
        else:
            (add if kind == "+=" else remove)[cat] = vals
    return props, add, remove


def check_props(where_or_values, categories: list, bench: Optional[str] = None) -> None:
    """bad_request si una categoría o un valor (cat, valor) no está en el catálogo, con el más parecido.
    `bench`: en qué bench agregarlo (el catálogo es de cada bench)."""
    by_cat = {c.get("id"): [v.get("id") for v in c.get("values") or []] for c in categories}
    for cat, val in where_or_values:
        if cat not in by_cat:
            raise EspbenchError("bad_request", f"categoría '{cat}' no existe" + _near(cat, list(by_cat)) +
                                f". Categorías: {', '.join(by_cat)} (`espbench props`)")
        if val is not None and val not in by_cat[cat]:
            raise EspbenchError("bad_request", f"{cat}: '{val}' no es un valor válido" + _near(val, by_cat[cat]) +
                                f". Válidos: {', '.join(by_cat[cat])} (`espbench props add {cat} {val}"
                                f"{' --bench ' + bench if bench else ''}` para agregarlo)")


def _near(x: str, options: list) -> str:
    m = difflib.get_close_matches(x, options, n=1, cutoff=0.5)
    return f" (¿'{m[0]}'?)" if m else ""


def merge_categories(lists, names: Optional[list] = None) -> list:
    """Unión de los catálogos de varios benches (mismas categorías, valores sumados). Con
    `names` (el bench de cada lista), cada valor lleva `benches`: dónde existe."""
    out, index = [], {}
    for i, cats in enumerate(lists):
        for c in cats or []:
            if c.get("id") not in index:
                index[c["id"]] = {**c, "values": []}
                out.append(index[c["id"]])
            have = {v.get("id"): v for v in index[c["id"]]["values"]}
            for v in c.get("values") or []:
                if v.get("id") not in have:
                    v = dict(v)
                    if names is not None:
                        v["benches"] = []
                    index[c["id"]]["values"].append(v)
                    have[v["id"]] = v
                if names is not None:
                    have[v["id"]]["benches"].append(names[i])
    return out


def _match_device(name: str, d: dict) -> bool:
    bare = bare_mac(name)
    tty = d.get("tty_name")
    return (name in (d.get("device_key"), d.get("sn"), tty, d.get("tty"), f"/dev/{tty}")
            or (bool(d.get("mac")) and bare_mac(d.get("mac")) == bare))


# ---------- benches (discovery: client/benches.py) ----------

def default_state_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("ESPBENCH_STATE_DIR") or pathlib.Path.home() / ".cache" / "espbench")


class Benches:
    """Los benches que encuentra client/benches.py, para el CLI sin host. La lista
    de benches se cachea BENCHES_TTL_S en state_dir/benches.json (escanear la
    tailnet sondea cada peer); los devices se piden en cada comando. Los benches
    viejos (sin `app: espbench`) se ignoran. `only`: solo el bench con ese nombre."""

    def __init__(self, state_dir: Optional[pathlib.Path] = None, only: Optional[str] = None,
                 scan: Optional[Callable] = None, ttl_s: Optional[float] = None, why: Optional[Callable] = None,
                 config: Optional["Config"] = None):
        self.cache_path = pathlib.Path(state_dir or default_state_dir()) / "benches.json"
        # Con usuario, /api/devices de cada bench va con el Bearer (un bench en mode required no lo da sin él)
        self._get_json = bench_discovery.authed_get_json(config.headers()) if config and config.authenticated else None
        self._why = why or bench_discovery.diagnose
        self.only = only
        self._scan = scan or bench_discovery.scan_cached
        self.ttl_s = BENCHES_TTL_S if ttl_s is None else ttl_s
        self.found: list = []
        self.cached = False

    def load(self, fresh: bool = False) -> list:
        kw = {"get_json": self._get_json} if self._get_json is not None else {}
        self.found, self.cached = self._scan(self.cache_path, ttl_s=self.ttl_s, fresh=fresh, **kw)
        return self.found

    def usable(self) -> list:
        out = [b for b in self.found if not b.legacy and (self.only is None or b.name == self.only)]
        if self.only is not None and not out:
            names = ", ".join(b.name for b in self.found if not b.legacy) or "ninguno"
            raise EspbenchError("not_found", f"no hay bench '{self.only}' (benches encontrados: {names})")
        return out

    def list(self, fresh: bool = False) -> list:
        """Benches usables con sus devices. Si la cache no tiene el bench pedido, escanea de nuevo."""
        self.load(fresh)
        try:
            return self.usable()
        except EspbenchError:
            if self.cached:
                self.load(True)
                return self.usable()
            raise

    def why_empty(self) -> str:
        """Por qué no se encontró ningún bench (bench_discovery.diagnose)."""
        return self._why()

    def _not_found(self, e, dev: str) -> "EspbenchError":
        if e.kind == "not_found" and not self.found:
            return EspbenchError("not_found", f"'{dev}': no se encontró ningún bench. {self.why_empty()}")
        return _resolve_error(e)

    def locate(self, dev: str):
        """(Bench, device) de la placa entre todos los benches. Si la lista de benches
        salió de la cache y la placa no está, escanea de nuevo una vez (puede haber
        un bench nuevo). Errores: not_found, ambiguous (con `matches`)."""
        dev = (dev or "").strip()
        if not dev:
            raise EspbenchError("bad_request", "falta la placa (device_key, SN, MAC o tty)")
        found = self.list()
        try:
            return bench_discovery.resolve(dev, found)
        except bench_discovery.ResolveError as e:
            if e.kind != "not_found" or not self.cached:
                raise self._not_found(e, dev)
        try:
            return bench_discovery.resolve(dev, self.list(fresh=True))
        except bench_discovery.ResolveError as e:
            raise self._not_found(e, dev)


def _resolve_error(e) -> "EspbenchError":
    if e.kind == "ambiguous":
        matches = [{"bench": b.name, "tty": d.get("tty_name"), "key": d.get("device_key") or d.get("sn"),
                    "mac": d.get("mac")} for b, d in e.hits]
        return EspbenchError("ambiguous", str(e), data={"matches": matches})
    return EspbenchError("not_found", str(e))


def location_matches(location: Optional[str], wanted: str) -> bool:
    """`ls --location`: la ubicación del bench contiene `wanted` (sin mayúsculas ni espacios de más);
    `wanted` vacío = benches sin ubicación."""
    wanted = " ".join(wanted.split()).lower()
    have = " ".join((location or "").split()).lower()
    return wanted in have if wanted else not have


def bench_summary(b, me: Optional[str] = None, exclude: Optional[dict] = None, props: Optional[bool] = None) -> dict:
    """Lo que `espbench benches` muestra de un bench. `exclude`: los exclude_pick de su
    catálogo (Client.excluded()); `props`: si soporta nota y propiedades."""
    devs = [d for d in b.devices if d.get("mac")]
    return {"name": b.name, "location": b.location, "url": b.url, "host": f"{b.address}:{b.port}",
            "version": b.version, "auth": b.auth,
            "supported": not b.legacy, "props": props, "ok": b.ok, "error": b.error, "boards": len(devs),
            "available": sum(1 for d in devs if summarize_device(d, me, exclude)["available"])}


def bench_tokens() -> dict:
    """Tokens de la API por bench (opcional): `"tokens": {"<bench>": "<token>"}` en
    ~/.config/espbench-benches.json. Sin eso, el token es uno solo (ESPBENCH_TOKEN / perfil)."""
    try:
        t = bench_discovery.load_config().get("tokens")
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in t.items()} if isinstance(t, dict) else {}


def config_for_bench(cfg: "Config", b) -> "Config":
    """La config para hablarle a un bench del discovery: su url, y su token si
    espbench-benches.json tiene uno (salvo --token/ESPBENCH_TOKEN explícito: gana el flag/env)."""
    token = cfg.token
    tok = bench_tokens().get(b.name)
    if tok and cfg.sources.get("token") not in ("flag", "env"):
        token = tok
    return dataclasses.replace(cfg, host=b.url, token=token, sources=dict(cfg.sources))


# ---------- artefacto y flash por TCP (antes en deploy.py) ----------

def collect_artifact(build_dir: pathlib.Path, include_elf: bool = True,
                     log: Optional[Callable[[str], None]] = None) -> pathlib.Path:
    """ZIP con flasher_args.json del build dir + los .bin que nombra (+ el .elf
    como firmware.elf, para decodificar backtraces en la Pi). Devuelve la ruta
    del zip, en un directorio temporal propio."""
    log = log or (lambda msg: None)
    build_dir = pathlib.Path(build_dir)
    log("Recolectando archivos para flashear...")
    fa = build_dir / "flasher_args.json"
    if not fa.exists():
        raise EspbenchError("bad_request", f"no existe {fa} (corré un build primero)")
    tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="artifact_"))
    out = tmpdir / "artifact.zip"
    log(f"Creando ZIP en {out}")

    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        copied = set()

        def add(p: pathlib.Path):
            p = p.resolve()
            if p.is_file() and p not in copied:
                z.write(p, arcname=p.name)
                copied.add(p)
                log(f"+ {p.name} ({p.stat().st_size} bytes)")

        def add_rel(path):
            if path:
                bp = pathlib.Path(path)
                add(bp if bp.is_absolute() else build_dir / bp)

        z.write(fa, arcname="flasher_args.json")
        log("+ flasher_args.json")
        J = json.loads(fa.read_text(encoding="utf-8"))

        ff = J.get("flash_files")
        if isinstance(ff, dict):
            log(f"flash_files es dict con {len(ff)} entradas")
            for _off, path in ff.items():
                add_rel(path)
        elif isinstance(ff, list):
            log(f"flash_files es list con {len(ff)} entradas")
            for it in ff:
                path = None
                if isinstance(it, (list, tuple)) and len(it) >= 2:
                    path = it[1]
                elif isinstance(it, dict):
                    path = it.get("file") or it.get("bin_file") or it.get("path")
                add_rel(path)

        for key in ["bootloader", "app", "partition-table", "otadata"]:
            entry = J.get(key)
            if isinstance(entry, dict):
                add_rel(entry.get("file"))

        for rel in ["bootloader/bootloader.bin", "partition_table/partition-table.bin", "ota_data_initial.bin",
                    "clc1.bin", "app.bin"]:
            p = build_dir / rel
            if p.exists():
                add(p)

        if include_elf:
            elf_files = list(build_dir.glob("*.elf"))
            if elf_files:
                z.write(elf_files[0], arcname="firmware.elf")
                log(f"+ firmware.elf ({elf_files[0].stat().st_size} bytes)")
            else:
                log("WARNING: no .elf found in build dir, skipping")

    log(f"✓ Artifact creado: {out.name} ({out.stat().st_size / (1024 * 1024):.2f} MB)")
    return out


def hw_model_from_build(build_dir: pathlib.Path) -> Optional[str]:
    """hw_model de build/project_description.json (project_name hasta el último '-')."""
    desc = pathlib.Path(build_dir) / "project_description.json"
    if not desc.exists():
        return None
    try:
        pname = json.loads(desc.read_text()).get("project_name", "")
    except Exception:
        return None
    if not pname:
        return None
    idx = pname.rfind("-")
    return pname[:idx] if idx >= 0 else pname


def _remote_name(r: dict) -> str:
    return r.get("name") or r.get("device_key") or r.get("host", "?")


def flash_one(remote_cfg: dict, artifact: pathlib.Path, digest: str, size: int,
              job_id: str, chip: str, flash_baud: int, encrypt: bool, erase: bool,
              on_status: Optional[Callable[[str], None]] = None,
              on_line: Optional[Callable[[str], None]] = None,
              on_log: Optional[Callable[[str], None]] = None) -> dict:
    """Un pedido upload_and_flash por TCP (remote/server/protocol.py). Devuelve
    la respuesta final del server (+ name y logs), o {"ok": False, "error": ...}.
    Nunca levanta: un error de red queda con "network": True."""
    name = _remote_name(remote_cfg)
    logs = []

    def log(msg):
        logs.append(msg)
        if on_log:
            on_log(msg)

    def status(phase):
        if on_status:
            on_status(phase)
        log(f"  {phase}")

    lock_user = str(remote_cfg.get("lock_user") or "").strip()
    lock_token = str(remote_cfg.get("lock_token") or "").strip()
    user = str(remote_cfg.get("user") or "").strip()
    key = str(remote_cfg.get("key") or "").strip()
    tailscale = bool(remote_cfg.get("tailscale"))     # D15: sin clave ni par, el bench me reconoce por la IP
    if not (user and key) and (not lock_user or not lock_token) and not tailscale:
        return {"ok": False, "name": name, "error": "falta user/key (o lock_user/lock_token) en config", "logs": logs}

    token = str(remote_cfg.get("token", ""))
    host = remote_cfg["host"]
    port = int(remote_cfg["port"])
    header = {
        "token": token, "action": "upload_and_flash",
        "job_id": f"{job_id}_{name}", "chip": chip, "baud": flash_baud,
        "encrypt": bool(encrypt), "erase": bool(erase),
        "artifact_size": size, "artifact_sha256": digest, "artifact_name": artifact.name,
        "lock_user": lock_user, "lock_token": lock_token,
        "stream": True,
    }
    if user and key:        # usuario del bench: reemplaza al token y al par (un bench sin users.json usa el par)
        header.update(user=user, key=key)
    if (user and key) or tailscale:     # el agente y la sesión van con la clave o con la persona de Tailscale
        if remote_cfg.get("agent"):
            header["agent"] = str(remote_cfg["agent"])
        if remote_cfg.get("session"):
            header["session"] = str(remote_cfg["session"])
    try:
        status("conectando...")
        s = socket.create_connection((host, port), timeout=30)
        try:
            send_msg(s, header)
            status("esperando ACK...")
            ack = recv_msg(s)
            if not ack.get("ok") or ack.get("phase") != "ready":
                err = ack.get("message") or ack.get("error") or "ACK fallido"
                return {**ack, "ok": False, "name": name, "error": err, "code": ack.get("error"), "logs": logs}
            status(f"enviando artifact ({size / (1024 * 1024):.1f} MB)...")
            with artifact.open("rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    s.sendall(chunk)
            status("flasheando...")
            s.settimeout(300)
            stream_lines = []
            while True:
                msg = recv_msg(s)
                if "ok" in msg:  # mensaje final (server nuevo o viejo)
                    resp = msg
                    break
                if msg.get("phase") == "log":
                    line = msg.get("line", "")
                    stream_lines.append(line)
                    if on_line:
                        on_line(line)
            resp.setdefault("name", name)
            if not resp.get("ok"):
                resp.setdefault("code", resp.get("error"))
            resp["logs"] = logs + stream_lines
            return resp
        finally:
            s.close()
    except Exception as e:
        return {"ok": False, "name": name, "error": str(e), "logs": logs,
                "network": isinstance(e, (OSError, ConnectionError))}


# ---------- rangos del log ----------

class _Range:
    """Junta los polls de una espera: líneas (con cabeza + cola como el server),
    eventos, el primer start y el último end."""

    def __init__(self, max_lines: int):
        self.max = max(1, max_lines)
        self.head_n = min(HEAD_LINES, self.max // 2)
        self.head: list = []
        self.tail: list = []
        self.count = 0
        self.date: Optional[str] = None
        self.start: Optional[str] = None
        self.end: Optional[str] = None
        self.events: list = []
        self.truncated = False
        self.last: dict = {}

    def add(self, r: dict) -> None:
        self.last = r
        if self.start is None:
            self.start = r.get("start")
        self.end = r.get("end") or self.end
        self.truncated = self.truncated or bool(r.get("truncated"))
        date = r.get("date")
        if self.date is None:
            self.date = date
        for line in r.get("lines") or []:
            # Cada poll lleva su `date`: una línea de otro día que el primero, con fecha
            if date and date != self.date and _TIME_LINE_RE.match(line):
                line = f"{date} {line}"
            self._push(line)
        seen = {_event_id(e) for e in self.events}
        self.events += [e for e in r.get("events") or [] if _event_id(e) not in seen]

    def _push(self, line: str) -> None:
        self.count += 1
        if len(self.head) < self.head_n:
            self.head.append(line)
            return
        self.tail.append(line)
        if len(self.tail) > self.max - self.head_n:
            self.tail.pop(0)

    def lines(self) -> list:
        omitted = self.count - len(self.head) - len(self.tail)
        if omitted <= 0:
            return self.head + self.tail
        self.truncated = True
        marker = "… 1 línea omitida …" if omitted == 1 else f"… {omitted} líneas omitidas …"
        return self.head + [marker] + self.tail


_UNSET = object()
_NEVER = "re:(?!)"                   # until que nunca matchea (idle con eco)
_API_EVENTS = ("send", "command", "reserve", "release")


def _event_id(e: dict) -> str:
    """Un evento entero (dos `state` pueden compartir cursor: tipo+cursor no alcanza)."""
    return json.dumps(e, sort_keys=True, ensure_ascii=False)


def _output_after_echo(lines: list, echo: str) -> bool:
    """¿Hay líneas después de la del eco en este poll? (eco y respuesta juntos)."""
    text = (echo or "").strip()
    bodies = [l.split(" ", 2)[2] if _TIME_LINE_RE.match(l) and l.count(" ") >= 2 else l for l in lines]
    for i, body in enumerate(bodies):
        if body.rstrip().endswith(text):
            return any(b.strip() for b in bodies[i + 1:])
    return False


def _cursor_lt(a: Optional[str], b: Optional[str]) -> bool:
    pa, pb = parse_cursor(a), parse_cursor(b)
    return bool(pa and pb and pa[0] == pb[0] and pa[1:] < pb[1:])


# ---------- users.json local (espbench users, spec bench-v3 §4.6) ----------

def users_file() -> pathlib.Path:
    """users.json del admin (solo hashes): ~/.config/espbench-users.json o ESPBENCH_USERS_FILE."""
    return pathlib.Path(os.environ.get("ESPBENCH_USERS_FILE")
                        or pathlib.Path.home() / ".config" / "espbench-users.json")


def load_users_file(path: Optional[pathlib.Path] = None) -> dict:
    import common
    path = pathlib.Path(path or users_file())
    data = _read_json(path)
    if data is None:
        if path.exists():
            raise EspbenchError("bad_request", f"{path} no es JSON válido")
        return common.empty_users_doc()
    try:
        return common.validate_users_doc(data)
    except common.UsersError as e:
        raise EspbenchError("bad_request", f"{path}: {e}")


def save_users_file(doc: dict, path: Optional[pathlib.Path] = None) -> pathlib.Path:
    path = pathlib.Path(path or users_file())
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".espbench-users.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


# ---------- sesiones de agente locales (agents.json, F2) ----------

def agents_path(state_dir=None) -> pathlib.Path:
    return pathlib.Path(state_dir or default_state_dir()) / "agents.json"


def agents_load(state_dir=None) -> dict:
    data = _read_json(agents_path(state_dir))
    return data if isinstance(data, dict) else {}


def agents_update(state_dir, fn) -> dict:
    """Leer-modificar-escribir agents.json ({sesión: {agent, user, purpose, created, hosts}}) con flock."""
    path = agents_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path.with_name(path.name + ".lck")), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        data = agents_load(state_dir)
        fn(data)
        tmp_fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".agents.", suffix=".tmp")
        with os.fdopen(tmp_fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
        return data
    finally:
        os.close(fd)


# ---------- cliente ----------

class Client:
    """Un cliente contra una Pi. `log(msg)`: progreso para humanos (el CLI lo
    manda a stderr; con --json, a ningún lado)."""

    def __init__(self, config: Config, poll_s: float = POLL_S, log: Optional[Callable[[str], None]] = None,
                 http_timeout: float = HTTP_TIMEOUT_S, state_dir: Optional[pathlib.Path] = None,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.config = config
        self.poll_s = poll_s
        self.log = log or (lambda msg: None)
        self.http_timeout = http_timeout
        self.state_dir = pathlib.Path(state_dir or default_state_dir())
        self._clock = clock
        self._sleep = sleep
        self._catalog = None

    # ----- HTTP -----

    def request(self, method: str, path: str, query: Optional[dict] = None, body: Optional[dict] = None):
        url = self.config.base_url + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        headers.update(self.config.headers())
        if self.config.authenticated and self.config.session:
            self._note_session_host()
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise _http_error(e)
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise EspbenchError("network", f"sin conexión con {self.config.base_url}: {reason}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            raise EspbenchError("unexpected", f"respuesta no JSON de {path}")

    # ----- placas -----

    def devices(self) -> list:
        return self.request("GET", "/api/devices") or []

    def properties(self) -> list:
        """Categorías de propiedades con los valores del bench (GET /api/properties). Un
        bench viejo no lo tiene: not_found."""
        if self._catalog is None:
            self._catalog = (self.request("GET", "/api/properties") or {}).get("categories") or []
        return self._catalog

    def version(self) -> dict:
        try:
            return self.request("GET", "/api/version") or {}
        except EspbenchError:
            return {}

    # ----- sesiones de agente (F2, spec bench-v3 §5) -----

    def _note_session_host(self) -> None:
        """agent stop / ping saben a qué benches ir: cada bench donde se usó la sesión queda en agents.json."""
        if getattr(self, "_session_noted", None) == self.config.session:
            return
        self._session_noted = self.config.session
        url, sid = self.config.base_url, self.config.session

        def add(data):
            hosts = data.setdefault(sid, {}).setdefault("hosts", [])
            if url not in hosts:
                hosts.append(url)
        try:
            agents_update(self.state_dir, add)
        except OSError:
            pass        # sin registro local: agent stop va a todos los benches igual

    def heartbeat(self, sid: str, purpose: Optional[str] = None) -> dict:
        return self.request("POST", f"/api/sessions/{urllib.parse.quote(sid, safe='')}/heartbeat",
                            body={"purpose": purpose, "host": socket.gethostname()[:64]}) or {}

    def end_session(self, sid: str) -> dict:
        return self.request("DELETE", f"/api/sessions/{urllib.parse.quote(sid, safe='')}") or {}

    def keep_session(self, sid: str) -> dict:
        return self.request("POST", f"/api/sessions/{urllib.parse.quote(sid, safe='')}/keep") or {}

    def sessions(self, user: Optional[str] = None) -> dict:
        return self.request("GET", "/api/sessions", {"user": user}) or {}

    def whoami(self) -> dict:
        """Quién soy para este bench (GET /api/whoami): principal, rol, auth (user | token | None), mode."""
        try:
            return self.request("GET", "/api/whoami") or {}
        except EspbenchError as e:
            if e.error == "not_found":
                raise EspbenchError("unsupported", f"el bench {self.config.base_url} no tiene usuarios (versión "
                                                   "anterior a F1): actualizalo")
            raise

    def put_users(self, doc: dict) -> dict:
        """Sube users.json entero (PUT /api/users, rol admin; solo si `version` es mayor que la del bench)."""
        return self.request("PUT", "/api/users", body=doc) or {}

    def require_meta(self, what: str = "notas/propiedades") -> list:
        """El catálogo de propiedades, o `unsupported` si el bench es anterior (no tiene
        /api/properties: el PATCH de nota/props daría 'device_key requerido')."""
        try:
            return self.properties()
        except EspbenchError as e:
            if e.error != "not_found":
                raise
            v = self.version()
            raise EspbenchError("unsupported", f"el bench {v.get('name') or self.config.base_url} "
                                               f"({v.get('version') or 'versión vieja'}) no soporta {what}: "
                                               "actualizalo (botón update en bench-master o espbench-update)")

    def excluded(self) -> dict:
        """{cat: valores con exclude_pick}; sin catálogo, DEFAULT_EXCLUDE."""
        try:
            return {c["id"]: tuple(v["id"] for v in c.get("values") or [] if v.get("exclude_pick"))
                    for c in self.properties()}
        except EspbenchError:
            return DEFAULT_EXCLUDE

    def summarize(self, d: dict) -> dict:
        return summarize_device(d, self.config.me, self.excluded())

    def set_meta(self, board: "Board", **fields) -> dict:
        """Nota / propiedades de la placa (PATCH /api/devices/{MAC}); `user` = el principal (con usuario, el bench
        lo toma del Bearer) o ESPBENCH_USER."""
        if not board.mac:
            raise EspbenchError("not_found", f"la placa '{board.name}' no tiene MAC: no hay dónde guardar nota/props")
        body = dict(fields)
        if self.config.me:
            body["user"] = self.config.me
        return self.request("PATCH", f"/api/devices/{bare_mac(board.mac)}", body=body) or {}

    def resolve(self, name: str, write: bool = False, need_mac: bool = True) -> Board:
        """device_key, SN, MAC o tty → Board, con /api/devices. Una placa que no
        está ahí (desconectada) se puede leer igual por key (las lecturas son
        por MAC en la Pi); para escribir tiene que estar viva. need_mac: el log
        y los eventos por placa necesitan la MAC."""
        name = (name or "").strip()
        if not name:
            raise EspbenchError("bad_request", "falta la placa (device_key, SN, MAC o tty)")
        found = [d for d in self.devices() if _match_device(name, d)]
        if not found and "@" in name:
            # <dev>@<bench> con host fijo: vale si el bench es este; si no, que lo diga
            dev, _, bench = name.rpartition("@")
            here = self.version().get("name")
            if dev and bench == here:
                return self.resolve(dev, write=write, need_mac=need_mac)
            if dev:
                raise EspbenchError("bad_request", f"'{name}': el host configurado ({self.config.base_url}) es el "
                                                   f"bench '{here or '?'}', no '{bench}'. Sin --host / ESPBENCH_HOST "
                                                   "el CLI busca la placa en todos los benches")
        live = [d for d in found if d.get("state") not in (None, "disconnected")]
        pick = (live or found or [None])[0]
        if pick is None:
            if write:
                raise EspbenchError("not_found", f"no hay placa '{name}' conectada (ver `espbench ls`)")
            return Board(name=name, key=name)
        board = Board.from_info(name, pick)
        if write and not board.live:
            raise EspbenchError("not_found", f"la placa '{name}' está desconectada o sin proceso "
                                             f"({board.state or 'sin estado'})")
        if not board.mac and need_mac and not write:
            raise EspbenchError("not_found", f"la placa '{name}' todavía no tiene MAC: no hay log por placa")
        return board

    def _board_path(self, key: str, what: str) -> str:
        return f"/api/board/{urllib.parse.quote(key, safe='')}/{what}"

    def board_log(self, key: str, **params) -> dict:
        r = self.request("GET", self._board_path(key, "log"), params)
        if (params.get("cat") or params.get("level")) and "filter" not in r:
            # un bench anterior ignora cat/level y devolvería todo sin filtrar
            raise EspbenchError("unsupported", "este bench no filtra el log por categoría ni nivel: actualizalo")
        return r

    def board_events(self, key: str, types: Optional[str] = None, since: Optional[str] = None,
                     limit: Optional[int] = None, order: Optional[str] = None) -> dict:
        return self.request("GET", self._board_path(key, "events"),
                            {"type": types, "since": since, "limit": limit, "order": order})

    # ----- reservas (registro local: "este agente reservó esta placa") -----
    # Por MAC (no por host: "pi", "pi:8080" y "http://pi:8080" son la misma Pi).
    # Dos agentes con el mismo state_dir y el mismo lock_user comparten la
    # reserva: un ESPBENCH_USER por agente.

    def _resv_path(self) -> pathlib.Path:
        return self.state_dir / "reservations.json"

    def _resv_key(self, board: Board) -> str:
        return bare_mac(board.mac) or board.name

    def _resv_load(self) -> dict:
        try:
            data = json.loads(self._resv_path().read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _resv_update(self, fn: Callable[[dict], None]) -> None:
        """Leer-modificar-escribir con flock (varios agentes en la misma máquina)
        y reemplazo atómico (un lector nunca ve el archivo a medias)."""
        path = self._resv_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path.with_name(path.name + ".lck")), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:       # Windows: sin flock (dos agentes en la misma máquina pueden pisarse)
                fcntl.flock(fd, fcntl.LOCK_EX)
            data = self._resv_load()
            fn(data)
            tmp_fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".reservations.", suffix=".tmp")
            with os.fdopen(tmp_fd, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, path)
        finally:
            os.close(fd)

    def _forget_reservation(self, board: Board) -> None:
        if self._resv_key(board) in self._resv_load():
            self._resv_update(lambda data: data.pop(self._resv_key(board), None))

    def holds_reservation(self, board: Board) -> bool:
        rec = self._resv_load().get(self._resv_key(board))
        return bool(rec) and rec.get("user") == self.config.me

    def _write(self, board: Board, path: str, body: dict):
        """Escritura de un agente: si la reserva ya no es suya, la olvida (la
        próxima escritura no la exige) y lo dice."""
        try:
            return self.request("POST", path, body=body)
        except EspbenchError as e:
            if e.error == "reservation_lost":
                self._forget_reservation(board)
                e.message += f" — reserva local olvidada: `espbench reserve {board.label}` para volver a tomarla"
            raise

    def _write_body(self, board: Board, **extra) -> dict:
        """expect_mac + par del lock (+ require_reservation si este cliente
        reservó la placa). Nunca `force`."""
        body = dict(extra)
        body.update(self.config.creds())
        if board.mac:
            body["expect_mac"] = board.mac
        if self.holds_reservation(board):
            body["require_reservation"] = True
        return body

    # ----- escrituras -----

    def send(self, board: Board, text: str, enter: bool = True) -> dict:
        return self._write(board, f"/api/device/{board.tty}/send", self._write_body(board, text=text, enter=enter))

    def command(self, board: Board, command: str) -> dict:
        return self._write(board, f"/api/device/{board.tty}/command/{command}", self._write_body(board))

    def test_event(self, board: Board, **body) -> dict:
        """Aviso de una corrida de `espbench test` (phase start | case | result | end; remote/server/testrun.py)."""
        return self._write(board, f"/api/device/{board.tty}/test", self._write_body(board, **body))

    def reserve(self, board: Board, ttl_s: int) -> dict:
        body = {**self.config.require_creds("reserve"), "ttl_s": int(ttl_s)}
        if board.mac:
            body["expect_mac"] = board.mac
        r = self.request("POST", f"/api/device/{board.tty}/reserve", body=body)
        rec = {"user": self.config.me, "expires": r.get("expires"), "tty": board.tty, "board": board.label,
               "host": self.config.base_url}
        self._resv_update(lambda data: data.__setitem__(self._resv_key(board), rec))
        return r

    def release(self, board: Board) -> dict:
        r = self.request("POST", f"/api/device/{board.tty}/release", body=self.config.require_creds("release"))
        self._forget_reservation(board)
        return r

    def restart_session(self, board: Board) -> dict:
        r = self._write(board, f"/api/device/{board.tty}/devremote-reset", self._write_body(board))
        if not (r or {}).get("ok"):
            raise EspbenchError("unexpected", f"devremote --reset falló: {(r or {}).get('stderr') or r}")
        return r

    # ----- rango del log con espera -----

    def crash_snapshot(self, key: str) -> Optional[set]:
        """Los panic que ya existen, para tomar ANTES de escribir (send, flash,
        reset) y pasarle a read_range/verify como `known`: un panic que no está
        acá es nuevo. None si no se pudo (sin la foto no se aplica la regla de
        "nuevo": mejor perder el caso del prompt que contar panics viejos)."""
        try:
            evs = (self.board_events(key, types="panic", limit=50) or {}).get("events") or []
        except EspbenchError as e:
            if e.error == "network":
                raise
            return None
        return {_event_id(e) for e in evs}

    def read_range(self, key: str, since: Optional[str] = None, until: Optional[str] = None,
                   around: Optional[str] = None, before: Optional[int] = None, after: Optional[int] = None,
                   grep: Optional[str] = None, src: Optional[str] = None, max_lines: Optional[int] = None,
                   cat: Optional[str] = None, level: Optional[str] = None,
                   timeout_s: Optional[float] = None, for_s: Optional[float] = None, echo: Optional[str] = None,
                   expect_panic: bool = False, idle_needs_output: bool = False,
                   fail_on=CRASH_TYPES, known=_UNSET) -> dict:
        """Rango del log (§5, §7.3) con la espera del lado del cliente.

        - Sin until/idle/for: un solo pedido (rango histórico).
        - `until` (lo evalúa el server): poll cada poll_s desde el `end` anterior,
          con `echo` hasta que llega `echo_seen`.
        - `until="idle:D"`: sin líneas nuevas por D. Con `echo` (send), el silencio
          cuenta recién desde la primera línea nueva DESPUÉS del eco; si en D no
          apareció el eco (firmware sin eco), desde la primera línea nueva.
        - `for_s`: ventana fija (con until, es el tope: no encontrado = timeout).
        - Un `panic`/`boot_loop` (fail_on) en el rango corta: error `crashed`, o
          ok con expect_panic. Salvo que sea lo que se buscaba (until=panic).
          `known`: foto de crash_snapshot() tomada antes de escribir (default:
          se toma al empezar; None: sin la regla de "nuevo").
        - `session_ended` sin until_found: error `session_ended`.

        Devuelve un dict con `error` (None, timeout, crashed, session_ended) y
        `reason` (range, until, idle, for, panic). Los errores HTTP levantan
        EspbenchError."""
        params = {"grep": grep, "src": src, "max_lines": max_lines, "cat": cat, "level": level}
        if around:
            r = self.board_log(key, around=around, before=before, after=after, **params)
            return self._result(key, _single(r, max_lines), reason="range", error=None, until=None)
        idle_s = None
        server_until = until or None
        if until and until.startswith("idle:"):
            idle_s = parse_duration(until[5:], "idle")
            # Sin until, el server no procesa el eco: un patrón que nunca matchea
            # lo hace evaluar las líneas lógicas y devolver echo_seen.
            server_until = _NEVER if echo else None
        waiting = server_until is not None or idle_s is not None or for_s is not None
        if not waiting:
            r = self.board_log(key, since=since, **params)
            return self._result(key, _single(r, max_lines), reason="range", error=None, until=None)

        if timeout_s is None:
            timeout_s = DEFAULT_TIMEOUT_S
        fail_on = tuple(t for t in fail_on if t != server_until)
        if known is _UNSET:
            known = self.crash_snapshot(key) if "panic" in fail_on else None
        acc = _Range(max_lines or DEFAULT_MAX_LINES)
        cur = since or "session"
        echo_pending = echo if server_until else None
        # idle con eco: el eco no es la respuesta (antes cortaba con solo el eco)
        echo_done = not (idle_s is not None and echo_pending)
        t0 = self._clock()
        last_change, seen_output, any_change, prev_end, active = t0, False, False, None, False
        report_until = None if server_until == _NEVER else until

        def finish(crash, reason="crash", error="crashed"):
            return self._finish(key, acc, crash, expect_panic, reason, error, fail_on, known, report_until)

        while True:
            r = self.board_log(key, since=cur, until=server_until, echo=echo_pending, **params)
            acc.add(r)
            now = self._clock()
            changed = r.get("end") != (prev_end if prev_end is not None else r.get("start"))
            prev_end = r.get("end")
            if changed:
                last_change, any_change = now, True
            if r.get("echo_seen") and echo_pending:
                echo_pending = None
                if not echo_done:
                    echo_done, last_change = True, now
                    seen_output = _output_after_echo(r.get("lines") or [], echo)
            elif changed and echo_done:
                seen_output = True
            if not echo_done and now - t0 >= idle_s:
                echo_done, echo_pending, seen_output = True, None, any_change     # firmware sin eco
            # Con actividad (en este poll o el anterior), los crash salen de /events: ver _crash_since.
            crash = self._crash_since(key, acc, fail_on, known) if fail_on and (changed or active) else None
            active = changed
            if crash is not None:
                return finish(crash)
            if r.get("until_found"):
                return finish(None, "until", None)
            if r.get("session_ended"):
                return finish(None, "session_ended", "session_ended")
            elapsed = now - t0
            if idle_s is not None and echo_done and (seen_output or not idle_needs_output) \
                    and now - last_change >= idle_s:
                return finish(None, "idle", None)
            if for_s is not None and elapsed >= for_s:
                return finish(None, "for", "timeout" if report_until else None)
            if for_s is None and elapsed >= timeout_s:
                return finish(None, "timeout", "timeout")
            cur = r.get("end") or cur
            self._sleep(self.poll_s)

    def _crash_since(self, key: str, acc: _Range, fail_on, known: Optional[set]) -> Optional[dict]:
        """Primer panic/boot_loop (fail_on) del rango según /events: uno con
        cursor en [start, end), o un `panic` NUEVO (no estaba en `known`) de la
        misma sesión con cursor antes de start.

        Los `events` de cada respuesta de /log no alcanzan: (1) un evento se
        escribe un instante después de su línea, y si llegó tarde a un poll el
        siguiente (desde `end`) ya no lo incluye; (2) el cursor de un evento es
        el inicio de su línea LÓGICA: un panic que llega como `↪` de un prompt de
        esp_console (`esp> ` sin \\n, que ya salió al archivo) queda con el
        cursor del prompt, anterior al start del poll que lo trae (y hasta al
        start del rango). La regla de "nuevo" es solo para panic: un `boot` o
        `boot_loop` empieza siempre en su propia línea `rst:`, y con ella el boot
        recién encontrado por --verify (su evento llega después de la línea) se
        tomaba como un reinicio en la ventana."""
        start, end = parse_cursor(acc.start), parse_cursor(acc.end)
        if not start or not end or start[0] != end[0]:
            return None
        try:
            evs = (self.board_events(key, types=",".join(fail_on), limit=50) or {}).get("events") or []
        except EspbenchError as e:
            if e.error == "network":
                raise
            return None
        for e in evs:
            c = parse_cursor(e.get("cursor"))
            if not c or c[0] != start[0] or c[1:] >= end[1:]:
                continue
            new_panic = e.get("type") == "panic" and known is not None and _event_id(e) not in known
            if c[1:] >= start[1:] or new_panic:
                return e
        return None

    def _finish(self, key: str, acc: _Range, crash: Optional[dict], expect_panic: bool,
                reason: str, error: Optional[str], fail_on, known, until) -> dict:
        """Cierra una espera. Sin crash visto, un último /events: el del final
        puede haberse escrito después del último poll."""
        if crash is None and fail_on and acc.start and acc.end:
            crash = self._crash_since(key, acc, fail_on, known)
        if crash is not None:
            if expect_panic and crash.get("type") == "panic":
                reason, error = "panic", None
            else:
                reason, error = "crash", "crashed"
        out = self._result(key, acc, reason=reason, error=error, until=until)
        if crash is not None:
            out["crash"] = crash
        return out

    def _result(self, key: str, acc: _Range, reason: str, error: Optional[str], until: Optional[str]) -> dict:
        """Compacto (tokens): until_found/match solo si hubo until; truncated y
        session_ended solo si son true; sin los eventos del api en el punto de
        partida (la escritura que lo abrió, una reserva) ni anteriores al rango."""
        last = acc.last
        out = {"ok": error is None, "board": key, "reason": reason, "date": acc.date, "lines": acc.lines(),
               "start": acc.start, "end": acc.end}
        if until is not None:
            out["until_found"] = bool(last.get("until_found"))
            if last.get("match"):
                out["match"] = last["match"]
            if last.get("until_found") and last.get("match_cursor"):
                out["match_cursor"] = last["match_cursor"]      # inicio de la línea lógica del match
        if acc.truncated:
            out["truncated"] = True
        if last.get("session_ended"):
            out["session_ended"] = True
        start = parse_cursor(acc.start)
        evs = []
        for e in acc.events:
            c = parse_cursor(e.get("cursor"))
            if start and c and c[0] == start[0] and (c[1:] < start[1:] or
                                                     (c[1:] == start[1:] and e.get("type") in _API_EVENTS)):
                continue
            evs.append(e)
        if evs:
            out["events"] = evs
        if error is not None:
            out["error"] = error
            out["message"] = _RANGE_MESSAGES.get(error, error)
        return out

    # ----- flash y verificación -----

    def _wait_new_session(self, key: str, old_sid: str, deadline: float) -> Optional[str]:
        """Placas USB-Serial-JTAG (S3/C3): el reset re-enumera el USB y arranca
        una sesión nueva del proceso. Espera a que output.log tenga otra."""
        while self._clock() < deadline:
            try:
                sid = (self.board_events(key, limit=1) or {}).get("session")
            except EspbenchError as e:
                if e.error == "network":
                    raise
                sid = None
            if sid and sid != old_sid:
                return sid
            self._sleep(self.poll_s)
        return None

    def wait_ready(self, board: Board, timeout_s: float = READY_TIMEOUT_S) -> Optional[Board]:
        """Espera state == monitoring (o unknown) de la placa por MAC (el tty
        puede cambiar en una re-enumeración). None si no llegó."""
        deadline = self._clock() + timeout_s
        while True:
            for d in self.devices():
                if board.mac and bare_mac(d.get("mac")) == bare_mac(board.mac) \
                        and d.get("state") in ("monitoring", "unknown"):
                    return Board.from_info(board.name, d)
            if self._clock() >= deadline:
                return None
            self._sleep(self.poll_s)

    def verify(self, board: Board, since: str, window_s: float = VERIFY_WINDOW_S, until: Optional[str] = None,
               timeout_s: float = VERIFY_TIMEOUT_S, expect_panic: bool = False,
               max_lines: Optional[int] = None, known=_UNSET) -> dict:
        """--verify (§8.2, §12.1): el primer `boot` después de `since` (si la
        sesión termina sin boot, sigue en la sesión nueva), y después una ventana
        de asentamiento: falla si en ella hay otro boot, un panic o boot_loop.
        Con `until`, además espera X desde el boot. `known`: crash_snapshot()
        tomada antes del flash/reset (default: ahora)."""
        key = board.key
        if known is _UNSET:
            known = self.crash_snapshot(key)
        deadline = self._clock() + timeout_s
        cur, sid = since, (parse_cursor(since) or (None,))[0]
        sessions = []
        while True:
            remaining = max(0.0, deadline - self._clock())
            r = self.read_range(key, since=cur, until="boot", timeout_s=remaining, max_lines=max_lines,
                                expect_panic=expect_panic, known=known)
            if r.get("error") == "session_ended" and not r.get("until_found") and sid:
                new = self._wait_new_session(key, sid, deadline)
                if new is None:
                    r["message"] = "la sesión terminó y no arrancó otra a tiempo"
                    return self._verify_result(r, None, None, window_s, sessions)
                self.log(f"sesión nueva {new} (la placa re-enumeró el USB): sigo ahí")
                sessions.append(new)
                cur, sid = f"c:{new}:0", new
                continue
            break
        loop_at_boot = _loop_at_boot(r)
        if loop_at_boot:
            # El boot encontrado es el que SerialWatch contó como inicio de un boot
            # loop (resets que no pasaron por el monitor: botón EN, un server
            # viejo...). No es un crash del firmware nuevo: queda informativo, y
            # la ventana igual ve el próximo reinicio por su línea.
            r = {k: v for k, v in r.items() if k not in ("crash", "error", "message")}
            r.update(ok=True, reason="until")
        if r.get("error") or r.get("reason") == "panic":
            if r.get("error") == "timeout":
                r["message"] = "no apareció el boot después del flash/reset"
            return self._verify_result(r, None, None, window_s, sessions)
        boot_end = r["end"]
        w = self._settle(key, boot_end, window_s, max_lines, expect_panic, known) if window_s > 0 else None
        u = None
        if until and (w is None or w.get("ok")) and (w is None or w.get("reason") != "panic"):
            remaining = max(1.0, deadline - self._clock())
            u = self.read_range(key, since=boot_end, until=until, timeout_s=remaining, max_lines=max_lines,
                                expect_panic=expect_panic, known=known)
        out = self._verify_result(r, w, u, window_s, sessions)
        if loop_at_boot:
            out["boot_loop"] = True
        return out

    def _settle(self, key: str, since: str, window_s: float, max_lines: Optional[int], expect_panic: bool,
                known) -> dict:
        """Ventana de asentamiento de --verify: falla con otro reinicio, un panic
        o un boot_loop. El reinicio se busca por su línea `rst:` (until=boot),
        no por el evento: durante un boot loop SerialWatch no registra los boot
        sueltos."""
        w = self.read_range(key, since=since, until="boot", for_s=window_s, max_lines=max_lines,
                            expect_panic=expect_panic, fail_on=("panic", "boot_loop"), known=known)
        if w.get("crash") is None and w.get("until_found"):
            w.update(ok=False, error="crashed", reason="crash",
                     message="la placa se reinició en la ventana de asentamiento",
                     crash={"type": "boot", "cursor": w.get("match_cursor"), "detail": {"line": w.get("match")}})
        elif w.get("error") == "timeout" and w.get("reason") == "for":      # la ventana pasó sin reinicio
            w = {k: v for k, v in w.items() if k not in ("error", "message")}
            w["ok"] = True
        return w

    def _verify_result(self, boot: dict, window: Optional[dict], until: Optional[dict], window_s: float,
                       sessions: list) -> dict:
        failed = next((x for x in (boot, window, until) if x is not None and x.get("error")), None)
        later = until if until is not None and window is not None and _cursor_lt(window.get("end"),
                                                                                until.get("end")) else window
        if later is None:
            later = until
        lines = list(boot.get("lines") or []) + list((later or {}).get("lines") or [])
        evs = list(boot.get("events") or []) + list((later or {}).get("events") or [])
        out = {
            "ok": failed is None,
            "boot": boot.get("match") if boot.get("until_found") else None,
            "boot_cursor": boot.get("end") if boot.get("until_found") else None,
            "window_s": window_s,
            "new_session": sessions[-1] if sessions else None,
            "lines": lines, "events": evs,
            "end": (later or boot).get("end"),
            "reason": (failed or later or boot).get("reason"),
            "match": until.get("match") if until is not None else None,
        }
        out = {k: v for k, v in out.items() if v not in (None, []) or k in ("ok", "boot")}
        crash = next((x.get("crash") for x in (boot, window, until) if x is not None and x.get("crash")), None)
        if crash is not None:
            out["crash"] = crash
        if failed is not None:
            out["error"], out["message"] = failed["error"], failed.get("message")
        return out

    def flash(self, board: Board, build_dir: pathlib.Path, chip: str = "auto", baud: int = 921600,
              encrypt: bool = True, erase: bool = False, on_line: Optional[Callable[[str], None]] = None) -> dict:
        """Flash por el protocolo TCP. Devuelve la respuesta compacta (con el
        `cursor` del evento flash); los errores levantan EspbenchError."""
        creds = self.config.require_creds("flash")
        if not board.live or not board.port_tcp:
            raise EspbenchError("not_found", f"la placa '{board.name}' no está conectada")
        if self.holds_reservation(board) and not (board.lock_user == self.config.me and board.lock_expires):
            self._forget_reservation(board)
            why = "venció o la soltaron" if not board.lock_user else f"la tiene '{board.lock_user}'"
            raise EspbenchError("reservation_lost", f"la reserva de '{board.label}' ya no es tuya ({why}) — "
                                                    f"reserva local olvidada: `espbench reserve {board.label}` "
                                                    "para volver a tomarla")
        build_dir = pathlib.Path(build_dir)
        artifact = collect_artifact(build_dir, include_elf=True, log=self.log)
        warnings = []
        model = hw_model_from_build(build_dir)
        if model and board.hw_model and model != board.hw_model:
            warnings.append(f"hw_model distinto: artifact={model} placa={board.hw_model}")
        try:
            remote = {"name": board.label, "host": self.config.hostname, "port": board.port_tcp,
                      "token": self.config.token, **creds}
            if self.config.authenticated:
                remote.update(user=self.config.user, key=self.config.key, agent=self.config.agent or None,
                              session=self.config.session or None)
            elif self.config.tailscale_mode:
                remote.update(tailscale=True, agent=self.config.agent or None, session=self.config.session or None)
            resp = flash_one(remote, artifact, sha256_file(artifact), artifact.stat().st_size,
                             time.strftime("job_%Y%m%d_%H%M%S"), chip, baud, encrypt, erase,
                             on_status=self.log, on_line=on_line)
        finally:
            shutil.rmtree(artifact.parent, ignore_errors=True)
        out = {k: resp.get(k) for k in ("job_id", "status", "cursor", "erase_rc", "write_rc", "missing_app",
                                        "error_hint") if resp.get(k) is not None}
        if warnings:
            out["warnings"] = warnings
        if resp.get("ok"):
            return {"ok": True, **out}
        out["log_tail"] = [l for l in resp.get("logs") or [] if l.strip()][-20:]
        if resp.get("network"):
            raise EspbenchError("network", f"flash: sin conexión con {remote['host']}:{remote['port']}: "
                                           f"{resp.get('error')}", data=out)
        code = resp.get("code") or resp.get("error")
        error = _FLASH_ERRORS.get(code, "flash_failed")
        message = resp.get("message") or resp.get("error_hint") or str(resp.get("error") or "flash fallido")
        raise EspbenchError(error, message, data=out)


_RANGE_MESSAGES = {
    "timeout": "no apareció el until antes del timeout",
    "crashed": "la placa crasheó (panic / boot loop) en el rango",
    "session_ended": "la placa se desconectó o el proceso se relanzó durante la espera",
}


def _loop_at_boot(r: dict) -> bool:
    """¿El crash de esta espera de `boot` es el boot_loop que empieza en el
    mismo boot que se encontró? (mismo cursor: la línea `rst:`)."""
    crash = r.get("crash") or {}
    return (r.get("error") == "crashed" and crash.get("type") == "boot_loop" and bool(r.get("until_found"))
            and crash.get("cursor") is not None and crash.get("cursor") == r.get("match_cursor"))


def _single(r: dict, max_lines: Optional[int]) -> _Range:
    acc = _Range(max(max_lines or DEFAULT_MAX_LINES, len(r.get("lines") or [])))
    acc.add(r)
    return acc


def _http_error(e: urllib.error.HTTPError) -> EspbenchError:
    try:
        body = json.loads(e.read() or b"null")
    except (ValueError, OSError):
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict) and detail.get("error"):
        return EspbenchError(str(detail["error"]), str(detail.get("message") or detail["error"]), e.code)
    message = detail if isinstance(detail, str) else f"HTTP {e.code}"
    if not isinstance(detail, (str, dict)) and detail is not None:
        message = json.dumps(detail)[:300]
    return EspbenchError(_HTTP_ERRORS.get(e.code, "unexpected"), message, e.code)

