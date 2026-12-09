"""
people.py — las personas en bench-master (docs/specs/bench-v3.md §10, D15): quién es cada uno por Tailscale, pedir
acceso y aprobarlo, y el master como dueño de users.json (lo reparte a los benches).

- **Quién es** (`who`): la persona de Tailscale (tsid: headers de `tailscale serve` si el pedido viene del propio
  nodo, whois si viene de otra IP de la tailnet) buscada en el `tailscale: [logins]` de users.json. Un Bearer
  `usuario:clave` vale solo para una cuenta de sistema (master, archiver, scheduler); el de una persona no
  (2026-12-09: solo Tailscale).
- **Pedir acceso**: una persona de Tailscale sin usuario pide uno (`request_access`: usuario propuesto, por defecto la
  parte local del login). Pendientes en `access_requests.json`, al lado del users.json del master. Un admin aprueba
  (con rol) o rechaza; al aprobar, el usuario entra al users.json con su login de Tailscale y sin clave.
- **Dueño de users.json** (§7.3): la copia del master es la canónica. Cada cambio sube `version` y se reparte a
  todos los benches online (`PUT /api/users` con la credencial de rol `master`); cada 10 min `reconcile` empuja a los
  que tengan una versión menor. Un bench con un users.json que no conoce al usuario `master` (los v12 de antes de
  D15) lo adopta solo: el push llega desde el equipo del master, que tiene `tag:benchmaster` (auth.adopt_by_master
  del bench). Sin el tag, o un bench anterior a 0.64.0, el paso único es importarlo a mano
  (`espbench-admin users import`).
- `ensure`: al arrancar, el users.json del master tiene a su propio usuario (`benchmaster`, rol master, con el hash
  de la clave de `--users-key-file`) y, si se pidió (`--admin LOGIN`), un admin por ese login de Tailscale.
"""
import asyncio
import datetime as dt
import json
import os
import pathlib
import secrets
import sys
import tempfile
import threading
import time
from typing import Callable, Dict, List, Optional

import common

REQUESTS_FILE = "access_requests.json"
RECONCILE_S = 600.0
REJECTED_KEEP_S = 24 * 3600


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t).astimezone().replace(microsecond=0).isoformat()


class AccessError(Exception):
    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message


def parse_auth(authorization: Optional[str]):
    """"Bearer usuario:clave" → (usuario, clave), o (None, None)."""
    if not isinstance(authorization, str):
        return None, None
    scheme, _, value = authorization.strip().partition(" ")
    name, sep, key = value.strip().partition(":")
    return (name, key) if scheme.lower() == "bearer" and sep else (None, None)


class People:
    def __init__(self, users, cache, http=None, master_auth: Optional[str] = None, tailscale=None,
                 now: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda m: print(f"[people] {m}", file=sys.stderr)):
        from server import tsid
        self.users = users                      # MasterUsers (la copia canónica)
        self.cache = cache
        self.http = http
        self.master_auth = master_auth
        self.tailscale = tailscale if tailscale is not None else tsid.DISABLED
        self.now = now
        self.log = log
        self._lock = threading.Lock()
        self.sync: Dict[str, dict] = {}         # bench → {version, ok, error, at}
        self._last_reconcile = 0.0
        self.listeners: List[Callable[[dict], None]] = []

    # ----- quién es -----

    def person(self, headers, peer: Optional[str]):
        return self.tailscale.identify(peer, headers)

    def who(self, headers, peer: Optional[str]) -> Optional[dict]:
        """{user, role, agent, via: key|tailscale, person} o None. headers: nombres en minúsculas. `key` es solo una
        cuenta de sistema: un Bearer de persona da None (MasterUsers.verify)."""
        authz = headers.get("authorization")
        agent = (headers.get("x-espbench-agent") or "").strip() or None
        if authz:
            w = self.users.verify(authz)
            return dict(w, agent=agent, via="key", person=None) if w else None
        p = self.person(headers, peer)
        doc = self.users.load()
        name = common.user_by_tailscale(doc, p.login) if p and doc else None
        entry = (doc or {}).get("users", {}).get(name) if name else None
        if entry is None or entry.get("disabled"):
            return None
        return {"user": name, "role": entry["role"], "agent": agent, "via": "tailscale", "person": p}

    # ----- users.json canónico -----

    def _doc(self) -> dict:
        doc = self.users.load()
        return doc if doc is not None and doc.get("version", -1) >= 0 else common.empty_users_doc()

    def change(self, op: str, name: str, by: Optional[str], **kw):
        """Un cambio sobre la copia del master (version+1, se guarda). Devuelve (doc, clave nueva o None). Repartir
        es aparte (`push_all`)."""
        with self._lock:
            try:
                doc, key = common.users_change(self._doc(), op, name, by=by, now=_iso(self.now()), **kw)
            except common.UsersError as e:
                raise AccessError(400, "bad_request", str(e))
            self.users.replace(doc)
        return doc, key

    _UNSET = object()

    def profile(self, name: str, by: Optional[str], display=_UNSET, avatar=_UNSET):
        """Nombre para mostrar y avatar de un usuario (profile.py, ya validados; None los saca). Sube `version` solo
        si algo cambió. Devuelve (doc, cambió). Repartir es aparte (`push_all`)."""
        with self._lock:
            doc = self._doc()
            cur = doc["users"].get(name)
            if cur is None:
                raise AccessError(404, "not_found", f"no existe el usuario {name}")
            entry = dict(cur)
            for key, val in (("name", display), ("avatar", avatar)):
                if val is self._UNSET:
                    continue
                if val:
                    entry[key] = val
                else:
                    entry.pop(key, None)
            if entry == cur:
                return doc, False
            new = dict(doc, users=dict(doc["users"], **{name: entry}), version=doc["version"] + 1,
                       updated=_iso(self.now()), updated_by=by)
            try:
                new = common.validate_users_doc(new)
            except common.UsersError as e:
                raise AccessError(400, "bad_request", str(e))
            self.users.replace(new)
        return new, True

    def ensure(self, admin_login: Optional[str] = None) -> Optional[dict]:
        """Al arrancar: el usuario del propio master (rol master, la clave de su credencial) y, con `admin_login`,
        un admin con ese login de Tailscale (si nadie lo tiene). Devuelve el doc si cambió."""
        name, key = parse_auth(self.master_auth)
        changed = None
        with self._lock:
            doc = self._doc()
            users = dict(doc["users"])
            if name and key and common.valid_user_name(name):
                want = {"role": "master", "key_sha256": common.hash_user_key(key)}
                cur = users.get(name) or {}
                if cur.get("role") != "master" or cur.get("key_sha256") != want["key_sha256"]:
                    users[name] = dict(cur, **want, name=cur.get("name") or "bench-master")
                    changed = True
            if admin_login and common.valid_tailscale_login(admin_login) and \
                    not common.user_by_tailscale(doc, admin_login):
                user = common.suggest_user_name(admin_login, set(users)) or "admin"
                users[user] = {"role": "admin", "tailscale": [admin_login.lower()]}
                changed = True
            if changed:
                new = dict(doc, users=users, version=doc["version"] + 1, updated=_iso(self.now()),
                           updated_by="bench-master")
                try:
                    changed = self.users.replace(common.validate_users_doc(new))
                except (ValueError, common.UsersError) as e:
                    self.log(f"no pude preparar users.json: {e}")
                    changed = None
        return changed

    # ----- pedir acceso -----

    def _req_path(self) -> Optional[pathlib.Path]:
        return self.users.path.parent / REQUESTS_FILE if self.users.path else None

    def requests(self) -> List[dict]:
        p = self._req_path()
        try:
            data = json.loads(p.read_text()) if p else []
        except (OSError, ValueError):
            data = []
        now = self.now()
        return [r for r in data if isinstance(r, dict)
                and (r.get("state") != "rejected" or now - r.get("decided_at", now) < REJECTED_KEEP_S)]

    def _save_requests(self, reqs: List[dict]) -> None:
        p = self._req_path()
        if p is None:
            raise AccessError(409, "unsupported", "este master corre sin --users-file: no guarda usuarios")
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".access.", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(reqs, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    def request_for(self, login: str) -> Optional[dict]:
        return next((r for r in self.requests() if r.get("login") == login), None)

    def request_access(self, person, user: Optional[str] = None, note: Optional[str] = None) -> dict:
        if person is None:
            raise AccessError(400, "no_tailscale", "pedir acceso necesita tu identidad de Tailscale: entrá al master "
                                                   "por Tailscale (no por la red local)")
        doc = self._doc()
        mine = common.user_by_tailscale(doc, person.login)
        if mine:
            raise AccessError(409, "has_user", f"ya tenés usuario: {mine}")
        taken = set(doc["users"])
        user = (user or "").strip().lower() or common.suggest_user_name(person.login, taken)
        if not user or not common.valid_user_name(user):
            raise AccessError(400, "bad_request", "usuario inválido: a-z, 0-9 y '-', 2 a 32, empieza con letra")
        if user in taken:
            raise AccessError(409, "user_taken", f"el usuario {user} ya existe; probá "
                                                 f"{common.suggest_user_name(person.login, taken | {user})}")
        with self._lock:
            reqs = [r for r in self.requests() if r.get("login") != person.login]
            r = {"id": secrets.token_hex(6), "login": person.login, "name": person.name, "node": person.node,
                 "user": user, "note": (note or "")[:200] or None, "state": "pending", "created": self.now()}
            reqs.append(r)
            self._save_requests(reqs)
        self._emit({"type": "access_request", "request": r})
        return r

    def _decide(self, rid: str, fn) -> dict:
        with self._lock:
            reqs = self.requests()
            r = next((x for x in reqs if x.get("id") == rid), None)
            if r is None or r.get("state") != "pending":
                raise AccessError(404, "not_found", f"no hay un pedido pendiente {rid}")
            out = fn(r, reqs)
            self._save_requests(reqs)
        return out

    def approve(self, rid: str, role: str = "user", by: Optional[str] = None, user: Optional[str] = None) -> dict:
        if role not in common.USER_ROLES or role == "master":
            raise AccessError(400, "bad_request", f"rol inválido: {role}")

        def go(r, reqs):
            name = (user or r["user"]).strip().lower()
            try:
                doc, _ = common.users_change(self._doc(), "add", name, role, by=by, now=_iso(self.now()),
                                             display=r.get("name"), tailscale=[r["login"]], with_key=False)
            except common.UsersError as e:
                raise AccessError(409, "user_taken" if "ya existe" in str(e) else "bad_request", str(e))
            self.users.replace(doc)
            reqs.remove(r)
            return {"user": name, "role": role, "login": r["login"], "version": doc["version"]}
        return self._decide(rid, go)

    def reject(self, rid: str, by: Optional[str] = None) -> dict:
        def go(r, reqs):
            r.update(state="rejected", decided_by=by, decided_at=self.now())
            return r
        return self._decide(rid, go)

    def _emit(self, ev: dict) -> None:
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:
                pass

    # ----- repartir users.json a los benches (§7.3) -----

    async def push_one(self, st, doc: dict) -> dict:
        name, url = st.bench.name, st.bench.url
        res = {"version": doc["version"], "at": _iso(self.now())}
        if not self.master_auth or self.http is None:
            res.update(ok=False, error="sin credencial de master (--users-key-file)")
        else:
            try:
                r = await self.http.put(f"{url}/api/users", json=doc, headers={"Authorization": self.master_auth})
                if r.status_code == 200:
                    res.update(ok=True)
                else:
                    try:
                        detail = r.json().get("detail") or {}
                    except ValueError:
                        detail = {}
                    err = detail.get("error") if isinstance(detail, dict) else None
                    msg = detail.get("message") if isinstance(detail, dict) else str(detail)
                    if r.status_code == 404:
                        err, msg = "old_bench", "bench sin usuarios (versión vieja): actualizalo"
                    elif r.status_code in (401, 403):
                        msg = ("el bench no conoce al usuario master y no adoptó el users.json del master: "
                               "el equipo del master necesita tag:benchmaster (docs/security.md) y el bench "
                               "0.64.0 o posterior; si no, importale el users.json una vez "
                               "(espbench-admin users import)")
                    elif r.status_code == 400:
                        msg = f"el bench no entiende este users.json (anterior a D15: actualizalo): {msg}"
                    res.update(ok=False, error=err or f"HTTP {r.status_code}", message=msg,
                               bench_version=(st.bench.users or {}).get("version"))
            except Exception as e:
                res.update(ok=False, error="network", message=str(e))
        self.sync[name] = res
        return res

    async def push_all(self) -> Dict[str, dict]:
        doc = self.users.load()
        if doc is None or doc.get("version", -1) < 0:
            return {}
        states = [st for st in self.cache.states() if st.online and not st.bench.legacy]
        results = await asyncio.gather(*(self.push_one(st, doc) for st in states))
        out = {st.bench.name: r for st, r in zip(states, results)}
        # Un bench con una versión igual o mayor (su users.json viejo, v12): la copia del master manda. Se sube la
        # versión por encima y se reparte otra vez (una sola vez por vuelta).
        ahead = [r.get("bench_version") for r in out.values()
                 if r.get("error") == "stale_version" and isinstance(r.get("bench_version"), int)]
        if ahead and max(ahead) >= doc["version"]:
            with self._lock:
                cur = self._doc()
                bumped = dict(cur, version=max(ahead) + 1, updated=_iso(self.now()), updated_by="bench-master")
                self.users.replace(common.validate_users_doc(bumped))
            self.log(f"users.json: algún bench tenía la v{max(ahead)}; el master pasa a v{max(ahead) + 1}")
            return await self.push_all()
        return out

    async def reconcile(self, force: bool = False) -> Dict[str, dict]:
        """Cada RECONCILE_S (lo llama el poll del master): a los benches online con una versión menor que la del
        master (o sin users.json), el users.json del master."""
        now = self.now()
        if not force and now - self._last_reconcile < RECONCILE_S:
            return {}
        self._last_reconcile = now
        doc = self.users.load()
        if doc is None or doc.get("version", -1) < 0:
            return {}
        behind = [st for st in self.cache.states() if st.online and not st.bench.legacy
                  and (st.bench.users or {}).get("version", -1) < doc["version"]]
        if not behind:
            return {}
        results = await asyncio.gather(*(self.push_one(st, doc) for st in behind))
        return {st.bench.name: r for st, r in zip(behind, results)}

    def sync_view(self) -> List[dict]:
        doc = self.users.load() or {}
        out = []
        for st in self.cache.states():
            v = (st.bench.users or {}).get("version")
            s = self.sync.get(st.bench.name) or {}
            out.append({"bench": st.bench.name, "online": st.online, "version": v,
                        "in_sync": v is not None and v >= doc.get("version", 0),
                        "last_push": s.get("at"), "ok": s.get("ok"), "error": s.get("error"),
                        "message": s.get("message")})
        return out
