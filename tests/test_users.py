"""Usuarios fijos (docs/specs/bench-v3.md §4): users.json (users.py y el formato de common.py), quién es cada pedido
y qué puede (auth.identify / require: modos, roles, api_token como admin heredado), tickets del WebSocket, y los
endpoints /api/users, /api/whoami, /api/ws-ticket y el login obligatorio de mode required (middleware)."""
import asyncio
import json
import os
import pathlib
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi import HTTPException

import common
from server import api, auth, paths, users

ROOT = pathlib.Path(__file__).parent.parent


def run(coro):
    return asyncio.run(coro)


def write_users(mode="optional", **roles) -> dict:
    """users.json con esos usuarios ({nombre: rol}); devuelve {nombre: clave}."""
    doc = common.empty_users_doc(mode)
    keys = {}
    for name, role in roles.items():
        doc, keys[name] = common.users_change(doc, "add", name, role)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    return keys


def set_token(text):
    paths.api_token_file().parent.mkdir(parents=True, exist_ok=True)
    paths.api_token_file().write_text(text)


def bearer(user, key):
    return f"Bearer {user}:{key}"


def err(e):
    return e.value.status_code, e.value.detail["error"]


# ---------- formato (common.py) ----------

def test_names():
    assert common.valid_user_name("alejo") and common.valid_user_name("juan-pablo")
    for bad in ("a", "Alejo", "1abc", "al_ejo", "a" * 33, "", None, "alejo/ota"):
        assert not common.valid_user_name(bad), bad
    assert common.valid_agent_name("ota-pr123") and common.valid_agent_name("0.run_1")
    for bad in ("", "-x", "Ota", "a" * 49, "a/b", "a b"):
        assert not common.valid_agent_name(bad), bad


def test_key_is_random_and_only_its_hash_is_kept():
    doc, key = common.users_change(common.empty_users_doc(), "add", "alejo", "admin")
    assert len(key) == 32 and key not in json.dumps(doc)
    assert doc["users"]["alejo"]["key_sha256"] == common.hash_user_key(key)
    assert common.users_change(common.empty_users_doc(), "add", "alejo")[1] != key


def test_changes_bump_version_and_validate():
    doc = common.empty_users_doc()
    doc, _ = common.users_change(doc, "add", "alejo", "admin", by="root", now="t1")
    assert (doc["version"], doc["updated_by"], doc["updated"]) == (1, "root", "t1")
    old = doc["users"]["alejo"]["key_sha256"]
    doc, key = common.users_change(doc, "reset", "alejo")
    assert doc["version"] == 2 and doc["users"]["alejo"]["key_sha256"] != old and key
    doc, _ = common.users_change(doc, "role", "alejo", "user")
    doc, _ = common.users_change(doc, "disable", "alejo")
    assert doc["users"]["alejo"] == {"key_sha256": common.hash_user_key(key), "role": "user", "disabled": True}
    doc, _ = common.users_change(doc, "mode", "required")
    assert doc["mode"] == "required"
    doc, _ = common.users_change(doc, "rm", "alejo")
    assert doc["users"] == {} and doc["version"] == 6
    for op, name, role in (("add", "Mal", None), ("rm", "nadie", None), ("role", "nadie", "admin"),
                           ("mode", "abierto", None)):
        with pytest.raises(common.UsersError):
            common.users_change(doc, op, name, role)
    doc, _ = common.users_change(doc, "add", "facu")
    with pytest.raises(common.UsersError):
        common.users_change(doc, "add", "facu")
    with pytest.raises(common.UsersError):
        common.users_change(doc, "role", "facu", "root")


@pytest.mark.parametrize("bad", [
    [], {"version": -1, "users": {}}, {"version": "7", "users": {}}, {"version": 1, "mode": "x", "users": {}},
    {"version": 1, "users": {"Alejo": {"key_sha256": "0" * 64}}},
    {"version": 1, "users": {"alejo": {"key_sha256": "corta"}}},
    {"version": 1, "users": {"alejo": {"key_sha256": "0" * 64, "role": "root"}}},
    {"version": 1, "users": {"alejo": {"key_sha256": "0" * 64, "avatar": {"color": 9}}}},
    {"version": 1, "users": {"alejo": {"key_sha256": "0" * 64, "avatar": {"icon": "<x>"}}}},
])
def test_invalid_docs(bad):
    with pytest.raises(common.UsersError):
        common.validate_users_doc(bad)


def test_public_view_has_no_hashes():
    doc, _ = common.users_change(common.empty_users_doc(), "add", "alejo", "admin", display="Alejo")
    doc["users"]["alejo"]["avatar"] = {"icon": "cat", "color": 2}
    pub = common.users_public(common.validate_users_doc(doc))
    assert pub["users"] == {"alejo": {"role": "admin", "name": "Alejo", "avatar": {"icon": "cat", "color": 2}}}
    assert "key_sha256" not in json.dumps(pub)


# ---------- archivo (users.py) ----------

def test_load_without_file_and_rereads_on_change():
    assert users.load() is None and users.mode() is None
    write_users(alejo="admin")
    assert set(users.load()["users"]) == {"alejo"} and users.mode() == "optional"
    write_users("required", alejo="admin", facu="user")
    assert set(users.load()["users"]) == {"alejo", "facu"} and users.mode() == "required"


def test_broken_file_fails_closed():
    paths.users_file().parent.mkdir(parents=True)
    paths.users_file().write_text("{roto")
    with pytest.raises(users.UsersConfigError):
        users.load()
    assert users.mode() == "required"
    with pytest.raises(auth.AuthConfigError):
        auth.identify(None)


def test_verify():
    keys = write_users(alejo="user")
    doc = users.load()
    assert users.verify(doc, "alejo", keys["alejo"])["role"] == "user"
    assert users.verify(doc, "alejo", "otra") is None
    assert users.verify(doc, "nadie", keys["alejo"]) is None
    assert users.verify(doc, "alejo", None) is None


def test_replace_only_newer_version():
    write_users(alejo="admin")
    cur = users.load()
    with pytest.raises(users.StaleVersion):
        users.replace(cur)
    newer, _ = common.users_change(cur, "add", "facu")
    assert users.replace(newer)["version"] == cur["version"] + 1
    assert set(users.load()["users"]) == {"alejo", "facu"}
    with pytest.raises(common.UsersError):
        users.replace({"version": 99, "users": {"X": {}}})


def test_change_creates_the_file_in_optional():
    doc, key = users.change("add", "alejo", role="admin", by="root")
    assert doc["mode"] == "optional" and doc["version"] == 1 and key
    assert oct(paths.users_file().stat().st_mode & 0o777) == "0o644"
    assert users.verify(users.load(), "alejo", key)


def test_cli(capsys):
    """`python -m server.users` (lo llama espbench-admin users): la clave se imprime una vez, list sin hashes."""
    env = dict(os.environ, PYTHONPATH=f"{ROOT}:{ROOT / 'remote'}")
    def cli(*args):
        return subprocess.run([sys.executable, "-m", "server.users", *args], capture_output=True, text=True,
                              env=env, cwd=ROOT / "remote")
    r = cli("add", "alejo", "--role", "admin", "--name", "Alejo")
    assert r.returncode == 0, r.stderr
    key = [l.strip() for l in r.stdout.splitlines() if l.startswith("    ")][0]
    assert users.verify(users.load(), "alejo", key)
    r = cli("list")
    assert "alejo" in r.stdout and "admin" in r.stdout and key not in r.stdout
    assert json.loads(cli("list", "--json").stdout)["users"]["alejo"]["role"] == "admin"
    assert cli("role", "alejo", "user").returncode == 0 and users.load()["users"]["alejo"]["role"] == "user"
    assert cli("mode", "required").returncode == 0 and users.mode() == "required"
    r = cli("rm", "nadie")
    assert r.returncode == 1 and "no existe" in r.stderr
    assert cli("rm", "alejo").returncode == 0 and users.load()["users"] == {}


# ---------- quién es y qué puede (auth.py) ----------

def test_without_users_everything_as_before():
    ident = auth.identify("Bearer lo-que-sea")
    assert ident.method == "none" and auth.allowed(ident, "write") is None
    set_token("s3cret")
    assert auth.identify("Bearer s3cret").method == "token"
    with pytest.raises(auth.Denied):
        auth.identify("Bearer otro")
    assert auth.allowed(auth.identify(None), "write").status == 401
    assert auth.allowed(auth.identify(None), "read") is None


def test_identify_user_and_agent():
    keys = write_users(alejo="user")
    ident = auth.identify(bearer("alejo", keys["alejo"]), "ota-pr123")
    assert (ident.method, ident.user, ident.agent, ident.principal, ident.role) == \
        ("user", "alejo", "ota-pr123", "alejo/ota-pr123", "user")
    assert ident.lock_holder() == ("alejo/ota-pr123", "~auth")
    assert auth.identify(bearer("alejo", keys["alejo"])).principal == "alejo"
    with pytest.raises(auth.Denied) as e:
        auth.identify(bearer("alejo", "mal"))
    assert e.value.status == 401
    with pytest.raises(auth.Denied) as e:
        auth.identify(bearer("alejo", keys["alejo"]), "Mal Agente")
    assert e.value.status == 400


def test_disabled_user_is_rejected():
    keys = write_users(alejo="user")
    users.change("disable", "alejo")
    with pytest.raises(auth.Denied) as e:
        auth.identify(bearer("alejo", keys["alejo"]))
    assert e.value.status == 401 and "deshabilitado" in e.value.message


def test_api_token_is_legacy_admin():
    write_users(alejo="user")
    set_token("s3cret")
    ident = auth.identify("Bearer s3cret")
    assert (ident.method, ident.principal, ident.role) == ("token", "admin-token", "admin")
    for need in ("read", "write", "admin", "users"):
        assert auth.allowed(ident, need) is None


@pytest.mark.parametrize("role,allowed_needs", [
    ("user", {"read", "write", "meta", "users_read"}),
    ("admin", {"read", "write", "meta", "admin", "users_read", "users", "archive", "hold"}),
    ("archiver", {"read", "archive"}),
    ("scheduler", {"read", "hold"}),
])
def test_roles_table(role, allowed_needs):
    keys = write_users(someone=role)
    ident = auth.identify(bearer("someone", keys["someone"]))
    for need in auth.NEEDS:
        denied = auth.allowed(ident, need)
        assert (denied is None) == (need in allowed_needs), (role, need)
        if denied is not None:
            assert denied.status == 403 and denied.error == "forbidden"


def test_anonymous_in_optional_is_like_today():
    write_users(alejo="user")
    anon = auth.identify(None)
    assert auth.allowed(anon, "read") is None and auth.allowed(anon, "write") is None
    assert auth.allowed(anon, "users").status == 401 and auth.allowed(anon, "archive").status == 401
    set_token("s3cret")
    anon = auth.identify(None)
    assert auth.allowed(anon, "read") is None and auth.allowed(anon, "write").status == 401


def test_anonymous_in_required_can_not_even_read():
    write_users("required", alejo="user")
    for need in auth.NEEDS:
        assert auth.allowed(auth.identify(None), need).status == 401
    with pytest.raises(auth.Denied):
        auth.require("Bearer basura", "read")


def test_require_reads_request_headers():
    keys = write_users(alejo="admin")

    class Req:
        headers = {"authorization": bearer("alejo", keys["alejo"]), "x-espbench-agent": "ci"}
    assert auth.require(Req(), "users").principal == "alejo/ci"
    with pytest.raises(HTTPException) as e:
        auth.require_http(None, "archive")
    assert err(e) == (401, "auth")


def test_ws_tickets_single_use_and_expire():
    now = [100.0]
    t = auth.WsTickets(ttl_s=30, clock=lambda: now[0])
    ident = auth.Identity("user", user="alejo", role="user")
    a = t.issue(ident)
    assert t.consume(a) == ident and t.consume(a) is None
    b = t.issue(ident)
    now[0] += 31
    assert t.consume(b) is None and t.consume("") is None and t.consume(None) is None


# ---------- endpoints ----------

def test_version_says_mode():
    assert "users" in api.FEATURES and "users" in run(api.get_version())["features"]
    assert run(api.get_version())["users"] is None
    write_users("required", alejo="user")
    v = run(api.get_version())
    assert v["users"] == {"mode": "required", "version": 1} and v["auth"] is True


def test_whoami():
    assert run(api.whoami())["principal"] is None
    keys = write_users(alejo="admin")
    r = run(api.whoami(authorization=bearer("alejo", keys["alejo"])))
    assert (r["principal"], r["role"], r["auth"], r["mode"]) == ("alejo", "admin", "user", "optional")
    with pytest.raises(HTTPException) as e:
        run(api.whoami(authorization=bearer("alejo", "mal")))
    assert err(e) == (401, "auth")
    write_users("required", alejo="admin")
    with pytest.raises(HTTPException) as e:
        run(api.whoami())
    assert err(e) == (401, "auth")


def test_get_users_without_hashes_and_by_role():
    keys = write_users(alejo="admin", facu="user", benchmaster="archiver")
    r = run(api.get_users(authorization=bearer("facu", keys["facu"])))
    assert set(r["users"]) == {"alejo", "facu", "benchmaster"} and "key_sha256" not in json.dumps(r)
    with pytest.raises(HTTPException) as e:
        run(api.get_users())
    assert err(e) == (401, "auth")
    with pytest.raises(HTTPException) as e:
        run(api.get_users(authorization=bearer("benchmaster", keys["benchmaster"])))
    assert err(e) == (403, "forbidden")


def test_put_users_admin_and_newer_version_only():
    keys = write_users(alejo="admin", facu="user")
    cur = users.load()
    newer, facu_key = common.users_change(cur, "reset", "facu")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(newer, authorization=bearer("facu", keys["facu"])))
    assert err(e) == (403, "forbidden")
    r = run(api.put_users(newer, authorization=bearer("alejo", keys["alejo"])))
    assert r["ok"] and r["version"] == cur["version"] + 1
    assert users.verify(users.load(), "facu", facu_key)
    with pytest.raises(HTTPException) as e:
        run(api.put_users(cur, authorization=bearer("alejo", keys["alejo"])))     # versión vieja
    assert err(e) == (409, "stale_version")
    with pytest.raises(HTTPException) as e:
        run(api.put_users({"version": 99, "users": []}, authorization=bearer("alejo", keys["alejo"])))
    assert err(e) == (400, "bad_request")


def test_put_users_bootstrap():
    """Sin users.json: con el api_token si el bench lo tiene; si no, un admin del archivo que llega."""
    doc, key = common.users_change(common.empty_users_doc(), "add", "alejo", "admin")
    doc2, key2 = common.users_change(common.empty_users_doc(), "add", "facu", "user")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc2, authorization=bearer("facu", key2)))
    assert err(e) == (403, "forbidden")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc, authorization=bearer("alejo", "mal")))
    assert err(e) == (401, "auth")
    set_token("s3cret")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc, authorization=bearer("alejo", key)))
    assert err(e) == (401, "auth")
    assert run(api.put_users(doc, authorization="Bearer s3cret"))["ok"]
    assert users.verify(users.load(), "alejo", key)


def test_put_users_bootstrap_without_token():
    doc, key = common.users_change(common.empty_users_doc(), "add", "alejo", "admin")
    assert run(api.put_users(doc, authorization=bearer("alejo", key)))["ok"]


def test_ws_ticket():
    keys = write_users("required", alejo="user")
    with pytest.raises(HTTPException) as e:
        run(api.ws_ticket())
    assert err(e) == (401, "auth")
    t = run(api.ws_ticket(authorization=bearer("alejo", keys["alejo"])))["ticket"]
    assert api.ws_tickets.consume(t).principal == "alejo"


# ---------- mode required: el middleware ----------

class _App:
    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        self.calls.append(scope["path"])


def _asgi(mw, path, type_="http", method="GET", headers=(), query=b""):
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request"}
    scope = {"type": type_, "path": path, "headers": [(k.encode(), v.encode()) for k, v in headers],
             "query_string": query}
    if type_ == "http":
        scope["method"] = method
    run(mw(scope, receive, send))
    return sent


def test_required_mode_closes_reads_and_websocket():
    inner = _App()
    tickets = auth.WsTickets()
    mw = api._RequireLogin(inner, tickets)
    write_users("optional", alejo="user")
    assert _asgi(mw, "/api/devices") == [] and inner.calls == ["/api/devices"]        # optional: abierto
    keys = write_users("required", alejo="user")
    sent = _asgi(mw, "/api/devices")
    assert sent[0]["status"] == 401 and json.loads(sent[1]["body"])["detail"]["error"] == "auth"
    assert _asgi(mw, "/api/devices", headers=[("authorization", bearer("alejo", keys["alejo"]))]) == []
    assert _asgi(mw, "/api/version") == [] and _asgi(mw, "/index.html") == []            # abiertos
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket") == [{"type": "websocket.close", "code": 4401}]
    t = tickets.issue(auth.identify(bearer("alejo", keys["alejo"])))
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket", query=f"ticket={t}".encode()) == []
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket", query=f"ticket={t}".encode())[0]["code"] == 4401  # 1 uso
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket",
                 headers=[("authorization", bearer("alejo", keys["alejo"]))]) == []                     # el CLI
    assert inner.calls.count("/ws/device/ttyUSB0") == 2


def test_middleware_is_installed():
    assert any(m.cls is api._RequireLogin for m in api.app.user_middleware)


def test_cli_tailscale_keyless_and_import(tmp_path):
    """D15: alta solo por Tailscale (sin clave), cambiar los logins, e import (bootstrap: sin mirar la versión)."""
    env = dict(os.environ, PYTHONPATH=f"{ROOT}:{ROOT / 'remote'}")

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "server.users", *args], capture_output=True, text=True,
                              env=env, cwd=ROOT / "remote")
    r = cli("add", "alejo", "--tailscale", "Alejo@Sensify.com", "--no-key")
    assert r.returncode == 0 and "Clave" not in r.stdout, r.stderr
    assert users.load()["users"]["alejo"] == {"role": "user", "tailscale": ["alejo@sensify.com"]}
    assert cli("tailscale", "alejo", "alejo@sensify.com", "alejogm@github").returncode == 0
    assert users.load()["users"]["alejo"]["tailscale"] == ["alejo@sensify.com", "alejogm@github"]
    assert "sin clave" in cli("list").stdout
    doc, _ = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    f = tmp_path / "master-users.json"
    f.write_text(json.dumps(doc))                       # versión 1, menor que la del bench: import igual
    assert cli("import", str(f)).returncode == 0
    assert set(users.load()["users"]) == {"benchmaster"}
