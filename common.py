import hashlib, json, pathlib, re, secrets, struct
from typing import Optional

SHA256_READ_CHUNK = 1024 * 1024

def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(SHA256_READ_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()

def send_msg(sock, obj: dict):
    payload = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack(">I", len(payload)) + payload)

def recv_msg(sock) -> dict:
    raw = _recv_exact(sock, 4)
    n = struct.unpack(">I", raw)[0]
    return json.loads(_recv_exact(sock, n).decode("utf-8"))

def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("socket closed prematurely")
        buf += chunk
    return buf

def mac_to_sn_sfy(mac_str: str) -> str:
    """MAC address → Sensify SN (reversed bytes as decimal integer string)."""
    mac_str = mac_str.replace(":", "").replace("-", "").upper()
    if len(mac_str) != 12:
        raise ValueError("MAC debe tener 12 caracteres hex.")
    bytes_reversed = [mac_str[i:i+2] for i in range(0, 12, 2)][::-1]
    return str(int("".join(bytes_reversed), 16))

def sn_sfy_to_mac(sn_str: str, with_colons: bool = True) -> str:
    """Sensify SN → MAC address."""
    hex_str = f"{int(sn_str):012X}"
    bytes_original = [hex_str[i:i+2] for i in range(0, 12, 2)][::-1]
    return ":".join(bytes_original) if with_colons else "".join(bytes_original)

def hw_model_from_project_name(project_name: str) -> str:
    """'NVC3-55_0' → 'NVC3'  (split on last '-', take model part)."""
    idx = project_name.rfind("-")
    return project_name[:idx] if idx >= 0 else project_name


# ---------- users.json (docs/specs/bench-v3.md §4.1): lo comparten el server, el CLI y bench-master ----------

# master (D15): bench-master. Lee como archiver, reemplaza users.json (PUT /api/users, es el dueño) y habla por una
# persona (X-Espbench-On-Behalf). No es admin de placas.
USER_ROLES = ("user", "admin", "archiver", "scheduler", "master")
# Cuentas de sistema: bench-master y sus partes (archivo, cola). Corren en nodos con tag, que Tailscale no identifica
# como persona: son las únicas con clave (`Bearer usuario:clave`). Las personas (user, admin) entran solo por Tailscale
# (2026-12-09: "eliminar autenticacion con pass, solo debe ser con tailscale").
SYSTEM_ROLES = ("archiver", "scheduler", "master")
USERS_MODES = ("optional", "required")
USER_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")
AGENT_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,47}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
AVATAR_COLORS = 8
# Login de Tailscale (UserProfile.LoginName): "alejo@sensify.com", "alejogm@github".
TAILSCALE_LOGIN_RE = re.compile(r"[^\s@/:]{1,64}@[^\s@/:]{1,64}")


class UsersError(ValueError):
    """users.json o un cambio inválido (nombre, rol, formato)."""


def valid_user_name(name) -> bool:
    return isinstance(name, str) and bool(USER_RE.fullmatch(name))


def valid_agent_name(name) -> bool:
    return isinstance(name, str) and bool(AGENT_RE.fullmatch(name))


def new_user_key() -> str:
    """192 bits aleatorios (D1): sin KDF, no hay diccionario que probar."""
    return secrets.token_urlsafe(24)


def hash_user_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def principal_owner(principal: str) -> str:
    """`alejo/ota` → `alejo`; `alejo` → `alejo`."""
    return principal.split("/", 1)[0]


def empty_users_doc(mode: str = "optional") -> dict:
    return {"version": 0, "mode": mode, "updated": None, "updated_by": None, "users": {}}


def validate_users_doc(doc) -> dict:
    """El documento entero (PUT /api/users, archivo leído): devuelve una copia limpia o UsersError."""
    if not isinstance(doc, dict):
        raise UsersError("users.json tiene que ser un objeto")
    version = doc.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise UsersError("version tiene que ser un entero >= 0")
    mode = doc.get("mode", "optional")
    if mode not in USERS_MODES:
        raise UsersError(f"mode tiene que ser {' o '.join(USERS_MODES)}")
    users = doc.get("users")
    if not isinstance(users, dict):
        raise UsersError("users tiene que ser un objeto {nombre: {...}}")
    out = {}
    seen_logins = {}
    for name, u in users.items():
        if not valid_user_name(name):
            raise UsersError(f"nombre de usuario inválido: {name!r} (a-z, 0-9 y '-', 2 a 32, empieza con letra)")
        if not isinstance(u, dict):
            raise UsersError(f"{name}: tiene que ser un objeto")
        sha = u.get("key_sha256")
        if sha is not None and (not isinstance(sha, str) or not _SHA_RE.fullmatch(sha)):
            raise UsersError(f"{name}: key_sha256 tiene que ser el sha256 en hex (64 caracteres)")
        role = u.get("role", "user")
        if role not in USER_ROLES:
            raise UsersError(f"{name}: rol inválido {role!r} ({', '.join(USER_ROLES)})")
        if role not in SYSTEM_ROLES:
            sha = None              # una persona no tiene clave: la de un archivo de antes se lee y se descarta
        logins = _clean_logins(name, u.get("tailscale"))
        for login in logins:
            if login in seen_logins:
                raise UsersError(f"{name}: el login de Tailscale {login} ya es de {seen_logins[login]}")
            seen_logins[login] = name
        entry = {"role": role}
        if sha is not None:
            entry["key_sha256"] = sha
        if logins:
            entry["tailscale"] = logins
        if u.get("name") is not None:
            if not isinstance(u["name"], str) or len(u["name"]) > 60:
                raise UsersError(f"{name}: name tiene que ser texto de hasta 60 caracteres")
            entry["name"] = u["name"]
        if u.get("avatar") is not None:
            entry["avatar"] = _clean_avatar(name, u["avatar"])
        if u.get("disabled"):
            entry["disabled"] = True
        out[name] = entry
    clean = {"version": version, "mode": mode, "updated": doc.get("updated"), "updated_by": doc.get("updated_by"),
             "users": out}
    return clean


def valid_tailscale_login(login) -> bool:
    return isinstance(login, str) and bool(TAILSCALE_LOGIN_RE.fullmatch(login))


def _clean_logins(name: str, logins) -> list:
    """`tailscale`: las cuentas de Tailscale que son esta persona (D15). En minúsculas, sin repetir."""
    if logins is None:
        return []
    if not isinstance(logins, list):
        raise UsersError(f"{name}: tailscale tiene que ser una lista de logins")
    out = []
    for login in logins:
        if not valid_tailscale_login(login):
            raise UsersError(f"{name}: login de Tailscale inválido: {login!r} (usuario@dominio)")
        login = login.lower()
        if login not in out:
            out.append(login)
    return out


def user_by_tailscale(doc: dict, login) -> Optional[str]:
    """El usuario cuyo `tailscale` incluye ese login (None si ninguno)."""
    if not doc or not isinstance(login, str):
        return None
    login = login.lower()
    for name, u in doc["users"].items():
        if login in (u.get("tailscale") or ()):
            return name
    return None


def suggest_user_name(login: str, taken=()) -> Optional[str]:
    """Usuario propuesto para un login de Tailscale: la parte local, a-z/0-9/'-' (alejo.gm@x → alejo-gm). Si está
    tomado, con un número al final. None si no queda nada usable."""
    local = (login or "").split("@", 1)[0].lower()
    base = re.sub(r"[^a-z0-9]+", "-", local).strip("-")
    base = re.sub(r"^[^a-z]+", "", base)[:28].strip("-")
    if len(base) < 2:
        return None
    if base not in taken:
        return base
    for i in range(2, 100):
        cand = f"{base[:28]}{i}"
        if cand not in taken:
            return cand
    return None


def _clean_avatar(name: str, av) -> dict:
    if not isinstance(av, dict):
        raise UsersError(f"{name}: avatar tiene que ser {{icon, color}}")
    out = {}
    if av.get("icon") is not None:
        if not isinstance(av["icon"], str) or not re.fullmatch(r"[a-z0-9-]{1,40}", av["icon"]):
            raise UsersError(f"{name}: avatar.icon inválido (un ícono de Tabler: a-z, 0-9, '-')")
        out["icon"] = av["icon"]
    if av.get("color") is not None:
        c = av["color"]
        if not isinstance(c, int) or isinstance(c, bool) or not 0 <= c < AVATAR_COLORS:
            raise UsersError(f"{name}: avatar.color tiene que ser un entero de 0 a {AVATAR_COLORS - 1}")
        out["color"] = c
    return out


def users_public(doc: dict) -> dict:
    """Sin hashes: lo que devuelve GET /api/users."""
    return {"version": doc["version"], "mode": doc["mode"], "updated": doc.get("updated"),
            "updated_by": doc.get("updated_by"),
            "users": {n: {k: v for k, v in u.items() if k != "key_sha256"} for n, u in doc["users"].items()}}


def users_change(doc: dict, op: str, name: str, role=None, by=None, now=None, display=None,
                 tailscale=None, with_key=None) -> "tuple":
    """add | reset | rm | role | mode | disable | enable | tailscale sobre una copia del documento; sube `version`.
    Devuelve (doc nuevo, clave nueva o None). `mode`: `name` es el modo. `now`: texto ISO (lo pone quien llama).
    `tailscale`: logins de Tailscale (add, o `tailscale` que los reemplaza). Solo una cuenta de sistema
    (SYSTEM_ROLES) tiene clave: `add` se la genera y `reset` la rota; una persona entra solo por Tailscale.
    `with_key` queda por compatibilidad y no cambia nada."""
    doc = validate_users_doc(doc)
    users = doc["users"]
    key = None
    if op == "mode":
        if name not in USERS_MODES:
            raise UsersError(f"mode tiene que ser {' o '.join(USERS_MODES)}")
        doc["mode"] = name
    else:
        if not valid_user_name(name):
            raise UsersError(f"nombre de usuario inválido: {name!r} (a-z, 0-9 y '-', 2 a 32, empieza con letra)")
        if op == "add":
            if name in users:
                raise UsersError(f"ya existe el usuario {name} (para otra clave: reset)")
            role = role or "user"
            if role not in USER_ROLES:
                raise UsersError(f"rol inválido {role!r} ({', '.join(USER_ROLES)})")
            users[name] = {"role": role}
            if role in SYSTEM_ROLES:
                key = new_user_key()
                users[name]["key_sha256"] = hash_user_key(key)
            if tailscale:
                users[name]["tailscale"] = list(tailscale)
            if display:
                users[name]["name"] = str(display)[:60]
        elif name not in users:
            raise UsersError(f"no existe el usuario {name}")
        elif op == "reset":
            if users[name].get("role", "user") not in SYSTEM_ROLES:
                raise UsersError(f"{name} es una persona: entra por Tailscale y no tiene clave (solo las cuentas de "
                                 f"sistema, {', '.join(SYSTEM_ROLES)}, tienen)")
            key = new_user_key()
            users[name]["key_sha256"] = hash_user_key(key)
            users[name].pop("disabled", None)
        elif op == "rm":
            del users[name]
        elif op == "role":
            if role not in USER_ROLES:
                raise UsersError(f"rol inválido {role!r} ({', '.join(USER_ROLES)})")
            users[name]["role"] = role
            if role not in SYSTEM_ROLES:
                users[name].pop("key_sha256", None)
        elif op == "tailscale":
            users[name]["tailscale"] = list(tailscale or [])
            if not users[name]["tailscale"]:
                del users[name]["tailscale"]
        elif op in ("disable", "enable"):
            if op == "disable":
                users[name]["disabled"] = True
            else:
                users[name].pop("disabled", None)
        else:
            raise UsersError(f"operación desconocida: {op}")
    doc["version"] += 1
    doc["updated"] = now
    doc["updated_by"] = by
    return validate_users_doc(doc), key
