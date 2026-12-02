"""Archivo de bench-master (master/archive.py; spec bench-v3 §6.6–6.8 y §7.1).

Contra benchsim por uvicorn (la API del archivo de verdad; el ack lanza cleanup.py de verdad, sin sudo) con un
transporte httpx que solo mira y, donde hace falta, rompe en el borde (sha distinto, bench que se cae a mitad de un
archivo). Reloj y sleep del archiver falsos: `tick()` es una vuelta. Necesita httpx (venv del master).
"""
import base64
import gzip
import hashlib
import json
import os
import pathlib
import sys
import time

import pytest

httpx = pytest.importorskip("httpx")

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi.testclient import TestClient  # noqa: E402

from client.benches import Bench  # noqa: E402
from master import archive  # noqa: E402
from master.app import BenchCache, create_app  # noqa: E402
from server import events, paths  # noqa: E402
from server.device_log import DeviceLog  # noqa: E402
from tests import benchsim  # noqa: E402

MAC = "AA:BB:CC:DD:EE:01"
HOME = "AABBCCDDEE01"
MAC2 = "AABBCCDDEE02"
BENCH_ID = "dc:a6:32:00:00:01"
OLD = time.time() - 5 * 86400


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class Wire(httpx.BaseTransport):
    """El transporte del archiver: anota cada pedido y deja que un `hook` conteste en lugar del bench."""

    def __init__(self):
        self.inner = httpx.HTTPTransport()
        self.calls = []
        self.hook = None

    def handle_request(self, request):
        self.calls.append((request.method, request.url.path, dict(request.url.params)))
        if self.hook is not None:
            r = self.hook(request)
            if r is not None:
                return r
        return self.inner.handle_request(request)

    def paths(self, path):
        return [p for m, u, p in self.calls if u == path]


class Env:
    def __init__(self, sim, tmp_path):
        self.sim = sim
        self.url = f"http://{sim.host}"
        self.cache = BenchCache(scan=None)
        self.wire = Wire()
        self.clock = Clock()
        self.sleeps = []
        self.root = tmp_path / "archive"
        self.arch = archive.Archiver(self.root, self.cache, client=httpx.Client(transport=self.wire),
                                     now=self.clock, sleep=self.sleeps.append, poll_s=0, log=lambda m: None)
        self.refresh()

    def devices(self):
        return httpx.get(self.url + "/api/devices").json()

    def refresh(self, devices=None, ok=True):
        port = int(self.sim.host.rsplit(":", 1)[1])
        self.cache.update([Bench(name="sim", url=self.url, address="127.0.0.1", port=port, source="config",
                                 ok=ok, devices=devices if devices is not None else self.devices(), id=BENCH_ID)])

    def tick(self, advance=0.0):
        self.clock.t += advance
        self.wire.calls.clear()
        self.arch.tick()

    def state(self):
        return archive.read_json(self.root / "benches" / "DCA632000001" / "state.json")


@pytest.fixture
def env(tmp_path):
    with benchsim.Bench(server="uvicorn") as sim:
        yield Env(sim, tmp_path)


def bench_home():
    return paths.devices_dir() / HOME


def put(p: pathlib.Path, data: bytes, mtime: float = OLD) -> pathlib.Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (mtime, mtime))
    return p


def make_job(name: str, mtime: float = OLD) -> pathlib.Path:
    d = paths.device_jobs_dir(MAC) / name
    for f in ("job.log", "result.json", "firmware.elf"):
        put(d / f, f"{name} {f}".encode() if f != "result.json" else json.dumps({"ok": True, "user": "x"}).encode(),
            mtime)
    os.utime(d, (mtime, mtime))
    return d


def complete(data: bytes) -> bytes:
    return data[:data.rfind(b"\n") + 1]


def two_closed_sessions(env):
    board = env.sim.add_board(mac=MAC, key="medidor-a")
    board.serial("I (1) app: primera sesion\r\n")
    board.replug()
    board.wait_prompt()
    board.serial("I (1) app: segunda sesion\r\n")
    board.replug()
    board.wait_prompt()
    closed = sorted(bench_home().glob("output_*.log"))
    assert len(closed) == 2
    board.mtimes = {p.name: p.stat().st_mtime for p in closed}
    return board, {p.name: p.read_bytes() for p in closed}


# ---------- pull completo ----------

def test_full_pull_archives_closed_files_jobs_live_and_events_then_acks(env):
    board, closed = two_closed_sessions(env)
    old_job, new_job = make_job("job_20261110_100000", OLD - 10), make_job("job_20261111_100000")
    env.refresh()
    env.tick()
    sessions = env.root / "devices" / HOME / "sessions"
    for name, data in closed.items():
        assert gzip.decompress((sessions / f"sim__{name}.gz").read_bytes()) == data
    for job in (old_job, new_job):
        got = env.root / "devices" / HOME / "jobs" / f"sim__{job.name}"
        assert sorted(p.name for p in got.iterdir()) == ["firmware.elf", "job.log", "result.json"]
        assert (got / "job.log").read_bytes() == f"{job.name} job.log".encode()
    live = env.root / "devices" / HOME / "live" / "sim__output.log"
    assert live.read_bytes() == complete((bench_home() / "output.log").read_bytes())
    evs = env.root / "devices" / HOME / "events" / "sim.jsonl"
    assert evs.read_bytes() == complete((bench_home() / "events.jsonl").read_bytes())
    # ack → el bench borró lo respaldado, salvo el último cerrado y el último job
    first, last = sorted(closed)
    assert not (bench_home() / first).exists() and (bench_home() / last).exists()
    assert not old_job.exists() and new_job.exists()
    acked = archive.read_json(paths.archive_acked_file())["items"]
    assert set(acked) >= {f"devices/{HOME}/{n}" for n in closed}
    # todo verificado: lo que se ackeó tiene el sha256 de lo que se guardó
    for n, data in closed.items():
        assert acked[f"devices/{HOME}/{n}"]["sha256"] == hashlib.sha256(data).hexdigest()
    st = env.state()
    assert st["seq"] >= 8 and st["queue"] == [] and st["slug"] == "sim" and st["last_error"] is None
    meta = archive.read_json(env.root / "devices" / HOME / "meta.json")
    assert meta["device_key"] == "medidor-a" and meta["benches"]["sim"]["tty_name"] == "ttyUSB0"
    assert (env.root / "benches" / "DCA632000001" / "devices.json").exists()
    # el gzip conserva la fecha del original (la retención va por ella)
    assert (sessions / f"sim__{first}.gz").stat().st_mtime == board.mtimes[first]
    # la vuelta siguiente no vuelve a bajar nada (seq)
    env.tick(60)
    assert env.wire.paths("/api/archive/file") == [] and env.wire.paths("/api/archive/manifest")[0]["since"] == \
        str(st["seq"])


def test_transfers_are_throttled_to_the_rate(env):
    two_closed_sessions(env)
    env.arch.rate = 1000                                   # bytes/s: que se note
    env.refresh()
    env.tick()
    assert env.sleeps and sum(env.sleeps) > 1


# ---------- tail incremental y rotación ----------

def _seglog():
    log = DeviceLog("ttyUSB9", autoflush=False, segment_bytes=700)
    log.adopt(MAC2)
    return log


def test_tail_is_incremental_and_follows_the_segment_rotation(env):
    log = _seglog()
    log.write_serial(b"uno\n")
    env.tick()
    live = env.root / "devices" / MAC2 / "live" / "sim__output.log"
    first = live.read_bytes()
    assert first == complete(log.path.read_bytes())
    log.write_serial(b"dos\n")
    env.tick(60)                                           # sin novedades ni 1 h: no se pide
    assert not [p for p in env.wire.paths("/api/archive/tail") if p["path"].startswith(f"devices/{MAC2}")]
    env.tick(3600)
    tails = [p for p in env.wire.paths("/api/archive/tail") if p["path"] == f"devices/{MAC2}/output.log"]
    assert tails[0]["offset"] == str(len(first))           # retoma por offset, no desde el principio
    assert live.read_bytes() == complete(log.path.read_bytes())
    sid = log.session_id
    i = 0
    while log.segment == 0:
        log.write_serial(f"linea {i} {'w' * 40}\n".encode())
        i += 1
    seg0 = bench_home().with_name(MAC2) / f"output_{sid}_0.log"
    env.arch.bytes_per_tick = 0                             # el manifest no llega a bajarlo: lo baja el tail
    env.tick(3600)
    gz = env.root / "devices" / MAC2 / "sessions" / f"sim__output_{sid}_0.log.gz"
    assert gzip.decompress(gz.read_bytes()) == seg0.read_bytes()
    assert live.read_bytes() == complete(log.path.read_bytes())
    assert events.read_log_id(live) == (sid, 1)
    assert env.state()["live"][MAC2]["segment"] == 1
    tails = [p for p in env.wire.paths("/api/archive/tail") if p["path"] == f"devices/{MAC2}/output.log"]
    assert tails[0]["session"] == sid and tails[0]["segment"] == "0" and tails[1]["offset"] == "0"
    log.close()


def test_rotation_when_the_closed_segment_is_gone_keeps_the_partial_copy(env):
    log = _seglog()
    log.write_serial(b"parcial\n")
    env.tick()
    sid = log.session_id
    while log.segment == 0:
        log.write_serial(b"x" * 60 + b"\n")
    (paths.devices_dir() / MAC2 / f"output_{sid}_0.log").unlink()      # borrado en el bench (disco lleno)
    env.tick(3600)
    partial = env.root / "devices" / MAC2 / "sessions" / f"sim__output_{sid}_0.partial.log.gz"
    assert gzip.decompress(partial.read_bytes()).endswith(b"> parcial\n")
    log.close()


# ---------- sha distinto, bench que se cae ----------

def test_sha256_mismatch_is_not_saved_nor_acked(env):
    two_closed_sessions(env)
    env.refresh()

    def corrupt(request):
        if request.url.path == "/api/archive/file" and "output_" in request.url.params.get("path", ""):
            return httpx.Response(200, content=b"no es lo que se indexo\n")
    env.wire.hook = corrupt
    env.tick()
    sessions = env.root / "devices" / HOME / "sessions"
    assert not list(sessions.glob("*.gz")) and not list(sessions.glob("*.part"))
    assert not any("output_" in p for p in archive.read_json(paths.archive_acked_file()).get("items", {}))
    assert len(sorted(bench_home().glob("output_*.log"))) == 2       # el bench no borró nada
    q = [it for it in env.state()["queue"] if "output_" in it["path"]]
    assert len(q) == 2 and all(it["mismatch"] == 1 for it in q)
    for _ in range(archive.MISMATCH_RETRIES - 1):
        env.tick(60)
    assert not [it for it in env.state()["queue"] if "output_" in it["path"]]   # se deja (el bench lo rehashea)
    env.wire.hook = None


class _Cut(httpx.SyncByteStream):
    def __iter__(self):
        yield b"2026-11-20 10:00:00.000 | INFO  | devicelog | sesi"
        raise httpx.ReadError("conexión cortada")


def test_bench_that_drops_mid_file_backs_off_and_resumes_by_seq(env, tmp_path):
    board, closed = two_closed_sessions(env)
    env.refresh()
    env.wire.hook = lambda r: httpx.Response(200, stream=_Cut()) if r.url.path == "/api/archive/file" else None
    env.tick()
    st = env.state()
    sessions = env.root / "devices" / HOME / "sessions"
    assert not sessions.exists() or not list(sessions.glob("*"))               # ni el .part queda
    assert st["fails"] == 1 and "ReadError" in st["last_error"] and st["next_try"] > env.clock.t
    assert len(st["queue"]) == 2
    env.wire.hook = None
    env.tick(30)                                           # en backoff: no se pide nada
    assert env.wire.calls == []
    # master reiniciado: otro Archiver con el mismo directorio retoma (cola y seq de state.json)
    env.arch = archive.Archiver(env.root, env.cache, client=httpx.Client(transport=env.wire), now=env.clock,
                                sleep=env.sleeps.append, poll_s=0, log=lambda m: None)
    env.tick(60)
    for name, data in closed.items():
        assert gzip.decompress((sessions / f"sim__{name}.gz").read_bytes()) == data
    assert env.wire.paths("/api/archive/manifest")[0]["since"] == str(st["seq"])
    assert env.state()["fails"] == 0 and env.state()["queue"] == []


# ---------- cuándo pide (D10) ----------

def test_paused_while_a_board_is_flashing_or_running_tests(env):
    board = env.sim.add_board(mac=MAC)
    devs = env.devices()
    env.refresh([dict(devs[0], state="flashing")])
    env.tick()
    assert env.wire.calls == [] and env.arch.status()["benches"][0]["status"] == "paused"
    assert "flashing" in env.arch.status()["benches"][0]["paused"]
    env.refresh([dict(devs[0], test={"status": "running"})])
    env.tick(60)
    assert env.wire.calls == []
    env.refresh(devs)
    env.tick(60)
    assert env.wire.paths("/api/archive/manifest")
    board.close()


def test_novelty_pulls_right_away_at_most_every_10_minutes(env):
    board = env.sim.add_board(mac=MAC)
    devs = env.devices()
    env.refresh(devs)
    env.tick()                                             # primera vez: todo
    live = env.root / "devices" / HOME / "live" / "sim__output.log"

    def tails():
        return [p for p in env.wire.paths("/api/archive/tail") if p["path"] == f"devices/{HOME}/output.log"]

    def novelty(n):
        d = dict(devs[0], health={**(devs[0].get("health") or {}), "panics": n})
        env.refresh([d])

    env.tick(60)
    assert tails() == []                                   # sin novedades: espera la hora
    board.serial("Guru Meditation Error: Core  0 panic'ed (LoadProhibited)\r\n")
    novelty(1)
    env.tick(60)
    assert len(tails()) == 1 and b"Guru Meditation" in live.read_bytes()
    novelty(2)
    env.tick(120)                                          # otra novedad a los 2 min: espera
    assert tails() == []
    env.tick(480)                                          # 10 min desde el último pull por novedad
    assert len(tails()) == 1
    env.tick(60)
    assert tails() == []
    board.close()


def test_offline_bench_is_skipped(env):
    env.sim.add_board(mac=MAC)
    env.refresh(ok=True)
    env.cache.update([])                                   # ya no aparece: offline
    env.tick()
    assert env.wire.calls == [] and env.arch.status()["benches"][0]["status"] == "offline"


def test_auth_header_from_file(env, tmp_path):
    env.sim.add_board(mac=MAC)
    paths.api_token_file().write_text("s3cret\n")
    env.refresh()
    env.tick()
    assert "401" in env.state()["last_error"]
    auth = tmp_path / "auth"
    auth.write_text("Bearer s3cret\n")
    env.arch.auth_file = str(auth)
    env.tick(3600)
    assert env.state()["last_error"] is None and env.state()["last_pull"]
    assert (env.root / "devices" / HOME / "live" / "sim__output.log").stat().st_size > 0


# ---------- retención ----------

def test_retention_removes_old_sessions_and_jobs_only(tmp_path):
    root = tmp_path / "archive"
    old, new = time.time() - 200 * 86400, time.time() - 10 * 86400
    d = root / "devices" / HOME
    put(d / "sessions" / "sim__output_20260101_000000_1.log.gz", b"x", old)
    keep = put(d / "sessions" / "sim__output_20261101_000000_1.log.gz", b"x", new)
    put(d / "jobs" / "sim__job_20260101_000000" / "job.log", b"x", old)
    os.utime(d / "jobs" / "sim__job_20260101_000000", (old, old))
    keep_job = put(d / "jobs" / "sim__job_20261101_000000" / "job.log", b"x", new)
    live = put(d / "live" / "sim__output.log", b"x", old)
    evs = put(d / "events" / "sim.jsonl", b"x", old)
    a = archive.Archiver(root, BenchCache(scan=None), days=180, log=lambda m: None)
    assert a.retention()["removed"] == 2
    assert keep.exists() and keep_job.exists() and live.exists() and evs.exists()
    assert not (d / "jobs" / "sim__job_20260101_000000").exists()


# ---------- lectura offline (§7.1) ----------

def _strip(body):
    return {k: v for k, v in body.items() if k not in ("server_time", "session_ended")}


def test_offline_bench_history_has_the_same_shape_as_the_bench(env):
    board, closed = two_closed_sessions(env)
    make_job("job_20261111_100000")
    board.serial("I (2) app: antes de caerse\r\n")
    time.sleep(0.1)
    env.refresh()
    env.tick()
    b = env.url
    sess_bench = httpx.get(b + f"/api/device/ttyUSB0/sessions").json()
    jobs_bench = httpx.get(b + f"/api/device/ttyUSB0/jobs").json()
    evs_bench = httpx.get(b + f"/api/board/{HOME}/events", params={"limit": 50, "counts": 1}).json()
    log_bench = httpx.get(b + f"/api/board/medidor-a/log", params={"since": "session", "max_lines": 500}).json()
    cur = [e for e in evs_bench["events"] if e["type"] == "boot"][-1]["cursor"]     # de la sesión en curso
    around_bench = httpx.get(b + f"/api/board/{HOME}/log", params={"around": cur}).json()

    env.cache.update([])                                    # el bench se cae: offline con su último snapshot
    app = create_app(cache=env.cache, poll_s=0, allowed_hosts=None, archiver=env.arch)
    with TestClient(app) as c:
        r = c.get(f"/bench/sim/api/board/{HOME}/events", params={"limit": 50, "counts": 1})
        assert r.headers["x-espbench-source"] == "archive" and r.headers["x-espbench-archived-at"]
        assert _strip(r.json()) == _strip(evs_bench)
        r = c.get("/bench/sim/api/board/medidor-a/log", params={"since": "session", "max_lines": 500})
        assert _strip(r.json()) == _strip(log_bench) and r.json()["session_ended"] is True
        assert _strip(c.get(f"/bench/sim/api/board/{HOME}/log", params={"around": cur}).json()) == \
            _strip(around_bench)
        # sesiones: las del bench (y además las que el bench ya borró por el ack)
        arch = {s["name"]: s for s in c.get("/bench/sim/api/device/ttyUSB0/sessions").json()}
        keys = ("name", "size", "current", "session", "segment")
        for s in sess_bench:
            assert {k: arch[s["name"]][k] for k in keys} == {k: s[k] for k in keys}
        assert set(closed) <= set(arch)
        first = sorted(closed)[0]                            # borrado en el bench: solo el archivo lo tiene
        assert c.get(f"/bench/sim/api/device/ttyUSB0/sessions/{first}").text == closed[first].decode()
        assert c.get("/bench/sim/api/device/ttyUSB0/jobs").json() == jobs_bench
        assert c.get("/bench/sim/api/device/ttyUSB0/jobs/job_20261111_100000/log").text == \
            "job_20261111_100000 job.log"
        # un rango que empieza en la sesión que el bench ya borró
        old_sid = first[len("output_"):-len(".log")]
        r = c.get(f"/bench/sim/api/board/{HOME}/log", params={"since": f"c:{old_sid}:0"})
        assert r.status_code == 200 and any("primera sesion" in l for l in r.json()["lines"])
        assert c.get(f"/bench/sim/api/board/nadie/events").status_code == 404
        # lo que no es historial sigue yendo al bench (este todavía contesta: el cache lo da por caído)
        r = c.get("/bench/sim/api/devices")
        assert r.status_code == 200 and "x-espbench-source" not in r.headers
        # el historial de la placa de todos los benches
        h = c.get(f"/api/board/medidor-a/history").json()
        assert h["mac"] == HOME and [x["bench"] for x in h["benches"]] == ["sim"]
        assert {s["name"] for s in h["benches"][0]["sessions"]} >= set(closed)
        assert c.get("/api/board/nadie/history").status_code == 404
        st = c.get("/api/archive/status").json()
        assert st["enabled"] and st["retention_days"] == 180 and st["size_bytes"] > 0
        assert st["benches"][0]["name"] == "sim" and st["benches"][0]["pending"] == 0
        assert st["benches"][0]["last_pull"]


def test_offline_read_works_after_a_master_restart(env):
    two_closed_sessions(env)
    env.refresh()
    env.tick()
    app = create_app(cache=BenchCache(scan=None), poll_s=0, allowed_hosts=None, archive_dir=env.root)
    with TestClient(app) as c:                              # sin archiver ni cache: solo el disco
        r = c.get(f"/bench/sim/api/board/{HOME}/events")
        assert r.status_code == 200 and r.headers["x-espbench-source"] == "archive" and r.json()["events"]
        assert c.get("/api/archive/status").json()["enabled"] is False
        assert c.get("/bench/otro/api/board/x/events").status_code == 404


def test_bench_that_stops_answering_falls_back_to_the_archive(env):
    """El cache todavía lo cree en línea, pero el pedido falla: el historial sale del archivo; lo demás, 502."""
    two_closed_sessions(env)
    env.refresh()
    env.tick()
    cache = BenchCache(scan=None)
    cache.update([Bench(name="sim", url="http://127.0.0.1:9", address="127.0.0.1", port=9, source="config",
                        ok=True, devices=[], id=BENCH_ID)])
    app = create_app(cache=cache, poll_s=0, allowed_hosts=None, archive_dir=env.root)
    with TestClient(app) as c:
        r = c.get(f"/bench/sim/api/board/{HOME}/events")
        assert r.status_code == 200 and r.headers["x-espbench-source"] == "archive"
        assert c.get("/bench/sim/api/devices").status_code == 502


def test_tail_data_is_base64_lines(env):
    """El formato del tail que usa el archiver (contrato con remote/server/archive.py)."""
    log = _seglog()
    log.write_serial(b"hola\n")
    r = httpx.get(env.url + "/api/archive/tail", params={"path": f"devices/{MAC2}/output.log", "offset": 0}).json()
    assert base64.b64decode(r["data"]).endswith(b"> hola\n") and r["session"] == log.session_id
    log.close()


def test_archiver_reads_as_benchmaster_unless_overridden(tmp_path, monkeypatch):
    """F1: sin --archive-auth-file ni ESPBENCH_ARCHIVE_AUTH, el archiver lee con la credencial de benchmaster del master
    (--users-key-file / ESPBENCH_MASTER_KEY, rol archiver); el archivo y el env la pisan."""
    from master.__main__ import bench_authorization, make_archiver
    import types
    monkeypatch.delenv(archive.AUTH_ENV, raising=False)
    bm = bench_authorization(env={"ESPBENCH_MASTER_KEY": "k3y"})
    args = types.SimpleNamespace(archive_dir=str(tmp_path / "arch"), archive_days=180, archive_auth_file=None)
    a = make_archiver(args, cache=None, authorization=bm)
    assert a.auth() == "Bearer benchmaster:k3y" and a._headers() == {"Authorization": "Bearer benchmaster:k3y"}
    monkeypatch.setenv(archive.AUTH_ENV, "Bearer s3cret")
    assert a.auth() == "Bearer s3cret"
    f = tmp_path / "auth"
    f.write_text("Bearer otro\n")
    args.archive_auth_file = str(f)
    assert make_archiver(args, cache=None, authorization=bm).auth() == "Bearer otro"
    monkeypatch.delenv(archive.AUTH_ENV)
    assert make_archiver(types.SimpleNamespace(archive_dir=str(tmp_path / "a2"), archive_days=180,
                                               archive_auth_file=None), cache=None).auth() is None
