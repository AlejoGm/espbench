"""Cola de espera de bench-master (master/queue.py, spec bench-v3 §7.5, D11) contra el `server.api` real por ASGI:
el master retiene con un hold (rol scheduler) la primera placa libre que cumple, el que espera la reclama como él
(por Tailscale), un hold sin reclamar pasa al siguiente, la espera vence, el long-poll, y las rutas /api/queue con
el login del master. Necesita httpx (venv del master)."""
import asyncio
import dataclasses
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
from master import queue as mqueue  # noqa: E402
from master.app import BenchCache, create_app  # noqa: E402
from server import api as bench_api, locks, paths, runstate  # noqa: E402

MACS = {"ttyUSB0": "AA:BB:CC:DD:EE:01", "ttyUSB1": "AA:BB:CC:DD:EE:02"}


def run(coro):
    return asyncio.run(coro)


def serve(login):
    """Los headers de `tailscale serve`: el master los cree desde el propio nodo (el cliente de ASGI es 127.0.0.1)."""
    return {"Tailscale-User-Login": login, "Tailscale-User-Name": login.split("@")[0]}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Un bench real (server.api, por ASGI) con dos placas (una esp32-s3, otra esp32), users.json con alejo, facu y
    el scheduler del master; el master con la misma copia."""
    from server.device_registry import DevicesFile
    from tests.tailnet import Tailnet
    people = Tailnet(monkeypatch).write_users(alejo="user", facu="user", scheduler="scheduler")
    doc = people.doc
    (tmp_path / "master-users.json").write_text(json.dumps(doc))
    for tty, mac in MACS.items():
        log = paths.device_output_log(mac)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("2026-12-02 10:00:00.000 | INFO  | devicelog      | sesión 20261202_100000_1 tty=x\n")
        runstate.write(tty, {"mac": mac, "state": "monitoring", "log_path": str(log), "pid": os.getpid()})
        DevicesFile().update_device_key(mac, "placa-" + tty[-1])
    DevicesFile().set_meta(MACS["ttyUSB0"], "x", props={"chip": "esp32-s3"})
    DevicesFile().set_meta(MACS["ttyUSB1"], "x", props={"chip": "esp32"})
    cache = BenchCache(scan=lambda: [], now=lambda: "2026-12-02T10:00:00")
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))
    auth = dict(people.bearers)                 # el scheduler; las personas, por Tailscale (`people`)

    def sync():
        devs = [dict(dataclasses.asdict(bench_api.registry._build_device_info(t)), tty_name=t) for t in MACS]
        cache.update([Bench(name="pi1", url="http://pi1:8080", address="pi1", port=8080, source="config", ok=True,
                            devices=devs)])
    sync()
    clock = [time.time()]
    q = mqueue.Queue(cache, http, auth["scheduler"], now=lambda: clock[0], log=lambda m: None)
    return dict(cache=cache, http=http, auth=auth, people=people, sync=sync, queue=q, clock=clock,
                users_file=tmp_path / "master-users.json")


def test_filter_parse():
    assert mqueue.parse_filter("chip:esp32-s3 conectividad:lte") == [("chip", "esp32-s3"), ("conectividad", "lte")]
    assert mqueue.parse_filter("chip=esp32") == [("chip", "esp32")] and mqueue.parse_filter("") == []
    with pytest.raises(ValueError):
        mqueue.parse_filter("chip")


def test_hold_the_first_free_matching_board_and_claim(world):
    q, sync = world["queue"], world["sync"]
    locks.write("ttyUSB0", locks.Lock("facu", "~auth", int(time.time()) + 600, "AABBCCDDEE01"))
    sync()
    e = q.add("alejo/ci", "chip:esp32-s3")
    run(q.tick())
    assert e["state"] == "waiting"                                        # la única s3 está tomada
    locks.remove("ttyUSB0")
    sync()
    run(q.tick())
    assert e["state"] == "held" and e["hold"]["tty"] == "ttyUSB0"
    lock = locks.read("ttyUSB0")
    assert lock.hold and lock.user == "alejo/ci"
    # otro no la puede reservar; el que espera la reclama como él, por Tailscale
    with pytest.raises(bench_api.HTTPException):
        run(bench_api.device_reserve("ttyUSB0", {}, request=world["people"]["facu"]))
    run(bench_api.device_reserve("ttyUSB0", {"ttl_s": 900}, request=world["people"].req("alejo", "ci")))
    sync()
    run(q.tick())
    assert e["state"] == "claimed" and locks.read("ttyUSB0").kind is None


def test_unclaimed_hold_goes_to_the_next(world):
    q, sync, clock = world["queue"], world["sync"], world["clock"]
    a = q.add("alejo", "chip:esp32-s3")
    b = q.add("facu", "chip:esp32-s3")
    run(q.tick())
    assert (a["state"], b["state"]) == ("held", "waiting")                 # FIFO
    assert q.view(b)["position"] == 1
    clock[0] += mqueue.HOLD_S + 1
    locks.remove("ttyUSB0")                                               # el hold venció en el bench
    sync()
    run(q.tick())
    assert a["state"] == "missed" and b["state"] == "held" and locks.read("ttyUSB0").user == "facu"


def test_waiting_entry_expires_and_cancel_drops_the_hold(world):
    q, clock = world["queue"], world["clock"]
    e = q.add("alejo", "chip:esp32-c6", ttl_s=60)
    clock[0] += 61
    run(q.tick())
    assert e["state"] == "expired"
    held = q.add("alejo", "chip:esp32")
    run(q.tick())
    assert held["state"] == "held" and locks.read("ttyUSB1").hold
    run(q.cancel(held["id"]))
    assert locks.read("ttyUSB1") is None and held["id"] not in q.entries


def test_long_poll_returns_when_held(world):
    q, sync = world["queue"], world["sync"]

    async def go():
        e = q.add("alejo", "chip:esp32-s3")
        locks.write("ttyUSB0", locks.Lock("facu", "~auth", int(time.time()) + 600, "AABBCCDDEE01"))
        sync()
        await q.tick()
        waiter = asyncio.ensure_future(q.wait(e["id"], 5))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        locks.remove("ttyUSB0")
        sync()
        await q.tick()
        return await asyncio.wait_for(waiter, 3)
    assert run(go())["state"] == "held"


def test_queue_routes_with_the_master_login(world):
    """POST /api/queue con el login del master (el principal, con el agente); sin login 401; un scheduler no se
    encola; DELETE solo el dueño."""
    from server import tsid
    app = create_app(cache=world["cache"], poll_s=0, http=world["http"], users_file=world["users_file"],
                     scheduler_auth=world["auth"]["scheduler"],
                     tailscale=tsid.TailscaleIdentity(whois=lambda ip: None, self_ips=lambda: set()))
    a = world["auth"]

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8090") as c:
            anon = await c.post("/api/queue", json={"filter": "chip:esp32-s3"})
            sched = await c.post("/api/queue", json={}, headers={"Authorization": a["scheduler"]})
            r = await c.post("/api/queue", json={"filter": "chip:esp32-s3", "ttl_s": 600},
                             headers=dict(serve("alejo@sensify.com"), **{"X-Espbench-Agent": "ci"}))
            eid = r.json()["entry"]["id"]
            got = await c.get(f"/api/queue/{eid}?wait=1")
            lst = await c.get("/api/queue")
            other = await c.delete(f"/api/queue/{eid}", headers=serve("facu@sensify.com"))
            mine = await c.delete(f"/api/queue/{eid}", headers=serve("alejo@sensify.com"))
            return anon, sched, r, got, lst, other, mine
    anon, sched, r, got, lst, other, mine = run(go())
    assert anon.status_code == 401 and sched.status_code == 403
    e = r.json()["entry"]
    assert e["principal"] == "alejo/ci" and e["state"] == "held" and e["hold"]["tty"] == "ttyUSB0"   # libre: ya
    assert got.json()["entry"]["state"] == "held" and lst.json()["entries"][0]["id"] == e["id"]
    assert other.status_code == 403 and mine.status_code == 200
    assert locks.read("ttyUSB0") is None                                   # cancelar saca el hold


def test_scheduler_can_only_hold(world):
    """El rol scheduler (D11) pone y saca holds; no reserva, no escribe en la placa."""
    a = world["auth"]["scheduler"]
    with pytest.raises(bench_api.HTTPException) as e:
        run(bench_api.device_send("ttyUSB0", {"text": "x"}, authorization=a))
    assert e.value.status_code == 403
    run(bench_api.device_hold("ttyUSB0", {"principal": "alejo"}, authorization=a))
    assert run(bench_api.device_hold_drop("ttyUSB0", authorization=a))["user"] == "alejo"
