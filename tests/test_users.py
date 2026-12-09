"""Usuarios fijos (docs/specs/bench-v3.md §4): users.json (users.py y el formato de common.py), quién es cada pedido
y qué puede (auth.identify / require: modos, roles, api_token como admin heredado), tickets del WebSocket, y los
endpoints /api/users, /api/whoami, /api/ws-ticket y el login obligatorio de mode required (middleware). Las personas
se identifican por Tailscale (tests/tailnet.py); usuario + clave es solo de las cuentas de sistema."""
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
from tests.tailnet import Tailnet

ROOT = pathlib.Path(__file__).parent.parent


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def net(monkeypatch):
    return Tailnet(monkeypatch)


def write_users(mode="optional", **roles):
    """users.json con esos usuarios ({nombre: rol}): las personas con su login de Tailscale, las cuentas de sistema
    con clave. Devuelve tests.tailnet.Users (el Bearer de una cuenta de sistema, o un pedido de la persona)."""
    return Tailnet().write_users(mode, **roles)


def ident_of(r, agent=None):
    """auth.identify_request con un pedido de tests.tailnet (la persona por su IP)."""
    h = dict(r.headers, **({"x-espbench-agent": agent} if agent else {}))
    return auth.identify_request(h, r.client.host)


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
    """Solo una cuenta de sistema tiene clave."""
    doc, key = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    assert len(key) == 32 and key not in json.dumps(doc)
    assert doc["users"]["benchmaster"]["key_sha256"] == common.hash_user_key(key)
    assert common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")[1] != key
    doc, key = common.users_change(doc, "add", "alejo", "admin", tailscale=["alejo@sensify.com"])
    assert key is None and "key_sha256" not in doc["users"]["alejo"]


def test_changes_bump_version_and_validate():
    doc = common.empty_users_doc()
    doc, _ = common.users_change(doc, "add", "arch", "archiver", by="root", now="t1")
    assert (doc["version"], doc["updated_by"], doc["updated"]) == (1, "root", "t1")
    old = doc["users"]["arch"]["key_sha256"]
    doc, key = common.users_change(doc, "reset", "arch")
    assert doc["version"] == 2 and doc["users"]["arch"]["key_sha256"] != old and key
    doc, _ = common.users_change(doc, "role", "arch", "scheduler")
    doc, _ = common.users_change(doc, "disable", "arch")
    assert doc["users"]["arch"] == {"key_sha256": common.hash_user_key(key), "role": "scheduler", "disabled": True}
    doc, _ = common.users_change(doc, "mode", "required")
    assert doc["mode"] == "required"
    doc, _ = common.users_change(doc, "rm", "arch")
    assert doc["users"] == {} and doc["version"] == 6
    for op, name, role in (("add", "Mal", None), ("rm", "nadie", None), ("role", "nadie", "admin"),
                           ("mode", "abierto", None)):
        with pytest.raises(common.UsersError):
            common.users_change(doc, op, name, role)
    doc, _ = common.users_change(doc, "add", "facu", tailscale=["facu@sensify.com"])
    with pytest.raises(common.UsersError):
        common.users_change(doc, "add", "facu")
    with pytest.raises(common.UsersError):
        common.users_change(doc, "role", "facu", "root")


@pytest.mark.parametrize("bad", [
    [], {"version": -1, "users": {}}, {"version": "7", "users": {}}, {"version": 1, "mode": "x", "users": {}},
    {"version": 1, "users": {"Alejo": {"key_sha256": "0" * 64}}},
    {"version": 1, "users": {"bm": {"key_sha256": "corta", "role": "master"}}},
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
    doc, _ = common.users_change(doc, "add", "benchmaster", "master")
    pub = common.users_public(common.validate_users_doc(doc))
    assert pub["users"] == {"alejo": {"role": "admin", "name": "Alejo", "avatar": {"icon": "cat", "color": 2}},
                            "benchmaster": {"role": "master"}}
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
    """Solo una cuenta de sistema se verifica con clave; una persona nunca, aunque la clave sea la de su hash viejo."""
    b = write_users(alejo="user", arch="archiver")
    key = b["arch"].split(":", 1)[1]
    doc = users.load()
    assert users.verify(doc, "arch", key)["role"] == "archiver"
    assert users.verify(doc, "arch", "otra") is None
    assert users.verify(doc, "nadie", key) is None
    assert users.verify(doc, "arch", None) is None
    assert users.verify(doc, "alejo", "") is None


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
    doc, key = users.change("add", "alejo", role="admin", by="root", tailscale=["alejo@sensify.com"])
    assert doc["mode"] == "optional" and doc["version"] == 1 and key is None
    assert oct(paths.users_file().stat().st_mode & 0o777) == "0o644"
    doc, key = users.change("add", "arch", role="archiver", by="root")
    assert users.verify(users.load(), "arch", key)


def test_cli(capsys):
    """`python -m server.users` (lo llama espbench-admin users): una persona con su login de Tailscale y sin clave; una
    cuenta de sistema imprime su clave una vez; list sin hashes."""
    env = dict(os.environ, PYTHONPATH=f"{ROOT}:{ROOT / 'remote'}")
    def cli(*args):
        return subprocess.run([sys.executable, "-m", "server.users", *args], capture_output=True, text=True,
                              env=env, cwd=ROOT / "remote")
    r = cli("add", "alejo", "--role", "admin", "--name", "Alejo", "--tailscale", "alejo@sensify.com")
    assert r.returncode == 0, r.stderr
    assert "Clave" not in r.stdout and "key_sha256" not in users.load()["users"]["alejo"]
    r = cli("add", "arch", "--role", "archiver")
    key = [l.strip() for l in r.stdout.splitlines() if l.startswith("    ")][0]
    assert users.verify(users.load(), "arch", key)
    r = cli("list")
    assert "alejo" in r.stdout and "admin" in r.stdout and key not in r.stdout
    assert json.loads(cli("list", "--json").stdout)["users"]["alejo"]["role"] == "admin"
    r = cli("reset", "alejo")
    assert r.returncode == 1 and "Tailscale" in r.stderr
    assert cli("role", "alejo", "user").returncode == 0 and users.load()["users"]["alejo"]["role"] == "user"
    assert cli("mode", "required").returncode == 0 and users.mode() == "required"
    r = cli("rm", "nadie")
    assert r.returncode == 1 and "no existe" in r.stderr
    assert cli("rm", "alejo").returncode == 0 and set(users.load()["users"]) == {"arch"}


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


def test_identify_user_and_agent(net):
    b = net.write_users(alejo="user")
    ident = ident_of(b["alejo"], "ota-pr123")
    assert (ident.method, ident.user, ident.agent, ident.principal, ident.role) == \
        ("user", "alejo", "ota-pr123", "alejo/ota-pr123", "user")
    assert ident.lock_holder() == ("alejo/ota-pr123", "~auth")
    assert ident_of(b["alejo"]).principal == "alejo"
    with pytest.raises(auth.Denied) as e:
        auth.identify(bearer("alejo", "lo-que-sea"))
    assert e.value.status == 401
    with pytest.raises(auth.Denied) as e:
        ident_of(b["alejo"], "Mal Agente")
    assert e.value.status == 400


def test_disabled_user_is_rejected(net):
    b = net.write_users(alejo="user", arch="archiver")
    users.change("disable", "alejo")
    assert ident_of(b["alejo"]).method == "none"                 # una persona deshabilitada: anónima
    users.change("disable", "arch")
    with pytest.raises(auth.Denied) as e:
        auth.identify(b["arch"])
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
def test_roles_table(net, role, allowed_needs):
    b = net.write_users(someone=role)
    ident = ident_of(b["someone"]) if role in ("user", "admin") else auth.identify(b["someone"])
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


def test_require_reads_request_headers(net):
    b = net.write_users(alejo="admin")
    assert auth.require(b.req("alejo", "ci"), "users").principal == "alejo/ci"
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


def test_whoami(net):
    assert run(api.whoami())["principal"] is None
    b = net.write_users(alejo="admin")
    r = run(api.whoami(request=b["alejo"]))
    assert (r["principal"], r["role"], r["auth"], r["mode"], r["via"]) == ("alejo", "admin", "user", "optional",
                                                                             "tailscale")
    with pytest.raises(HTTPException) as e:
        run(api.whoami(authorization=bearer("alejo", "mal")))
    assert err(e) == (401, "auth")
    net.write_users("required", alejo="admin")
    with pytest.raises(HTTPException) as e:
        run(api.whoami())
    assert err(e) == (401, "auth")


def test_get_users_without_hashes_and_by_role(net):
    b = net.write_users(alejo="admin", facu="user", benchmaster="archiver")
    r = run(api.get_users(request=b["facu"]))
    assert set(r["users"]) == {"alejo", "facu", "benchmaster"} and "key_sha256" not in json.dumps(r)
    with pytest.raises(HTTPException) as e:
        run(api.get_users())
    assert err(e) == (401, "auth")
    with pytest.raises(HTTPException) as e:
        run(api.get_users(authorization=b["benchmaster"]))
    assert err(e) == (403, "forbidden")


def test_put_users_admin_and_newer_version_only(net):
    b = net.write_users(alejo="admin", facu="user")
    cur = users.load()
    newer, _ = common.users_change(cur, "add", "nuevo", tailscale=["nuevo@sensify.com"])
    with pytest.raises(HTTPException) as e:
        run(api.put_users(newer, request=b["facu"]))
    assert err(e) == (403, "forbidden")
    r = run(api.put_users(newer, request=b["alejo"]))
    assert r["ok"] and r["version"] == cur["version"] + 1
    assert "nuevo" in users.load()["users"]
    with pytest.raises(HTTPException) as e:
        run(api.put_users(cur, request=b["alejo"]))     # versión vieja
    assert err(e) == (409, "stale_version")
    with pytest.raises(HTTPException) as e:
        run(api.put_users({"version": 99, "users": []}, request=b["alejo"]))
    assert err(e) == (400, "bad_request")


def test_put_users_bootstrap(net):
    """Sin users.json: con el api_token si el bench lo tiene; si no, bench-master (su cuenta del archivo que llega, con
    clave) o un admin de ese archivo, por Tailscale."""
    doc = net.users_doc(alejo="admin", benchmaster="master")
    doc2 = net.users_doc(facu="user")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc2.doc, request=net.req("facu")))
    assert err(e) == (403, "forbidden")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc.doc, authorization=bearer("benchmaster", "mal")))
    assert err(e) == (401, "auth")
    with pytest.raises(HTTPException) as e:                     # una persona con clave: nunca
        run(api.put_users(doc.doc, authorization=bearer("alejo", "lo-que-sea")))
    assert err(e) == (401, "auth")
    set_token("s3cret")
    with pytest.raises(HTTPException) as e:
        run(api.put_users(doc.doc, request=net.req("alejo")))
    assert err(e) == (401, "auth")
    assert run(api.put_users(doc.doc, authorization="Bearer s3cret"))["ok"]
    assert set(users.load()["users"]) == {"alejo", "benchmaster"}


def test_put_users_bootstrap_without_token(net):
    doc = net.users_doc(alejo="admin", benchmaster="master")
    assert run(api.put_users(doc.doc, request=net.req("alejo")))["ok"]
    paths.users_file().unlink()
    assert run(api.put_users(doc.doc, authorization=doc["benchmaster"]))["ok"]


def test_ws_ticket(net):
    b = net.write_users("required", alejo="user")
    with pytest.raises(HTTPException) as e:
        run(api.ws_ticket())
    assert err(e) == (401, "auth")
    t = run(api.ws_ticket(request=b["alejo"]))["ticket"]
    assert api.ws_tickets.consume(t).principal == "alejo"


# ---------- mode required: el middleware ----------

class _App:
    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        self.calls.append(scope["path"])


def _asgi(mw, path, type_="http", method="GET", headers=(), query=b"", client=None):
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request"}
    scope = {"type": type_, "path": path, "headers": [(k.encode(), v.encode()) for k, v in headers],
             "query_string": query}
    if client:
        scope["client"] = (client, 5000)
    if type_ == "http":
        scope["method"] = method
    run(mw(scope, receive, send))
    return sent


def test_required_mode_closes_reads_and_websocket(net):
    inner = _App()
    tickets = auth.WsTickets()
    mw = api._RequireLogin(inner, tickets)
    net.write_users("optional", alejo="user")
    assert _asgi(mw, "/api/devices") == [] and inner.calls == ["/api/devices"]        # optional: abierto
    b = net.write_users("required", alejo="user")
    alejo = b["alejo"].client.host
    sent = _asgi(mw, "/api/devices")
    assert sent[0]["status"] == 401 and json.loads(sent[1]["body"])["detail"]["error"] == "auth"
    assert _asgi(mw, "/api/devices", client=alejo) == []
    assert _asgi(mw, "/api/version") == [] and _asgi(mw, "/index.html") == []            # abiertos
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket") == [{"type": "websocket.close", "code": 4401}]
    t = tickets.issue(ident_of(b["alejo"]))
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket", query=f"ticket={t}".encode()) == []
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket", query=f"ticket={t}".encode())[0]["code"] == 4401  # 1 uso
    assert _asgi(mw, "/ws/device/ttyUSB0", "websocket", client=alejo) == []                       # el CLI
    assert inner.calls.count("/ws/device/ttyUSB0") == 2


def test_middleware_is_installed():
    assert any(m.cls is api._RequireLogin for m in api.app.user_middleware)


def test_cli_tailscale_keyless_and_import(tmp_path):
    """D15: alta solo por Tailscale (sin clave), cambiar los logins, e import (bootstrap: sin mirar la versión)."""
    env = dict(os.environ, PYTHONPATH=f"{ROOT}:{ROOT / 'remote'}")

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "server.users", *args], capture_output=True, text=True,
                              env=env, cwd=ROOT / "remote")
    r = cli("add", "alejo", "--tailscale", "Alejo@Sensify.com", "--no-key")      # --no-key: de antes, no cambia nada
    assert r.returncode == 0 and "Clave" not in r.stdout, r.stderr
    assert users.load()["users"]["alejo"] == {"role": "user", "tailscale": ["alejo@sensify.com"]}
    assert cli("tailscale", "alejo", "alejo@sensify.com", "alejogm@github").returncode == 0
    assert users.load()["users"]["alejo"]["tailscale"] == ["alejo@sensify.com", "alejogm@github"]
    assert "alejogm@github" in cli("list").stdout
    assert cli("tailscale", "alejo").returncode == 0
    assert "no puede entrar" in cli("list").stdout          # sin login de Tailscale no hay forma de ser alejo
    doc, _ = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    f = tmp_path / "master-users.json"
    f.write_text(json.dumps(doc))                       # versión 1, menor que la del bench: import igual
    assert cli("import", str(f)).returncode == 0
    assert set(users.load()["users"]) == {"benchmaster"}
