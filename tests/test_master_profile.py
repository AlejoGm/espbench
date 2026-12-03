"""El perfil de cada usuario en bench-master (master/profile.py, spec bench-v3 §11): GET/PATCH /api/me (nombre, avatar,
prefs), POST /api/me/reset-key, PATCH /api/users/{name}/profile (admin). name y avatar van al users.json (version+1,
se reparten al bench real por ASGI); prefs a user_prefs.json y no al users.json. Necesita httpx (venv del master);
Tailscale es falso (whois inyectable), como en test_master_people.py."""
import asyncio
import json
import pathlib
import re
import sys

import pytest

httpx = pytest.importorskip("httpx")

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

import common  # noqa: E402
from client.benches import Bench  # noqa: E402
from master import profile  # noqa: E402
from master.app import BenchCache, create_app  # noqa: E402
from server import api as bench_api, auth as bench_auth, paths, tsid  # noqa: E402

ME = "100.70.248.48"
ALEJO_IP, FACU_IP = "100.101.1.2", "100.101.1.3"
MASTER_KEY = "clave-del-master-0123456789abcdef"
MASTER_AUTH = f"Bearer benchmaster:{MASTER_KEY}"
JS = pathlib.Path(__file__).parent.parent / "remote" / "dashboard" / "espbench.js"


def whois(ip):
    return {ALEJO_IP: {"Node": {"Tags": []}, "UserProfile": {"LoginName": "alejo@sensify.com", "DisplayName": "Alejo"}},
            FACU_IP: {"Node": {"Tags": []}, "UserProfile": {"LoginName": "facu@sensify.com", "DisplayName": "Facu"}}}.get(ip)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Un bench real (server.api por ASGI) y el master con alejo (admin, Tailscale), facu (user, Tailscale) y ana
    (user, con clave)."""
    monkeypatch.setattr(bench_auth, "tailscale", tsid.DISABLED)
    doc, _ = common.users_change(common.empty_users_doc(), "add", "benchmaster", "master")
    doc["users"]["benchmaster"]["key_sha256"] = common.hash_user_key(MASTER_KEY)
    doc, _ = common.users_change(doc, "add", "alejo", "admin", tailscale=["alejo@sensify.com"], with_key=False)
    doc, _ = common.users_change(doc, "add", "facu", "user", tailscale=["facu@sensify.com"], with_key=False)
    doc, ana_key = common.users_change(doc, "add", "ana", "user")
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    users_file = tmp_path / "master-users.json"
    users_file.write_text(json.dumps(doc))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))
    cache = BenchCache(scan=lambda: [], now=lambda: "2026-12-03T10:00:00")
    cache.update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config", ok=True,
                        users={"mode": "optional", "version": doc["version"]})])
    app = create_app(cache=cache, poll_s=0, http=http, users_file=users_file, master_auth=MASTER_AUTH,
                     tailscale=tsid.TailscaleIdentity(whois=whois, self_ips=lambda: {ME}), allowed_hosts=None)
    return dict(app=app, users_file=users_file, version=doc["version"], ana=f"Bearer ana:{ana_key}")


def client(app, peer=ALEJO_IP, **kw):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(peer, 40000)), base_url="http://m:8090", **kw)


def master_doc(world):
    return json.loads(world["users_file"].read_text())


def bench_doc():
    return json.loads(paths.users_file().read_text())


def test_get_me_by_tailscale_and_by_key(world):
    async def go():
        async with client(world["app"]) as alejo, client(world["app"], "192.168.1.5",
                                                         headers={"Authorization": world["ana"]}) as ana, \
                client(world["app"], "192.168.1.5") as nobody:
            return (await alejo.get("/api/me")).json(), (await ana.get("/api/me")).json(), await nobody.get("/api/me")
    a, b, anon = run(go())
    assert (a["user"], a["role"], a["via"], a["tailscale"], a["has_key"]) == \
        ("alejo", "admin", "tailscale", ["alejo@sensify.com"], False)
    assert a["tailscale_now"]["login"] == "alejo@sensify.com"
    assert a["avatar"] is None and a["name"] is None and a["prefs"] == profile.DEFAULTS and a["prefs_saved"] is False
    assert (b["user"], b["via"], b["has_key"], b["tailscale"], b["tailscale_now"]) == ("ana", "key", True, [], None)
    assert anon.status_code == 401


def test_patch_me_name_and_avatar_go_to_users_json_and_reach_the_bench(world):
    async def go():
        async with client(world["app"], FACU_IP) as facu:
            r = await facu.patch("/api/me", json={"name": "  Facundo   G. ", "avatar": {"icon": "ufo", "color": 3}})
            same = await facu.patch("/api/me", json={"name": "Facundo G.", "avatar": {"icon": "ufo", "color": 3}})
            back = await facu.patch("/api/me", json={"avatar": None})
            return r, same, back
    r, same, back = run(go())
    body = r.json()
    assert r.status_code == 200 and body["changed"] is True and body["version"] == world["version"] + 1
    assert body["name"] == "Facundo G." and body["avatar"] == {"icon": "ufo", "color": 3}
    assert body["pushed"]["pi1"]["ok"] is True
    assert same.json()["changed"] is False and "pushed" not in same.json()          # nada cambió: sin versión nueva
    assert back.json()["avatar"] is None and back.json()["version"] == world["version"] + 2
    m, b = master_doc(world), bench_doc()
    assert m["users"]["facu"] == {"role": "user", "tailscale": ["facu@sensify.com"], "name": "Facundo G."}
    assert b["version"] == m["version"] == world["version"] + 2 and b["users"]["facu"]["name"] == "Facundo G."
    assert m["updated_by"] == "facu"


def test_avatar_reaches_the_bench_users_json(world):
    async def go():
        async with client(world["app"], FACU_IP) as facu:
            return await facu.patch("/api/me", json={"avatar": {"icon": "chess-knight", "color": 7}})
    assert run(go()).status_code == 200
    assert bench_doc()["users"]["facu"]["avatar"] == {"icon": "chess-knight", "color": 7}
    # el dashboard de la Pi lo lee de su /api/users (EB.setKnownUsers): sin hashes, con el avatar
    assert common.users_public(bench_doc())["users"]["facu"]["avatar"] == {"icon": "chess-knight", "color": 7}


@pytest.mark.parametrize("body,field", [
    ({"avatar": {"icon": "robot", "color": 1}}, "avatar.icon"),          # el robot es la marca de un agente
    ({"avatar": {"icon": "cat", "color": 8}}, "avatar.color"),
    ({"avatar": {"icon": "cat", "color": True}}, "avatar.color"),
    ({"avatar": {"icon": "cat"}}, "avatar.color"),
    ({"avatar": "cat"}, "avatar"),
    ({"name": "x" * 61}, "name"),
    ({"name": 3}, "name"),
    ({"prefs": {"view": "lista"}}, "prefs.view"),
    ({"prefs": {"range": 48}}, "prefs.range"),
    ({"prefs": {"range": True}}, "prefs.range"),
    ({"prefs": {"notify": {"panic": "si"}}}, "prefs.notify.panic"),
    ({"prefs": {"notify": {"flash": True}}}, "prefs.notify.flash"),
    ({"prefs": {"color": "rojo"}}, "prefs.color"),
])
def test_patch_me_validation(world, body, field):
    async def go():
        async with client(world["app"], FACU_IP) as facu:
            return await facu.patch("/api/me", json=body)
    r = run(go())
    assert r.status_code == 400 and field in r.json()["detail"]["message"]
    assert master_doc(world)["version"] == world["version"]                          # nada guardado


def test_prefs_are_per_user_in_their_own_file_and_not_in_users_json(world):
    async def go():
        async with client(world["app"], FACU_IP) as facu, client(world["app"]) as alejo:
            a = await facu.patch("/api/me", json={"prefs": {"theme": "dark", "view": "heat", "notify": {"on": True, "mine": True}}})
            b = await facu.patch("/api/me", json={"prefs": {"range": 168, "notify": {"silent": False}}})
            other = (await alejo.get("/api/me")).json()
            return a, b, other
    a, b, other = run(go())
    assert a.status_code == 200 and a.json()["changed"] is False and a.json()["prefs_saved"] is True
    p = b.json()["prefs"]
    assert (p["theme"], p["view"], p["range"]) == ("dark", "heat", 168)
    assert p["notify"] == dict(profile.DEFAULTS["notify"], on=True, mine=True, silent=False)
    assert other["prefs"] == profile.DEFAULTS                                         # las de alejo, intactas
    assert master_doc(world)["version"] == world["version"] and "prefs" not in json.dumps(master_doc(world))
    assert bench_doc()["version"] == world["version"]                                 # al bench no se repartió nada
    stored = json.loads((world["users_file"].parent / profile.PREFS_FILE).read_text())
    assert set(stored) == {"facu"} and stored["facu"]["view"] == "heat"
    assert oct((world["users_file"].parent / profile.PREFS_FILE).stat().st_mode & 0o777) == "0o600"


def test_prefs_file_tolerates_junk(world):
    (world["users_file"].parent / profile.PREFS_FILE).write_text(json.dumps(
        {"facu": {"view": "lista", "range": 168, "notify": {"panic": False, "raro": 1}, "x": 1}}))

    async def go():
        async with client(world["app"], FACU_IP) as facu:
            return (await facu.get("/api/me")).json()["prefs"]
    p = run(go())
    assert p["view"] == "cards" and p["range"] == 168 and p["notify"]["panic"] is False and "x" not in p


def test_reset_my_key(world):
    async def go():
        async with client(world["app"], FACU_IP) as facu, \
                client(world["app"], "192.168.1.5", headers={"Authorization": world["ana"], "X-Espbench-Agent": "ota"}) as agent:
            r = await facu.post("/api/me/reset-key")
            by_agent = await agent.post("/api/me/reset-key")
            return r, by_agent
    r, by_agent = run(go())
    key = r.json()["key"]
    assert r.status_code == 200 and r.json()["user"] == "facu" and r.json()["pushed"]["pi1"]["ok"]
    assert master_doc(world)["users"]["facu"]["key_sha256"] == common.hash_user_key(key)
    assert bench_doc()["users"]["facu"]["key_sha256"] == common.hash_user_key(key)
    assert by_agent.status_code == 409

    async def with_key():
        async with client(world["app"], "192.168.1.5", headers={"Authorization": f"Bearer facu:{key}"}) as c:
            return (await c.get("/api/me")).json()
    me = run(with_key())
    assert (me["user"], me["via"], me["has_key"]) == ("facu", "key", True)


def test_system_users_have_no_profile(world):
    async def go():
        async with client(world["app"], "192.168.1.5", headers={"Authorization": MASTER_AUTH}) as m:
            return await m.get("/api/me"), await m.post("/api/me/reset-key")
    a, b = run(go())
    assert a.status_code == 403 and b.status_code == 403


def test_admin_edits_name_and_avatar_of_others_only(world):
    async def go():
        async with client(world["app"]) as alejo, client(world["app"], FACU_IP) as facu:
            ok = await alejo.patch("/api/users/facu/profile", json={"name": "Facu", "avatar": {"icon": "paw", "color": 0}})
            prefs = await alejo.patch("/api/users/facu/profile", json={"prefs": {"view": "heat"}})
            missing = await alejo.patch("/api/users/nadie/profile", json={"name": "x"})
            bad = await alejo.patch("/api/users/facu/profile", json={"avatar": {"icon": "nope", "color": 0}})
            not_admin = await facu.patch("/api/users/alejo/profile", json={"name": "jaja"})
            return ok, prefs, missing, bad, not_admin
    ok, prefs, missing, bad, not_admin = run(go())
    assert ok.status_code == 200 and ok.json()["changed"] and ok.json()["pushed"]["pi1"]["ok"]
    assert master_doc(world)["users"]["facu"]["avatar"] == {"icon": "paw", "color": 0}
    assert master_doc(world)["updated_by"] == "alejo"
    assert prefs.status_code == 400 and missing.status_code == 404 and bad.status_code == 400
    assert not_admin.status_code == 403 and "name" not in master_doc(world)["users"]["alejo"]


def test_avatar_choices_match_the_dashboard():
    """master/profile.py AVATAR_CHOICES es copia de EB.AVATAR_CHOICES (espbench.js): el que valida y el que dibuja la
    grilla. Y los del automático (AVATAR_ICONS, el hash) son los primeros y no cambian de orden."""
    src = JS.read_text()
    icons = re.search(r"var AVATAR_ICONS = \[(.*?)\];", src, re.S).group(1)
    extra = re.search(r"var AVATAR_CHOICES = AVATAR_ICONS\.concat\(\[(.*?)\]\);", src, re.S).group(1)
    words = lambda s: re.findall(r"'([a-z0-9-]+)'", s)          # noqa: E731
    assert tuple(words(icons) + words(extra)) == profile.AVATAR_CHOICES
    assert words(icons)[:3] == ["cat", "dog", "fish"] and len(words(icons)) == 22
    assert "robot" not in profile.AVATAR_CHOICES and len(set(profile.AVATAR_CHOICES)) == len(profile.AVATAR_CHOICES)


def test_profile_page_is_served(world):
    async def go():
        async with client(world["app"]) as c:
            return await c.get("/perfil")
    r = run(go())
    assert r.status_code == 200 and "EBApp.profileEditor" in r.text and "/api/me/reset-key" in r.text
