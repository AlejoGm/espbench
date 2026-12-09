"""Las personas en bench-master (D15, master/people.py): quién es por Tailscale (headers de `tailscale serve` solo
desde el propio nodo, whois desde otra IP), pedir acceso y aprobarlo o rechazarlo, administrar usuarios, el master
como dueño de users.json (reparto y reconciliación contra el `server.api` real por ASGI) y el On-Behalf del proxy.
Necesita httpx (venv del master); Tailscale es falso (whois inyectable)."""
import asyncio
import json
import os
import pathlib
import sys
import time

import pytest

httpx = pytest.importorskip("httpx")

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

import common  # noqa: E402
from client.benches import Bench  # noqa: E402
from master.app import BenchCache, create_app  # noqa: E402
from server import api as bench_api, auth as bench_auth, locks, paths, runstate, tsid  # noqa: E402

ME = "100.70.248.48"
ALEJO_IP, FACU_IP, BENCH_IP = "100.101.1.2", "100.101.1.3", "100.101.9.9"
MASTER_KEY = "clave-del-master-0123456789abcdef"
MASTER_AUTH = f"Bearer benchmaster:{MASTER_KEY}"


def whois(ip):
    return {ALEJO_IP: {"Node": {"Tags": []}, "UserProfile": {"LoginName": "alejo@sensify.com", "DisplayName": "Alejo"}},
            FACU_IP: {"Node": {"Tags": []}, "UserProfile": {"LoginName": "facu@sensify.com", "DisplayName": "Facu"}},
            BENCH_IP: {"Node": {"Tags": ["tag:bench"]}, "UserProfile": {"LoginName": "tagged-devices"}}}.get(ip)


def ts():
    return tsid.TailscaleIdentity(whois=whois, self_ips=lambda: {ME})


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Un bench real (server.api por ASGI) que ya conoce al usuario master (bootstrap hecho), y el master con
    alejo como admin por Tailscale."""
    monkeypatch.setattr(bench_auth, "tailscale", tsid.DISABLED)       # el bench ve al master (tag): sin persona
    doc, _ = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    doc["users"]["benchmaster"]["key_sha256"] = common.hash_user_key(MASTER_KEY)
    doc, _ = common.users_change(doc, "add", "alejo", "admin", tailscale=["alejo@sensify.com"], with_key=False)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))                  # el bench: v2
    users_file = tmp_path / "master-users.json"
    users_file.write_text(json.dumps(doc))                          # el master: la misma
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))
    cache = BenchCache(scan=lambda: [], now=lambda: "2026-12-03T10:00:00")
    cache.update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config", ok=True,
                        users={"mode": "optional", "version": doc["version"]})])
    app = create_app(cache=cache, poll_s=0, http=http, users_file=users_file, master_auth=MASTER_AUTH,
                     tailscale=ts(), allowed_hosts=None)
    return dict(app=app, cache=cache, http=http, users_file=users_file)


def client(app, peer="127.0.0.1"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 40000)), base_url="http://m:8090")


def serve(login, name=None):
    return {"Tailscale-User-Login": login, "Tailscale-User-Name": name or login.split("@")[0]}


def master_doc(world):
    return json.loads(world["users_file"].read_text())


def test_who_by_serve_headers_only_from_this_node(world):
    async def go():
        async with client(world["app"]) as c:                      # 127.0.0.1: es `tailscale serve`
            a = (await c.get("/api/whoami", headers=serve("alejo@sensify.com"))).json()
        async with client(world["app"], ALEJO_IP) as c:             # whois
            b = (await c.get("/api/whoami")).json()
        async with client(world["app"], FACU_IP) as c:              # un miembro con los headers inventados
            f = (await c.get("/api/whoami", headers=serve("alejo@sensify.com"))).json()
        async with client(world["app"], BENCH_IP) as c:             # un nodo con tag
            t = (await c.get("/api/whoami")).json()
        return a, b, f, t
    a, b, f, t = run(go())
    assert (a["user"], a["role"], a["via"], a["tailscale"]["via"]) == ("alejo", "admin", "tailscale", "serve")
    assert (b["user"], b["tailscale"]["login"]) == ("alejo", "alejo@sensify.com")
    assert f["user"] is None and f["tailscale"]["login"] == "facu@sensify.com"
    assert t["user"] is None and t["tailscale"] is None


def test_request_approve_and_distribute(world):
    async def go():
        async with client(world["app"], FACU_IP) as facu, client(world["app"], ALEJO_IP) as alejo:
            r = await facu.post("/api/access/request", json={})
            me = (await facu.get("/api/whoami")).json()
            again = await facu.post("/api/access/request", json={"user": "facundo"})   # lo reemplaza
            noadmin = await facu.get("/api/access/requests")
            lst = (await alejo.get("/api/access/requests")).json()["requests"]
            ok = await alejo.post(f"/api/access/requests/{lst[0]['id']}/approve", json={"role": "user"})
            me2 = (await facu.get("/api/whoami")).json()
            dup = await facu.post("/api/access/request", json={})
            return r, me, again, noadmin, lst, ok, me2, dup
    r, me, again, noadmin, lst, ok, me2, dup = run(go())
    assert r.status_code == 200 and r.json()["request"]["user"] == "facu"
    assert me["request"]["state"] == "pending" and me["user"] is None
    assert again.json()["request"]["user"] == "facundo" and len(lst) == 1
    assert noadmin.status_code == 401
    body = ok.json()
    assert body["user"] == "facundo" and body["pushed"]["pi1"]["ok"] is True
    assert me2["user"] == "facundo" and me2["role"] == "user" and me2["request"] is None
    assert dup.status_code == 409 and dup.json()["detail"]["error"] == "has_user"
    # el users.json del master y el del bench: el usuario nuevo, con su login y sin clave
    for doc in (master_doc(world), json.loads(paths.users_file().read_text())):
        assert doc["users"]["facundo"] == {"role": "user", "name": "Facu", "tailscale": ["facu@sensify.com"]}
        assert doc["version"] == 3


def test_request_validation_and_reject(world):
    async def go():
        async with client(world["app"], "192.168.1.9") as lan, client(world["app"], FACU_IP) as facu, \
                client(world["app"], ALEJO_IP) as alejo:
            no_ts = await lan.post("/api/access/request", json={})
            bad = await facu.post("/api/access/request", json={"user": "Mal Nombre"})
            taken = await facu.post("/api/access/request", json={"user": "alejo"})
            r = (await facu.post("/api/access/request", json={})).json()["request"]
            rej = await alejo.post(f"/api/access/requests/{r['id']}/reject")
            me = (await facu.get("/api/whoami")).json()
            twice = await alejo.post(f"/api/access/requests/{r['id']}/approve", json={})
            return no_ts, bad, taken, rej, me, twice
    no_ts, bad, taken, rej, me, twice = run(go())
    assert no_ts.status_code == 400 and no_ts.json()["detail"]["error"] == "no_tailscale"
    assert bad.status_code == 400
    assert taken.status_code == 409 and "probá facu" in taken.json()["detail"]["message"]
    assert rej.status_code == 200 and me["request"]["state"] == "rejected"
    assert twice.status_code == 404


def test_admin_manages_users(world):
    async def go():
        async with client(world["app"], ALEJO_IP) as alejo, client(world["app"], FACU_IP) as facu:
            r = (await facu.post("/api/access/request", json={})).json()["request"]
            await alejo.post(f"/api/access/requests/{r['id']}/approve", json={})
            role = await alejo.post("/api/users/facu/role", json={"role": "admin"})
            key = await alejo.post("/api/users/facu/reset-key")
            mode = await alejo.post("/api/users/mode", json={"mode": "required"})
            master_role = await alejo.post("/api/users/facu/role", json={"role": "master"})
            self_demote = await alejo.post("/api/users/alejo/role", json={"role": "user"})
            users = (await alejo.get("/api/users")).json()
            gone = await facu.delete("/api/users/alejo")          # facu ya es admin: puede
            return role, key, mode, master_role, self_demote, users, gone
    role, key, mode, master_role, self_demote, users, gone = run(go())
    assert role.status_code == 200 and key.json()["key"] and mode.status_code == 200
    assert master_role.status_code == 400 and self_demote.status_code == 409
    assert users["users"]["facu"]["role"] == "admin" and users["mode"] == "required" and "key_sha256" not in json.dumps(users)
    assert users["sync"][0]["bench"] == "pi1"
    assert gone.status_code == 200
    bench = json.loads(paths.users_file().read_text())
    assert "alejo" not in bench["users"] and bench["mode"] == "required"
    assert bench["users"]["facu"]["key_sha256"] == common.hash_user_key(key.json()["key"])


def test_proxy_speaks_on_behalf_of_the_person(world):
    """La persona que el master reconoce por Tailscale llega al bench como ella (On-Behalf con la credencial del
    master); los headers de identidad que mande un navegador no pasan; con su propio Authorization, el suyo."""
    runstate.write("ttyUSB0", {"mac": "AA:BB:CC:DD:EE:FF", "state": "monitoring"})

    async def go():
        async with client(world["app"], ALEJO_IP) as alejo, client(world["app"], FACU_IP) as facu:
            r = await alejo.post("/bench/pi1/api/device/ttyUSB0/reserve", json={"ttl_s": 60},
                                 headers={"X-Espbench-Agent": "ui"})
            w = (await alejo.get("/bench/pi1/api/whoami")).json()
            forged = await facu.post("/bench/pi1/api/device/ttyUSB0/release", json={},
                                     headers={"X-Espbench-On-Behalf": "alejo",
                                              "Tailscale-User-Login": "alejo@sensify.com"})
            return r, w, forged
    r, w, forged = run(go())
    assert r.status_code == 200, r.text
    assert locks.read("ttyUSB0").user == "alejo/ui"
    assert (w["principal"], w["via"]) == ("alejo", "master")
    assert forged.status_code == 400                             # facu no tiene usuario: anónimo, sin par
    assert locks.read("ttyUSB0").user == "alejo/ui"


def test_reconcile_pushes_to_benches_behind_and_bumps_over_ones_ahead(world):
    app, cache = world["app"], world["cache"]
    people = app.state.people
    doc = master_doc(world)
    # un bench atrasado (sin users.json) y la versión del bench pi1 que el cache cree vieja
    paths.users_file().unlink()
    cache.update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config", ok=True,
                        users=None)])
    res = run(people.reconcile(force=True))
    assert res["pi1"]["ok"] and json.loads(paths.users_file().read_text())["version"] == doc["version"]
    assert run(people.reconcile()) == {}                         # hasta dentro de 10 min, nada
    # el bench tiene una versión mayor (su v12 de antes): el master pasa por encima y la reparte
    ahead = dict(doc, version=12)
    paths.users_file().write_text(json.dumps(ahead))
    cache.update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config", ok=True,
                        users={"mode": "optional", "version": 12})])
    out = run(people.push_all())
    assert out["pi1"]["ok"] and master_doc(world)["version"] == 13
    assert json.loads(paths.users_file().read_text())["version"] == 13


def test_push_to_a_bench_that_does_not_know_the_master(world):
    other, _ = common.users_change(common.empty_users_doc(), "add", "otro", "admin")
    paths.users_file().write_text(json.dumps(dict(other, version=1)))
    res = run(world["app"].state.people.push_all())
    assert res["pi1"]["ok"] is False and "import" in res["pi1"]["message"]


MASTER_IP = "100.70.248.48"     # la sensibox vista desde un bench: tag:bench + tag:benchmaster


def test_old_bench_adopts_the_master_users_json_by_its_tag(world, monkeypatch):
    """Europa (users.json v12, sin usuario master) y el master en v24: el push del master llega desde su IP de
    Tailscale, el bench ve tag:benchmaster en el whois y adopta. Si tenía una versión mayor, el master sube la suya
    por encima y la segunda vuelta entra. Desde otra IP (sin el tag) no adopta."""
    def bench_whois(ip):
        tags = {MASTER_IP: ["tag:bench", "tag:benchmaster"], BENCH_IP: ["tag:bench"]}.get(ip)
        return {"Node": {"ComputedName": "sensibox", "Tags": tags}, "UserProfile": {"LoginName": "tagged-devices"}} \
            if tags else None
    bench_ts = tsid.TailscaleIdentity(whois=bench_whois, self_ips=lambda: {"100.1.1.1"})
    monkeypatch.setattr(bench_auth, "tailscale", bench_ts)
    people = world["app"].state.people
    master = dict(master_doc(world), version=24)
    world["users_file"].write_text(json.dumps(master))
    europa, _ = common.users_change(common.empty_users_doc(), "add", "alejo", "admin")
    paths.users_file().write_text(json.dumps(dict(europa, version=12)))

    def via(ip):
        people.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app, client=(ip, 40000)))
    via(BENCH_IP)
    res = run(people.push_all())
    assert res["pi1"]["ok"] is False and "tag:benchmaster" in res["pi1"]["message"]
    via(MASTER_IP)
    res = run(people.push_all())
    assert res["pi1"]["ok"] and json.loads(paths.users_file().read_text())["version"] == 24
    # las lecturas del master por el proxy (api/users) ya andan con su credencial
    r = run(people.http.get("http://pi1:8080/api/users", headers={"Authorization": MASTER_AUTH}))
    assert r.status_code == 200 and "benchmaster" in r.json()["users"]
    # otro bench con una versión mayor (v30) y sin master: el master pasa por encima y adopta en la segunda vuelta
    paths.users_file().write_text(json.dumps(dict(europa, version=30)))
    world["cache"].update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config",
                                 ok=True, users={"mode": "optional", "version": 30})])
    res = run(people.push_all())
    assert res["pi1"]["ok"] and master_doc(world)["version"] == 31
    assert json.loads(paths.users_file().read_text())["version"] == 31


def test_ensure_adds_the_master_user_and_the_bootstrap_admin(tmp_path):
    users_file = tmp_path / "u.json"
    app = create_app(cache=BenchCache(scan=lambda: []), poll_s=0, users_file=users_file, master_auth=MASTER_AUTH,
                     tailscale=ts(), admin_login="Alejo@Sensify.com")
    people = app.state.people
    doc = people.ensure("Alejo@Sensify.com")
    assert doc["users"]["benchmaster"]["role"] == "master"
    assert doc["users"]["benchmaster"]["key_sha256"] == common.hash_user_key(MASTER_KEY)
    assert doc["users"]["alejo"] == {"role": "admin", "tailscale": ["alejo@sensify.com"]}
    assert people.ensure("alejo@sensify.com") is None            # ya está: no cambia nada


def test_master_login_with_tailscale_person(world):
    """Con login obligatorio, la API propia del master deja pasar a la persona con usuario por Tailscale."""
    doc = master_doc(world)
    doc, _ = common.users_change(doc, "mode", "required")
    world["users_file"].write_text(json.dumps(doc))

    async def go():
        async with client(world["app"], ALEJO_IP) as alejo, client(world["app"], FACU_IP) as facu:
            return (await alejo.get("/api/devices")).status_code, (await facu.get("/api/devices")).status_code, \
                (await facu.post("/api/access/request", json={})).status_code
    assert run(go()) == (200, 401, 200)                         # facu: sin usuario, pero puede pedir acceso


def test_whoami_with_a_key_that_no_longer_works_says_bad_key_and_who_you_are_by_tailscale(world):
    """Un navegador con una clave guardada de antes de D15 (alejo ya no tiene clave, solo Tailscale): whoami no la
    confunde con "sin usuario": 401 `bad_key` con quién es por Tailscale, para que auth.js la descarte y siga así."""
    async def go():
        async with client(world["app"], ALEJO_IP) as alejo, client(world["app"], "192.168.1.9") as lan:
            bad = await alejo.get("/api/whoami", headers={"Authorization": "Bearer alejo:clave-vieja"})
            clean = (await alejo.get("/api/whoami")).json()
            nobody = await lan.get("/api/whoami", headers={"Authorization": "Bearer alejo:clave-vieja"})
            return bad, clean, nobody
    bad, clean, nobody = run(go())
    d = bad.json()["detail"]
    assert bad.status_code == 401 and d["error"] == "bad_key" and d["tailscale_user"] == "alejo"
    assert d["tailscale"]["login"] == "alejo@sensify.com" and "sin clave" in d["message"]
    assert (clean["user"], clean["role"], clean["via"]) == ("alejo", "admin", "tailscale")
    nd = nobody.json()["detail"]
    assert nobody.status_code == 401 and nd["error"] == "bad_key" and nd["tailscale"] is None and nd["tailscale_user"] is None
