"""F2 (docs/specs/bench-v3.md §5): sesiones de agente con lease (sessions.py, reloj inyectado), locks atados a la
sesión, el reaper, los endpoints /api/sessions, la reserva con sesión, el traspaso de la nota al liberar, y el lock
de espera de la cola (hold, D11) del lado del bench."""
import asyncio
import json
import pathlib
import sys
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi import HTTPException

import common
from server import api, events, locks, paths, runstate, sessions

MAC = "AA:BB:CC:DD:EE:FF"
SID = "20261202_100000_1"
T0 = 1_800_000_000.0


def run(coro):
    return asyncio.run(coro)


def err(e):
    return e.value.status_code, e.value.detail["error"]


def board(tty="ttyUSB0", mac=MAC):
    log = paths.device_output_log(mac)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(f"2026-12-02 10:00:00.000 | INFO  | devicelog      | sesión {SID} tty={tty}\n")
    runstate.write(tty, {"mac": mac, "state": "monitoring", "log_path": str(log)})


def board_events(mac=MAC):
    return events.read(paths.device_events_file(mac))


def users_file(**roles):
    doc = common.empty_users_doc()
    keys = {}
    for name, role in roles.items():
        doc, keys[name] = common.users_change(doc, "add", name, role)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    return {n: f"Bearer {n}:{k}" for n, k in keys.items()}


def req(agent=None, session=None, purpose=None):
    h = {}
    if agent:
        h["x-espbench-agent"] = agent
    if session:
        h["x-espbench-session"] = session
    if purpose:
        h["x-espbench-purpose"] = purpose
    return types.SimpleNamespace(headers=h, client=None)


# ---------- sessions.py ----------

def test_lease_alive_stale_dead():
    s = sessions.touch("sess-0001", "alejo/ota", purpose="OTA del PR 123", now=T0)
    assert s["principal"] == "alejo/ota" and s["lease_s"] == sessions.LEASE_S
    assert sessions.status(s, T0 + 60) == "alive"
    assert sessions.status(s, T0 + sessions.LEASE_S + 1) == "stale"
    assert sessions.status(s, T0 + sessions.LEASE_S + sessions.GRACE_S + 1) == "dead"
    v = sessions.view(s, T0 + sessions.LEASE_S + 60)
    assert v["status"] == "stale" and v["silent_s"] == sessions.LEASE_S + 60 and v["expires_in"] == sessions.GRACE_S - 60
    assert v["purpose"] == "OTA del PR 123"


def test_touch_is_a_heartbeat_and_belongs_to_one_principal():
    sessions.touch("sess-0001", "alejo/ota", now=T0)
    s = sessions.touch("sess-0001", "alejo/ota", now=T0 + 600)
    assert s["last_seen"] == T0 + 600 and s["created"] == T0
    with pytest.raises(sessions.SessionError) as e:
        sessions.touch("sess-0001", "alejo/otro", now=T0 + 601)
    assert e.value.error == "session_mismatch"
    with pytest.raises(sessions.SessionError) as e:                      # muerta: no revive
        sessions.touch("sess-0001", "alejo/ota", now=T0 + 600 + sessions.LEASE_S + sessions.GRACE_S + 1)
    assert e.value.error == "session_expired"
    with pytest.raises(sessions.SessionError):
        sessions.touch("../x", "alejo")


def test_keep_renews_a_stale_session():
    sessions.touch("sess-0001", "alejo/ota", now=T0)
    t = T0 + sessions.LEASE_S + 30
    s = sessions.keep("sess-0001", "alejo", now=t)
    assert sessions.status(s, t + 60) == "alive" and s["kept_by"] == "alejo"


def test_lock_with_session_dies_with_it_and_the_reaper_releases_it():
    """Una reserva hecha con sesión vence en su expires o cuando muere la sesión, lo que pase primero; el reaper la
    borra con un evento release reason lease_expired."""
    board()
    now = time.time()
    sessions.touch("sess-0001", "alejo/ota", now=now)
    locks.write("ttyUSB0", locks.Lock("alejo/ota", "~auth", int(now) + 24 * 3600, "AABBCCDDEEFF", "sess-0001"))
    assert locks.read("ttyUSB0", now + 60).session == "sess-0001"
    assert sessions.boards("sess-0001", now)[0]["tty"] == "ttyUSB0"
    dead = now + sessions.LEASE_S + sessions.GRACE_S + 1
    assert locks.read("ttyUSB0", dead) is None
    assert sessions.reap(now + 60) == []                               # viva: nada
    (r,) = sessions.reap(dead)
    assert r["released"] == ["ttyUSB0"] and sessions.get("sess-0001") is None
    assert not paths.lock_file("ttyUSB0").exists()
    rel = [e for e in board_events() if e["type"] == "release"][-1]["detail"]
    assert rel["reason"] == "lease_expired" and rel["session"] == "sess-0001" and rel["user"] == "alejo/ota"


def test_reaper_leaves_other_locks_alone():
    board()
    board("ttyUSB1", "AA:BB:CC:DD:EE:01")
    now = time.time()
    sessions.touch("sess-0001", "alejo/ota", now=now - 10_000)
    locks.write("ttyUSB0", locks.Lock("alejo/ota", "~auth", int(now) + 3600, "AABBCCDDEEFF", "sess-0001"))
    locks.write("ttyUSB1", locks.Lock("facu", "~auth", int(now) + 3600, "AABBCCDDEE01"))
    sessions.reap(now)
    assert not paths.lock_file("ttyUSB0").exists() and locks.read("ttyUSB1").user == "facu"


def test_lock_format_with_session_and_kind():
    for lock in (locks.Lock("alejo/ota", "~auth", 1900000000, "AABBCCDDEEFF", "sess-0001"),
                 locks.Lock("alejo", "~auth", 1900000000, None, "sess-0001"),
                 locks.Lock("alejo", "t0k", 1900000000, "AABBCCDDEEFF", None, "flash"),
                 locks.Lock("alejo", "~auth", 1900000000, "AABBCCDDEEFF", None, "hold")):
        assert locks.parse(locks.format_lock(lock)) == lock
    assert locks.format_lock(locks.Lock("a", "b", 1900000000, "AABBCCDDEEFF")) == "a:b:1900000000:AABBCCDDEEFF"
    assert not locks.Lock("a", "b", 1900000000, kind="flash").reservation
    assert locks.Lock("a", "b", 1900000000, kind="hold").reservation          # el hold bloquea como una reserva


# ---------- API ----------

def test_reserve_with_session_and_heartbeat():
    b = users_file(alejo="user")
    board()
    r = run(api.device_reserve("ttyUSB0", {"ttl_s": 600}, authorization=b["alejo"],
                               request=req("ota", "sess-0001", "OTA del PR 123")))
    assert r["session"] == "sess-0001" and locks.read("ttyUSB0").session == "sess-0001"
    s = sessions.get("sess-0001")
    assert s["principal"] == "alejo/ota" and s["purpose"] == "OTA del PR 123"
    ev = [e for e in board_events() if e["type"] == "reserve"][-1]["detail"]
    assert ev["session"] == "sess-0001"
    hb = run(api.session_heartbeat("sess-0001", {}, authorization=b["alejo"], request=req("ota")))
    assert hb["session"]["status"] == "alive" and hb["session"]["boards"][0]["tty"] == "ttyUSB0"
    with pytest.raises(HTTPException) as e:                                 # de otro principal
        run(api.session_heartbeat("sess-0001", {}, authorization=b["alejo"], request=req("otro")))
    assert err(e) == (409, "session_mismatch")


def test_list_keep_and_end_sessions():
    b = users_file(alejo="user", facu="user", jefa="admin")
    board()
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"], request=req("ota", "sess-0001")))
    run(api.session_heartbeat("sess-0002", {}, authorization=b["facu"], request=req("ci")))
    lst = run(api.list_sessions(authorization=b["alejo"]))["sessions"]
    assert {x["principal"] for x in lst} == {"alejo/ota", "facu/ci"}
    assert [x["principal"] for x in run(api.list_sessions(user="alejo", authorization=b["alejo"]))["sessions"]] == \
        ["alejo/ota"]
    with pytest.raises(HTTPException) as e:                                 # facu no mantiene lo de alejo
        run(api.session_keep("sess-0001", authorization=b["facu"]))
    assert err(e) == (403, "forbidden")
    assert run(api.session_keep("sess-0001", authorization=b["alejo"]))["session"]["kept_by"] == "alejo"
    with pytest.raises(HTTPException) as e:
        run(api.session_end("sess-0001", authorization=b["facu"]))
    assert err(e) == (403, "forbidden")
    r = run(api.session_end("sess-0001", authorization=b["alejo"]))         # el dueño suelta lo de su agente
    assert r["released"] == ["ttyUSB0"] and locks.read("ttyUSB0") is None and sessions.get("sess-0001") is None
    rel = [e for e in board_events() if e["type"] == "release"][-1]["detail"]
    assert rel["reason"] == "session_end" and rel["by_user"] == "alejo"
    assert run(api.session_end("sess-0002", authorization=b["jefa"]))["ok"]  # un admin también


def test_release_hands_off_the_note():
    from server.device_registry import DevicesFile
    b = users_file(alejo="user")
    board()
    DevicesFile().update_device_key(MAC, "placa-1")
    DevicesFile().set_meta(MAC, "alejo", note="OTA a medias")
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    r = run(api.device_release("ttyUSB0", {"handoff_note": "queda con fw 1.2"}, authorization=b["alejo"]))
    assert r["note"] == "queda con fw 1.2"
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    assert run(api.device_release("ttyUSB0", {"handoff_note": None}, authorization=b["alejo"]))["note"] is None
    notes = [e["detail"] for e in board_events() if e["type"] == "note"]
    assert notes[-1]["handoff"] is True and notes[-1]["text"] is None
    DevicesFile().set_meta(MAC, "alejo", note="sigue")
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    r = run(api.device_release("ttyUSB0", {}, authorization=b["alejo"]))      # sin handoff_note: la nota queda
    assert "note" not in r and DevicesFile().get_all()[MAC]["note"] == "sigue"


def test_hold_by_the_scheduler_and_claim():
    """D11: el master (rol scheduler) retiene la placa para el primero de la cola; nadie más la reserva ni le
    escribe; el principal que espera (o su usuario) la reclama con /reserve."""
    b = users_file(alejo="user", facu="user", master="scheduler")
    board()
    with pytest.raises(HTTPException) as e:                                 # un user no pone holds
        run(api.device_hold("ttyUSB0", {"principal": "alejo"}, authorization=b["alejo"]))
    assert err(e) == (403, "forbidden")
    with pytest.raises(HTTPException) as e:                                 # el scheduler no reserva
        run(api.device_reserve("ttyUSB0", {}, authorization=b["master"]))
    assert err(e) == (403, "forbidden")
    r = run(api.device_hold("ttyUSB0", {"principal": "alejo/ci", "ttl_s": 300, "queue": "q1"}, authorization=b["master"]))
    lock = locks.read("ttyUSB0")
    assert r["user"] == "alejo/ci" and lock.hold and lock.reservation
    ev = [e for e in board_events() if e["type"] == "hold"][-1]["detail"]
    assert ev["user"] == "alejo/ci" and ev["by"] == "master" and ev["queue"] == "q1"
    with pytest.raises(HTTPException) as e:
        run(api.device_reserve("ttyUSB0", {}, authorization=b["facu"]))
    assert err(e) == (409, "locked") and "espera" in e.value.detail["message"]
    with pytest.raises(HTTPException) as e:
        run(api.device_send("ttyUSB0", {"text": "x"}, authorization=b["facu"]))
    assert err(e) == (423, "locked")
    with pytest.raises(HTTPException) as e:                                 # ya tiene lock
        run(api.device_hold("ttyUSB0", {"principal": "facu"}, authorization=b["master"]))
    assert err(e) == (409, "locked")
    r = run(api.device_reserve("ttyUSB0", {"ttl_s": 900}, authorization=b["alejo"], request=req("ci")))
    lock = locks.read("ttyUSB0")
    assert r["user"] == "alejo/ci" and lock.kind is None and lock.expires > time.time() + 800
    assert [e for e in board_events() if e["type"] == "reserve"][-1]["detail"]["claimed_hold"] is True
    assert run(api.device_hold_drop("ttyUSB0", authorization=b["master"]))["message"] == "no había hold"


def test_hold_validation_and_drop():
    b = users_file(master="scheduler")
    board()
    for body in ({"principal": "Mal"}, {"principal": "alejo", "ttl_s": 600}, {"principal": "alejo/Mal Agente"}):
        with pytest.raises(HTTPException) as e:
            run(api.device_hold("ttyUSB0", body, authorization=b["master"]))
        assert e.value.status_code == 400
    run(api.device_hold("ttyUSB0", {"principal": "alejo"}, authorization=b["master"]))
    assert run(api.device_hold_drop("ttyUSB0", authorization=b["master"]))["user"] == "alejo"
    assert locks.read("ttyUSB0") is None


def test_devices_show_kind_and_session():
    b = users_file(alejo="user")
    board()
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"], request=req("ota", "sess-0001")))
    import dataclasses
    d = dataclasses.asdict(api.registry._build_device_info("ttyUSB0"))
    assert d["lock_kind"] == "reservation" and d["lock_session"] == "sess-0001" and d["lock_user"] == "alejo/ota"


def test_read_middleware_touches_the_session():
    b = users_file(alejo="user")
    inner_calls = []

    async def inner(scope, receive, send):
        inner_calls.append(scope["path"])
    mw = api._RequireLogin(inner)
    scope = {"type": "http", "method": "GET", "path": "/api/devices", "query_string": b"",
             "headers": [(b"authorization", b["alejo"].encode()), (b"x-espbench-agent", b"ota"),
                         (b"x-espbench-session", b"sess-0009")]}

    async def nop(*a):
        return {"type": "http.request"}
    run(mw(scope, nop, nop))
    assert inner_calls == ["/api/devices"] and sessions.get("sess-0009")["principal"] == "alejo/ota"
