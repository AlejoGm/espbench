"""Identidad por Tailscale (D15, docs/specs/bench-v3.md §10): tsid.py con whois y IPs propias falsas (sin Tailscale
real), y su uso en auth/api del bench: la persona sale del whois de la IP del que llama o de los headers de
`tailscale serve` (solo si el par es el propio nodo), un nodo con tag no es persona, cache de 60 s, whois roto →
claves; X-Espbench-On-Behalf solo del rol master."""
import asyncio
import json
import pathlib
import sys
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi import HTTPException

import common
from server import api, auth, locks, paths, runstate, tsid

ME = "100.70.248.48"          # la IP de Tailscale de este nodo (la sensibox)
ALEJO_IP = "100.101.1.2"
BENCH_IP = "100.101.9.9"      # un nodo con tag


def whois_data(login, name=None, tags=None, node="alejo-mbp"):
    return {"Node": {"ComputedName": node, "Tags": tags or []},
            "UserProfile": {"LoginName": login, "DisplayName": name or login.split("@")[0]}}


class FakeWhois:
    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, ip):
        self.calls.append(ip)
        v = self.table.get(ip)
        if isinstance(v, Exception):
            raise v
        return v


@pytest.fixture
def ts(monkeypatch):
    clock = [1000.0]
    w = FakeWhois({ALEJO_IP: whois_data("Alejo@Sensify.com", "Alejo"),
                   BENCH_IP: whois_data("tagged-devices", tags=["tag:bench"], node="sensipi04")})
    ident = tsid.TailscaleIdentity(whois=w, self_ips=lambda: {ME}, now=lambda: clock[0])
    monkeypatch.setattr(auth, "tailscale", ident)
    return types.SimpleNamespace(ident=ident, whois=w, clock=clock)


def users_doc(mode="optional", **spec) -> dict:
    """spec: nombre → (rol, [logins], con_clave). Devuelve {nombre: Bearer} de los que tienen clave."""
    doc = common.empty_users_doc(mode)
    out = {}
    for name, (role, logins, with_key) in spec.items():
        doc, key = common.users_change(doc, "add", name, role, tailscale=logins, with_key=with_key)
        if key:
            out[name] = f"Bearer {name}:{key}"
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    return out


def req(peer, **headers):
    return types.SimpleNamespace(headers={k.replace("_", "-").lower(): v for k, v in headers.items()},
                                 client=types.SimpleNamespace(host=peer))


def run(coro):
    return asyncio.run(coro)


# ---------- tsid ----------

def test_whois_from_another_tailnet_ip(ts):
    p = ts.ident.identify(ALEJO_IP, {})
    assert (p.login, p.name, p.node, p.via) == ("alejo@sensify.com", "Alejo", "alejo-mbp", "whois")


def test_tagged_node_is_not_a_person(ts):
    assert ts.ident.identify(BENCH_IP, {}) is None


def test_serve_headers_only_from_this_node(ts):
    h = {"tailscale-user-login": "facu@sensify.com", "tailscale-user-name": "Facu"}
    for peer in ("127.0.0.1", "::1", ME):
        p = ts.ident.identify(peer, h)
        assert (p.login, p.name, p.via) == ("facu@sensify.com", "Facu", "serve"), peer
    # un miembro que le pega directo al puerto con los headers inventados: cuenta su whois, no los headers
    p = ts.ident.identify(ALEJO_IP, h)
    assert p.login == "alejo@sensify.com"
    assert ts.ident.identify("192.168.1.50", h) is None          # fuera de la tailnet: nada
    assert ts.ident.identify("127.0.0.1", {}) is None            # el propio nodo sin serve (un script local)


def test_whois_cache_60s(ts):
    for _ in range(3):
        ts.ident.identify(ALEJO_IP, {})
    assert ts.whois.calls == [ALEJO_IP]
    ts.clock[0] += 61
    ts.ident.identify(ALEJO_IP, {})
    assert ts.whois.calls == [ALEJO_IP, ALEJO_IP]


def test_whois_failure_means_no_identity(ts):
    ts.whois.table["100.101.3.3"] = OSError("sin tailscaled")
    assert ts.ident.identify("100.101.3.3", {}) is None
    assert tsid.person_from_whois(None) is None and tsid.person_from_whois({"UserProfile": {}}) is None
    assert tsid.TailscaleIdentity(whois=lambda ip: 1 / 0, self_ips=lambda: set()).identify(ALEJO_IP, {}) is None


def test_disabled(ts):
    assert tsid.DISABLED.identify(ALEJO_IP, {}) is None
    assert tsid.in_tailnet("100.64.0.1") and tsid.in_tailnet("fd7a:115c:a1e0::1") and not tsid.in_tailnet("10.0.0.1")


# ---------- auth ----------

def test_person_maps_to_user_by_tailscale_login(ts):
    users_doc(alejo=("admin", ["alejo@sensify.com"], False))
    ident = auth.identify_request({"x-espbench-agent": "ota"}, ALEJO_IP)
    assert (ident.method, ident.principal, ident.role, ident.via) == ("user", "alejo/ota", "admin", "tailscale")
    assert ident.person.login == "alejo@sensify.com"
    assert ident.lock_holder() == ("alejo/ota", "~auth")


def test_unknown_person_is_anonymous_but_known(ts):
    users_doc(facu=("user", ["facu@sensify.com"], True))
    ident = auth.identify_request({}, ALEJO_IP)
    assert ident.method == "none" and ident.person.login == "alejo@sensify.com"
    assert ident.public()["tailscale"]["login"] == "alejo@sensify.com"


def test_a_person_bearer_is_rejected_and_whois_is_not_asked(ts):
    """Solo Tailscale (2026-12-09): un Bearer usuario:clave de una persona es 401 aunque Tailscale la conozca; una
    cuenta de sistema sí entra con su clave. Con Bearer no se pregunta el whois."""
    b = users_doc(alejo=("admin", ["alejo@sensify.com"], False), arch=("archiver", [], True))
    with pytest.raises(auth.Denied) as e:
        auth.identify_request({"authorization": "Bearer alejo:k3y"}, ALEJO_IP)
    assert e.value.status == 401 and "Tailscale" in e.value.message and ts.whois.calls == []
    ident = auth.identify_request({"authorization": b["arch"]}, ALEJO_IP)
    assert ident.user == "arch" and ident.via == "key" and ts.whois.calls == []


def test_disabled_user_is_not_identified(ts):
    users_doc(alejo=("user", ["alejo@sensify.com"], False))
    from server import users
    users.change("disable", "alejo")
    assert auth.identify_request({}, ALEJO_IP).method == "none"


def test_a_person_can_not_log_in_with_a_key():
    users_doc(alejo=("user", ["alejo@sensify.com"], False))
    with pytest.raises(auth.Denied):
        auth.identify("Bearer alejo:")


def test_on_behalf_only_from_the_master_role(ts):
    b = users_doc(benchmaster=("master", [], True), alejo=("user", ["alejo@sensify.com"], False),
                  arch=("archiver", [], True))
    ident = auth.identify_request({"authorization": b["benchmaster"], "x-espbench-on-behalf": "alejo",
                                   "x-espbench-agent": "ui"}, BENCH_IP)
    assert (ident.principal, ident.role, ident.via) == ("alejo/ui", "user", "master")
    with pytest.raises(auth.Denied) as e:                       # otra cuenta de sistema no habla por nadie
        auth.identify_request({"authorization": b["arch"], "x-espbench-on-behalf": "alejo"}, BENCH_IP)
    assert e.value.status == 403
    with pytest.raises(auth.Denied) as e:                       # sin credencial, nunca
        auth.identify_request({"x-espbench-on-behalf": "alejo"}, ALEJO_IP)
    assert e.value.status == 401
    with pytest.raises(auth.Denied) as e:                       # alguien que no existe
        auth.identify_request({"authorization": b["benchmaster"], "x-espbench-on-behalf": "nadie"}, BENCH_IP)
    assert e.value.status == 401
    master = auth.identify_request({"authorization": b["benchmaster"]}, BENCH_IP)    # sin On-Behalf: él mismo
    assert master.role == "master" and auth.allowed(master, "archive") is None and auth.allowed(master, "users") is None
    assert auth.allowed(master, "write").status == 403 and auth.allowed(master, "admin").status == 403


# ---------- api del bench ----------

def board(tty="ttyUSB0", mac="AA:BB:CC:DD:EE:FF"):
    log = paths.device_output_log(mac)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("2026-12-03 10:00:00.000 | INFO  | devicelog      | sesión 20261203_100000_1 tty=x\n")
    runstate.write(tty, {"mac": mac, "state": "monitoring", "log_path": str(log)})


def test_reserve_as_the_tailscale_person_without_a_key(ts):
    users_doc(alejo=("user", ["alejo@sensify.com"], False))
    board()
    r = run(api.device_reserve("ttyUSB0", {"ttl_s": 600}, request=req(ALEJO_IP, x_espbench_agent="ota")))
    assert r["user"] == "alejo/ota" and locks.read("ttyUSB0").token == "~auth"
    with pytest.raises(HTTPException) as e:                     # un bench (tag) sin credencial: como antes
        run(api.device_reserve("ttyUSB0", {}, request=req(BENCH_IP)))
    assert e.value.status_code == 400


def test_whoami_shows_the_person(ts):
    users_doc(facu=("user", ["facu@sensify.com"], True))
    w = run(api.whoami(request=req(ALEJO_IP)))
    assert w["principal"] is None and w["tailscale"]["login"] == "alejo@sensify.com"


def test_required_mode_lets_the_person_read(ts):
    users_doc("required", alejo=("user", ["alejo@sensify.com"], False))
    mw = api._RequireLogin(lambda *a: asyncio.sleep(0))

    def call(peer):
        sent = []

        async def send(m):
            sent.append(m)

        async def receive():
            return {"type": "http.request"}
        run(mw({"type": "http", "method": "GET", "path": "/api/devices", "headers": [], "query_string": b"",
                "client": (peer, 5000)}, receive, send))
        return sent
    assert call(ALEJO_IP) == []
    assert call(BENCH_IP)[0]["status"] == 401


def test_put_users_bootstrap_accepts_the_master_of_the_new_file():
    doc, key = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    doc, _ = common.users_change(doc, "add", "alejo", "admin", tailscale=["alejo@sensify.com"], with_key=False)
    r = run(api.put_users(doc, authorization=f"Bearer benchmaster:{key}"))
    assert r["ok"] and r["users"] == 2
    newer, _ = common.users_change(doc, "add", "facu", tailscale=["facu@sensify.com"], with_key=False)
    assert run(api.put_users(newer, authorization=f"Bearer benchmaster:{key}"))["version"] == newer["version"]


def test_users_format_with_tailscale():
    doc, _ = common.users_change(common.empty_users_doc(), "add", "alejo", tailscale=["Alejo@Sensify.com"],
                                 with_key=False)
    assert doc["users"]["alejo"] == {"role": "user", "tailscale": ["alejo@sensify.com"]}
    assert common.user_by_tailscale(doc, "ALEJO@sensify.com") == "alejo"
    with pytest.raises(common.UsersError):                      # el mismo login en dos usuarios
        common.users_change(doc, "add", "otro", tailscale=["alejo@sensify.com"], with_key=False)
    # sin login: se lee (un archivo de antes), pero no hay forma de ser x1
    doc1 = common.validate_users_doc({"version": 1, "users": {"x1": {"role": "user"}}})
    assert doc1["users"]["x1"] == {"role": "user"}
    assert common.suggest_user_name("alejo.gm@sensify.com") == "alejo-gm"
    assert common.suggest_user_name("alejo@x.com", {"alejo"}) == "alejo2"
    assert common.suggest_user_name("9@x.com") is None
    with pytest.raises(common.UsersError):                      # una persona no tiene clave
        common.users_change(doc, "reset", "alejo")


def test_serve_header_name_with_accents_is_decoded(ts):
    """`tailscale serve` manda el nombre con acentos como encoded-word de RFC 2047: la UI mostraba
    "=?utf-8?q?Alejo_Garc=C3=ADa?=" en vez de "Alejo García"."""
    h = {"tailscale-user-login": "Aleedrc@gmail.com", "tailscale-user-name": "=?utf-8?q?Alejo_Garc=C3=ADa?="}
    p = ts.ident.identify("127.0.0.1", h)
    assert p.login == "aleedrc@gmail.com" and p.name == "Alejo García"
    assert tsid.header_text("Facu") == "Facu"
    assert tsid.header_text("=?utf-8?b?SmVzw7pz?=") == "Jesús"
    assert tsid.header_text("=?bad") == "=?bad" and tsid.header_text("") is None


# ---------- adopción de users.json por bench-master (tag:benchmaster) ----------

MASTER_IP = "100.101.7.7"      # la sensibox vista desde otro bench: tag:bench + tag:benchmaster
MASTER_KEY = "clave-del-master-0123456789abcdef"
MASTER_AUTH = f"Bearer benchmaster:{MASTER_KEY}"


@pytest.fixture
def adopt(ts):
    ts.whois.table[MASTER_IP] = whois_data("tagged-devices", tags=["tag:bench", "tag:benchmaster"], node="sensibox")
    ts.whois.table[ME] = whois_data("tagged-devices", tags=["tag:bench", "tag:benchmaster"], node="sensibox")
    return ts


def old_bench_doc(version=12) -> dict:
    """El users.json de Europa antes de D15: usuarios con clave, ninguno de rol master."""
    doc = common.empty_users_doc()
    doc, _ = common.users_change(doc, "add", "alejo", "admin")
    doc, _ = common.users_change(doc, "add", "facu", "user")
    doc = dict(doc, version=version)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    return doc


def master_users_doc(version=24) -> dict:
    """El users.json del master: su usuario `benchmaster` (rol master) y la gente por Tailscale."""
    doc, _ = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    doc["users"]["benchmaster"]["key_sha256"] = common.hash_user_key(MASTER_KEY)
    doc, _ = common.users_change(doc, "add", "alejo", "admin", tailscale=["alejo@sensify.com"], with_key=False)
    return dict(doc, version=version)


def bench_version():
    return json.loads(paths.users_file().read_text())["version"]


def test_node_has_the_tags_of_another_tailnet_ip_but_never_of_this_node(adopt):
    n = adopt.ident.node(MASTER_IP)
    assert (n.name, n.tags) == ("sensibox", ("tag:bench", "tag:benchmaster"))
    assert adopt.ident.node(ALEJO_IP).tags == ()
    assert adopt.ident.node(ME) is None and adopt.ident.node("127.0.0.1") is None     # un proceso del propio bench
    assert adopt.ident.node("192.168.1.10") is None and adopt.ident.node(None) is None
    adopt.ident.whois(MASTER_IP)                                    # la persona y el nodo comparten el cache
    assert adopt.whois.calls.count(MASTER_IP) == 1
    assert tsid.DISABLED.node(MASTER_IP) is None


def test_old_bench_adopts_the_users_json_of_the_master(adopt):
    """Europa con su v12 (sin usuario master) acepta el primer push del master (v24) sin import a mano; después el
    master ya es un usuario del bench: lee y empuja por la vía normal."""
    old_bench_doc(12)
    new = master_users_doc(24)
    r = run(api.put_users(new, authorization=MASTER_AUTH, request=req(MASTER_IP)))
    assert r["ok"] and r["version"] == 24 and bench_version() == 24
    master = auth.identify_request({"authorization": MASTER_AUTH}, MASTER_IP)
    assert master.role == "master" and master.via == "key"
    assert set(run(api.get_users(authorization=MASTER_AUTH, request=req(MASTER_IP)))["users"]) == \
        {"benchmaster", "alejo"}
    newer, _ = common.users_change(new, "add", "facu", tailscale=["facu@sensify.com"], with_key=False)
    assert run(api.put_users(newer, authorization=MASTER_AUTH, request=req(BENCH_IP)))["version"] == 25


def test_adoption_also_when_the_bench_has_an_api_token_and_no_users_json(adopt):
    set_token = paths.api_token_file()
    set_token.parent.mkdir(parents=True, exist_ok=True)
    set_token.write_text("s3cret")
    with pytest.raises(HTTPException) as e:                       # desde otro lado: el token, como siempre
        run(api.put_users(master_users_doc(), authorization=MASTER_AUTH, request=req(BENCH_IP)))
    assert e.value.status_code == 401
    assert run(api.put_users(master_users_doc(), authorization=MASTER_AUTH, request=req(MASTER_IP)))["ok"]


@pytest.mark.parametrize("peer", [ALEJO_IP, BENCH_IP, ME, "127.0.0.1", "192.168.1.10"])
def test_a_peer_that_is_not_the_master_can_not_adopt(adopt, peer):
    """Una persona de la tailnet, otro bench (tag:bench sin benchmaster), el propio bench (aunque tenga el tag:
    cualquier proceso local llegaría por loopback o su IP) y algo fuera de la tailnet: 401, users.json intacto."""
    old_bench_doc(12)
    with pytest.raises(HTTPException) as e:
        run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req(peer)))
    assert e.value.status_code == 401 and bench_version() == 12


def test_adoption_needs_the_master_user_of_the_new_file_with_its_key(adopt):
    old_bench_doc(12)
    new = master_users_doc(24)
    new, admin_key = common.users_change(new, "add", "intruso", "admin")
    new = dict(new, version=24)
    for authz in (f"Bearer benchmaster:{'x' * 32}", f"Bearer intruso:{admin_key}", "Bearer benchmaster", None):
        with pytest.raises(HTTPException) as e:
            run(api.put_users(new, authorization=authz, request=req(MASTER_IP)))
        assert e.value.status_code in (401, 403), authz
    assert bench_version() == 12


def test_adoption_does_not_let_an_older_version_overwrite_a_newer_one(adopt):
    """Un bench con una versión mayor (v30): 409 stale_version (el master sube la suya por encima y vuelve)."""
    old_bench_doc(30)
    with pytest.raises(HTTPException) as e:
        run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req(MASTER_IP)))
    assert (e.value.status_code, e.value.detail["error"]) == (409, "stale_version") and bench_version() == 30
    assert run(api.put_users(master_users_doc(31), authorization=MASTER_AUTH, request=req(MASTER_IP)))["ok"]


def test_a_bench_that_already_knows_a_master_is_not_adopted_again(adopt):
    """Con un usuario master (aunque deshabilitado: así se desata un bench del master), el tag no alcanza: manda
    la clave del master que el bench conoce."""
    doc = master_users_doc(24)
    doc["users"]["benchmaster"]["key_sha256"] = common.hash_user_key("otra-clave")
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    for disabled in (False, True):
        cur = dict(doc, users=dict(doc["users"], benchmaster=dict(doc["users"]["benchmaster"], disabled=disabled)))
        paths.users_file().write_text(json.dumps(cur))
        with pytest.raises(HTTPException) as e:
            run(api.put_users(master_users_doc(40), authorization=MASTER_AUTH, request=req(MASTER_IP)))
        assert e.value.status_code == 401 and bench_version() == 24


def test_adoption_off_or_with_another_tag(adopt, monkeypatch):
    old_bench_doc(12)
    monkeypatch.setenv("ESPBENCH_MASTER_TAG", "off")
    with pytest.raises(HTTPException):
        run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req(MASTER_IP)))
    monkeypatch.setenv("ESPBENCH_MASTER_TAG", "tag:otro-master")
    with pytest.raises(HTTPException):
        run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req(MASTER_IP)))
    adopt.whois.table["100.101.7.8"] = whois_data("tagged-devices", tags=["tag:otro-master"], node="otra")
    assert run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req("100.101.7.8")))["ok"]


def test_whois_down_means_no_adoption(adopt):
    old_bench_doc(12)
    adopt.whois.table[MASTER_IP] = OSError("sin tailscaled")
    with pytest.raises(HTTPException):
        run(api.put_users(master_users_doc(24), authorization=MASTER_AUTH, request=req(MASTER_IP)))
    assert bench_version() == 12


def test_version_lists_master_adopt():
    assert "master-adopt" in run(api.get_version())["features"]
