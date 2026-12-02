import hashlib, json, pathlib, re, secrets, struct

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

USER_ROLES = ("user", "admin", "archiver", "scheduler")
USERS_MODES = ("optional", "required")
USER_RE = re.compile(r"[a-z][a-z0-9-]{1,31}")
AGENT_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,47}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
AVATAR_COLORS = 8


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
    for name, u in users.items():
        if not valid_user_name(name):
            raise UsersError(f"nombre de usuario inválido: {name!r} (a-z, 0-9 y '-', 2 a 32, empieza con letra)")
        if not isinstance(u, dict):
            raise UsersError(f"{name}: tiene que ser un objeto")
        sha = u.get("key_sha256")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise UsersError(f"{name}: key_sha256 tiene que ser el sha256 en hex (64 caracteres)")
        role = u.get("role", "user")
        if role not in USER_ROLES:
            raise UsersError(f"{name}: rol inválido {role!r} ({', '.join(USER_ROLES)})")
        entry = {"key_sha256": sha, "role": role}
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


def users_change(doc: dict, op: str, name: str, role=None, by=None, now=None, display=None) -> "tuple":
    """add | reset | rm | role | mode sobre una copia del documento; sube `version`. Devuelve (doc nuevo, clave
    nueva o None). `mode`: `name` es el modo. `now`: texto ISO (lo pone quien llama)."""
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
            key = new_user_key()
            users[name] = {"key_sha256": hash_user_key(key), "role": role}
            if display:
                users[name]["name"] = str(display)[:60]
        elif name not in users:
            raise UsersError(f"no existe el usuario {name}")
        elif op == "reset":
            key = new_user_key()
            users[name]["key_sha256"] = hash_user_key(key)
            users[name].pop("disabled", None)
        elif op == "rm":
            del users[name]
        elif op == "role":
            if role not in USER_ROLES:
                raise UsersError(f"rol inválido {role!r} ({', '.join(USER_ROLES)})")
            users[name]["role"] = role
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
    return doc, key
