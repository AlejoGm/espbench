"""
profile.py — el perfil de cada usuario en bench-master (docs/specs/bench-v3.md §11): avatar, nombre para mostrar,
generar su propia clave y las preferencias que lo siguen entre equipos.

- **name y avatar** van a users.json (la copia canónica del master, `People.profile`): suben la versión y se reparten
  a los benches como cualquier cambio de usuarios. Así el muñequito elegido se ve igual en el master y en el
  dashboard de respaldo de cada Pi (EB.setKnownUsers).
- **prefs** (tema, vista, rango, agrupar, avisos) NO van a users.json: son del navegador de cada uno y no le
  importan a los benches. Archivo aparte al lado del users.json del master (`user_prefs.json`, 600), por usuario.
  En el navegador, localStorage queda como cache (y como única fuente sin usuario).

Rutas (`install`):
  GET   /api/me                      el propio usuario: name, avatar, rol, logins de Tailscale, cómo entró, prefs
  PATCH /api/me                      {name?, avatar? (null = el automático), prefs? (parcial)}
  POST  /api/me/reset-key            clave nueva para el CLI y los agentes (se muestra una vez)
  PATCH /api/users/{name}/profile    un admin: name y avatar de otro
"""
import json
import os
import pathlib
import tempfile
import threading
from typing import Callable, Optional

from fastapi import HTTPException, Request

import common

# Los íconos que se pueden elegir: los del automático (EB.AVATAR_ICONS, el hash; no se cambian: cambiaría el de todos)
# y algunos más de Tabler 3.19. Copia de EB.AVATAR_CHOICES (espbench.js): tests/test_master_profile.py compara.
AVATAR_CHOICES = (
    "cat", "dog", "fish", "butterfly", "pig", "deer", "spider", "bug", "ghost", "alien", "rocket", "planet", "flame",
    "cactus", "mushroom", "feather", "snowflake", "anchor", "crown", "cherry", "pizza", "coffee",
    "paw", "bone", "horse", "carrot", "apple", "lemon", "ice-cream", "leaf", "plant", "sun", "moon", "star", "heart",
    "rainbow", "mountain", "music", "bike", "plane", "sailboat", "ufo", "atom", "diamond", "umbrella", "campfire",
    "snowman", "chess-knight", "puzzle", "dice",
)
AVATAR_COLORS = common.AVATAR_COLORS
NAME_MAX = 60

PREFS_FILE = "user_prefs.json"
THEMES = ("", "light", "dark")                          # "" = el del sistema
VIEWS = ("cards", "table", "heat")
RANGES = (24, 168)
GROUPS = ("", "bench", "location", "estado", "uso", "chip", "conectividad")
NOTIFY_KEYS = ("panic", "boot_loop", "tests", "silent", "down", "mine")
DEFAULTS = {"theme": "", "view": "cards", "range": 24, "group": "",
            "notify": {"on": False, "panic": True, "boot_loop": True, "tests": True, "silent": True, "down": True,
                       "mine": False}}


class ProfileError(ValueError):
    pass


def clean_avatar(av) -> Optional[dict]:
    """{icon, color} de la lista permitida, o None (volver al automático)."""
    if av is None:
        return None
    if not isinstance(av, dict):
        raise ProfileError("avatar tiene que ser {icon, color} o null")
    icon, color = av.get("icon"), av.get("color")
    if icon not in AVATAR_CHOICES:
        raise ProfileError(f"avatar.icon: {icon!r} no es uno de los íconos permitidos")
    if not isinstance(color, int) or isinstance(color, bool) or not 0 <= color < AVATAR_COLORS:
        raise ProfileError(f"avatar.color tiene que ser un entero de 0 a {AVATAR_COLORS - 1}")
    return {"icon": icon, "color": color}


def clean_name(name) -> Optional[str]:
    """El nombre para mostrar; "" o null lo saca."""
    if name is None:
        return None
    if not isinstance(name, str):
        raise ProfileError("name tiene que ser texto")
    name = " ".join(name.split())
    if len(name) > NAME_MAX:
        raise ProfileError(f"name: hasta {NAME_MAX} caracteres")
    return name or None


def merge_prefs(base: dict, patch) -> dict:
    """`patch` (parcial) validado sobre `base`. ProfileError con el campo que no vale."""
    if not isinstance(patch, dict):
        raise ProfileError("prefs tiene que ser un objeto")
    out = json.loads(json.dumps(base))
    allowed = {"theme": THEMES, "view": VIEWS, "range": RANGES, "group": GROUPS}
    for k, v in patch.items():
        if k in allowed:
            if v not in allowed[k] or isinstance(v, bool):
                raise ProfileError(f"prefs.{k}: {v!r} no vale ({', '.join(map(repr, allowed[k]))})")
            out[k] = v
        elif k == "notify":
            if not isinstance(v, dict):
                raise ProfileError("prefs.notify tiene que ser un objeto")
            for nk, nv in v.items():
                if nk not in ("on",) + NOTIFY_KEYS or not isinstance(nv, bool):
                    raise ProfileError(f"prefs.notify.{nk}: tiene que ser true o false")
                out["notify"][nk] = nv
        else:
            raise ProfileError(f"prefs.{k}: no existe")
    return out


def with_defaults(stored) -> dict:
    """Lo guardado sobre los defaults; lo que no valga (un archivo viejo o tocado a mano) queda en el default."""
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in (stored or {}).items():
        try:
            out = merge_prefs(out, {k: v})
        except ProfileError:
            if k == "notify" and isinstance(v, dict):
                for nk, nv in v.items():
                    try:
                        out = merge_prefs(out, {"notify": {nk: nv}})
                    except ProfileError:
                        pass
    return out


class PrefsStore:
    """`user_prefs.json` al lado del users.json del master: {usuario: prefs}. Sin users.json (path None), nada."""

    def __init__(self, path: Optional[pathlib.Path]):
        self.path = pathlib.Path(path) if path else None
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8")) if self.path else {}
        except (OSError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def get(self, user: str) -> dict:
        return with_defaults(self._read().get(user))

    def has(self, user: str) -> bool:
        """¿Guardó alguna vez? Si no, el navegador sube lo que tenga en localStorage (la primera vez)."""
        return user in self._read()

    def update(self, user: str, patch) -> dict:
        if self.path is None:
            raise ProfileError("este master corre sin --users-file: no guarda preferencias")
        with self._lock:
            data = self._read()
            new = merge_prefs(with_defaults(data.get(user)), patch)
            data[user] = new
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".prefs.", suffix=".tmp")
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        return new


# Roles que tienen perfil (los de sistema —master, archiver, scheduler— no son personas)
PERSON_ROLES = ("user", "admin")


def install(app, people, who: Callable, users) -> PrefsStore:
    """Las rutas del perfil. `who(request)` → {user, role, agent, via, person} o None (People.who); `users`: la copia
    del master (MasterUsers)."""
    from master.people import AccessError
    store = PrefsStore(users.path.parent / PREFS_FILE if users.path else None)
    app.state.prefs = store

    def fail(status: int, error: str, message: str):
        raise HTTPException(status_code=status, detail={"error": error, "message": message})

    async def me_or_401(request) -> dict:
        w = await who(request)
        if w is None:
            fail(401, "auth", "hace falta un usuario (Tailscale o Authorization: Bearer <usuario>:<clave>)")
        if w["role"] not in PERSON_ROLES:
            fail(403, "forbidden", f"{w['user']} es un usuario de sistema ({w['role']}): no tiene perfil")
        return w

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            fail(400, "bad_request", "el cuerpo tiene que ser un objeto JSON")
        return body

    def view(w: dict) -> dict:
        doc = users.load() or {}
        entry = (doc.get("users") or {}).get(w["user"]) or {}
        person = w.get("person")
        return {"ok": True, "user": w["user"], "role": w["role"], "agent": w.get("agent"), "via": w.get("via"),
                "name": entry.get("name"), "avatar": entry.get("avatar"),
                "tailscale": entry.get("tailscale") or [],
                "tailscale_now": person.public() if person is not None else None,
                "has_key": bool(entry.get("key_sha256")), "version": doc.get("version"),
                "prefs": store.get(w["user"]), "prefs_saved": store.has(w["user"])}

    async def set_profile(name: str, by: str, body: dict) -> dict:
        kw = {}
        try:
            if "name" in body:
                kw["display"] = clean_name(body["name"])
            if "avatar" in body:
                kw["avatar"] = clean_avatar(body["avatar"])
        except ProfileError as e:
            fail(400, "bad_request", str(e))
        if not kw:
            return {"changed": False}
        try:
            doc, changed = people.profile(name, by, **kw)
        except AccessError as e:
            fail(e.status, e.error, e.message)
        except ValueError as e:
            fail(409, "stale_version", str(e))
        out = {"changed": changed, "version": doc["version"]}
        if changed:
            out["pushed"] = await people.push_all()
        return out

    @app.get("/api/me")
    async def get_me(request: Request):
        return view(await me_or_401(request))

    @app.patch("/api/me")
    async def patch_me(request: Request):
        w = await me_or_401(request)
        body = await body_of(request)
        if "prefs" in body:
            try:
                store.update(w["user"], body["prefs"])
            except ProfileError as e:
                fail(400 if users.path else 409, "bad_request" if users.path else "unsupported", str(e))
        out = await set_profile(w["user"], w["user"], body)
        return dict(view(w), **out)

    @app.post("/api/me/reset-key")
    async def reset_my_key(request: Request):
        """Self-service: una clave nueva para el CLI y los agentes fuera de Tailscale. La anterior deja de valer.
        Desde un agente no (se quedaría sin la clave con la que habla)."""
        w = await me_or_401(request)
        if w.get("agent"):
            fail(409, "bad_request", "la clave se genera desde el navegador, no desde un agente")
        try:
            doc, key = people.change("reset", w["user"], w["user"])
        except AccessError as e:
            fail(e.status, e.error, e.message)
        return {"ok": True, "user": w["user"], "key": key, "version": doc["version"],
                "pushed": await people.push_all()}

    @app.patch("/api/users/{name}/profile")
    async def patch_user_profile(name: str, request: Request):
        """Un admin cambia el nombre y el avatar de otro (Ajustes → Usuarios). Las prefs son de cada uno: no."""
        w = await who(request)
        if w is None:
            fail(401, "auth", "hace falta un admin (Tailscale o Authorization: Bearer <usuario>:<clave>)")
        if w["role"] != "admin":
            fail(403, "forbidden", f"{w['user']} no es admin")
        body = await body_of(request)
        if "prefs" in body:
            fail(400, "bad_request", "las preferencias son de cada usuario: solo name y avatar")
        return dict({"ok": True, "user": name}, **await set_profile(name, w["user"], body))

    return store
