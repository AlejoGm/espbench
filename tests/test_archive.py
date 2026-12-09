"""archive.py (spec bench-v3 §6.3–6.5 y §6.8): manifest con seq y sha256 calculados una vez, lista blanca de `file`
(path traversal, symlinks, lo que no está cerrado), `tail` por offset con el segmento que rota en el medio (con el
DeviceLog real), ack con sha256 distinto (no cuenta), el ack que lanza la limpieza (cleanup.py de verdad, sin sudo) y
la autorización en un solo lugar. Los handlers se llaman directo, como en test_api.py."""
import base64
import contextlib
import hashlib
import io
import json
import os
import pathlib
import sys
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from fastapi import HTTPException

from server import api, archive, cleanup, events, paths
from server.device_log import DeviceLog

MAC = "AABBCCDDEEFF"
SID = "20261120_100000_12"
OLD = time.time() - 3 * 86400


def put(p: pathlib.Path, data: bytes, mtime: float = OLD) -> pathlib.Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (mtime, mtime))
    return p


def hdr(sid: str, seg: int = 0) -> bytes:
    tail = f" segmento {seg}" if seg else ""
    return f"2026-11-20 10:00:00.000 | INFO  | devicelog      | sesión {sid} tty=ttyUSB0{tail}\n".encode()


def sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def rel(p: pathlib.Path) -> str:
    return p.relative_to(paths.esp_base()).as_posix()


def err(e) -> str:
    return e.value.detail["error"]


@pytest.fixture
def bench():
    home = paths.device_home(MAC)
    b = types.SimpleNamespace(home=home)
    b.seg0 = put(home / f"output_{SID}_0.log", hdr(SID) + b"linea seg 0\n", OLD)
    b.seg1 = put(home / f"output_{SID}_1.log", hdr(SID, 1) + b"linea seg 1\n", OLD + 10)
    b.old_session = put(home / "output_20261110_100000_7.log", hdr("20261110_100000_7") + b"vieja\n", OLD - 86400)
    b.current = put(home / "output.log", hdr(SID, 2) + b"en curso\n", time.time())
    b.events = put(home / "events.jsonl", b"", time.time())
    b.elf = put(home / "current.elf", b"ELF", OLD)
    job = paths.device_jobs_dir(MAC) / "job_20261115_100000"
    b.job_files = [put(job / n, n.encode() * 10, OLD) for n in ("job.log", "result.json", "firmware.elf")]
    os.utime(job, (OLD, OLD))                       # terminado hace rato (SETTLE_S cuenta también el directorio)
    b.job = job
    put(paths.device_jobs_dir(MAC) / "job_20261121_100000" / "job.log", b"flasheando\n", OLD)     # sin result.json
    put(paths.device_unknown_home("ttyUSB3") / f"output_{SID}.log", hdr(SID) + b"sin mac\n", OLD)   # sin MAC: no
    put(paths.devices_file(), b"{}", OLD)
    return b


def manifest(since=None):
    return archive.archive_manifest(since=since)


def by_path(m):
    return {i["path"]: i for i in m["items"]}


# ---------- manifest ----------

def test_manifest_lists_closed_files_with_seq_and_sha256(bench):
    m = manifest()
    items = by_path(m)
    want = [bench.old_session, bench.seg0, bench.seg1, *bench.job_files]
    assert set(items) == {rel(p) for p in want}
    for p in want:
        assert items[rel(p)]["sha256"] == sha(p) and items[rel(p)]["size"] == p.stat().st_size
        assert items[rel(p)]["mac"] == MAC and items[rel(p)]["acked"] is False
    assert [i["seq"] for i in m["items"]] == list(range(1, len(want) + 1)) and m["seq"] == len(want)
    assert items[rel(bench.seg1)]["kind"] == "segment" and items[rel(bench.seg1)]["segment"] == 1
    assert items[rel(bench.seg1)]["session"] == SID
    assert items[rel(bench.old_session)]["kind"] == "session"
    assert items[rel(bench.job_files[0])]["kind"] == "job" and items[rel(bench.job_files[0])]["job_id"] == bench.job.name
    assert m["pending"] == 0
    # lo que se está escribiendo va aparte, para tail
    live = {e["path"]: e for e in m["live"]}
    assert set(live) == {rel(bench.current), rel(bench.events)}
    assert (live[rel(bench.current)]["session"], live[rel(bench.current)]["segment"]) == (SID, 2)
    assert [e["path"] for e in m["meta"]] == ["devices.json"]


def test_manifest_since_and_sha256_computed_once(bench, monkeypatch):
    first = manifest()
    calls = []
    real = archive._sha256
    monkeypatch.setattr(archive, "_sha256", lambda p: calls.append(p) or real(p))
    again = manifest(since=str(first["seq"]))
    assert again["items"] == [] and again["seq"] == first["seq"] and calls == []     # nada se rehashea
    assert len(manifest(since="2")["items"]) == first["seq"] - 2
    # uno nuevo: solo ese se hashea, con el seq siguiente
    new = put(bench.home / f"output_{SID}_2.log", hdr(SID, 2) + b"otro\n")
    m = manifest(since=str(first["seq"]))
    assert [i["path"] for i in m["items"]] == [rel(new)] and m["items"][0]["seq"] == first["seq"] + 1
    assert calls == [new]


def test_manifest_rehashes_a_changed_file_and_prunes_deleted_ones(bench):
    first = manifest()
    put(bench.seg0, hdr(SID) + b"cambiado\n", OLD + 1)
    archive.archive_ack({"items": [{"path": rel(bench.seg1), "sha256": sha(bench.seg1)}]})
    bench.seg1.unlink()
    m = manifest(since=str(first["seq"]))
    assert [i["path"] for i in m["items"]] == [rel(bench.seg0)] and m["items"][0]["sha256"] == sha(bench.seg0)
    assert rel(bench.seg1) not in archive.read_index()["items"]
    assert rel(bench.seg1) not in archive.read_acked()


def test_job_is_indexed_when_finished_and_settled(bench):
    running = paths.device_jobs_dir(MAC) / "job_20261121_100000"
    assert not any(p.startswith(rel(running)) for p in by_path(manifest()))
    put(running / "result.json", b"{}", time.time())                    # recién terminado: espera SETTLE_S
    assert not any(p.startswith(rel(running)) for p in by_path(manifest()))
    for f in running.iterdir():
        os.utime(f, (OLD, OLD))
    os.utime(running, (OLD, OLD))
    assert {rel(running / "job.log"), rel(running / "result.json")} <= set(by_path(manifest()))


def test_hash_budget_leaves_the_rest_pending(bench, monkeypatch):
    monkeypatch.setattr(archive, "HASH_BUDGET", 1)
    m = manifest()
    assert len(m["items"]) == 1 and m["pending"] == 5                 # siempre avanza al menos uno
    seen = len(m["items"])
    while m["pending"]:
        m = manifest(since=str(m["seq"]))
        seen += len(m["items"])
    assert seen == 6


def test_manifest_bad_since():
    for bad in ("-1", "x"):
        with pytest.raises(HTTPException) as e:
            manifest(since=bad)
        assert e.value.status_code == 400 and err(e) == "bad_request"


# ---------- file (lista blanca) ----------

def test_file_serves_closed_files_with_their_sha256(bench):
    manifest()
    r = archive.archive_file(path=rel(bench.seg1))
    assert pathlib.Path(r.path) == bench.seg1
    assert r.headers["x-archive-sha256"] == sha(bench.seg1) and r.headers["x-archive-seq"]
    assert pathlib.Path(archive.archive_file(path="devices.json").path) == paths.devices_file()


def test_file_indexes_a_just_closed_file_on_demand(bench):
    manifest()
    new = put(bench.home / f"output_{SID}_2.log", hdr(SID, 2) + b"recien cerrado\n", time.time())
    r = archive.archive_file(path=rel(new))
    assert r.headers["x-archive-sha256"] == sha(new)


@pytest.mark.parametrize("bad", [
    "../api_token", "devices/../api_token", f"devices/{MAC}/../../api_token", "/etc/passwd",
    f"devices/{MAC}/output.log", f"devices/{MAC}/events.jsonl",               # se leen por tail
    f"devices/{MAC}/current.elf", "devices/unknown-ttyUSB3/output_20261120_100000_12.log",
    "meta/archive_acked.json", "api_token", f"devices/{MAC}//output_{SID}_0.log",
    f"devices/{MAC.lower()}/output_{SID}_0.log", f"devices/{MAC}/jobs/job_x/artifact.zip", "",
    f"devices/{MAC}/output_{SID}_0.log\x00",
])
def test_file_whitelist_rejects_traversal_and_other_files(bench, bad):
    manifest()
    with pytest.raises(HTTPException) as e:
        archive.archive_file(path=bad)
    assert e.value.status_code == 400 and err(e) == "bad_request"


def test_file_rejects_symlinks_and_missing(bench, tmp_path):
    secret = put(tmp_path / "secreto.log", hdr(SID) + b"no\n")
    link_home = paths.devices_dir() / "112233445566"
    link_home.symlink_to(tmp_path)                                          # directorio de placa que es un symlink
    os.symlink(secret, bench.home / f"output_{SID}_5.log")                  # archivo que es un symlink
    for bad in (f"devices/112233445566/{secret.name}", f"devices/{MAC}/output_{SID}_5.log"):
        with pytest.raises(HTTPException) as e:
            archive.archive_file(path=bad)
        assert e.value.status_code == 400
    assert not any("112233445566" in p or "_5.log" in p for p in by_path(manifest()))
    with pytest.raises(HTTPException) as e:
        archive.archive_file(path=f"devices/{MAC}/output_{SID}_9.log")
    assert e.value.status_code == 404 and err(e) == "not_found"
    running = paths.device_jobs_dir(MAC) / "job_20261121_100000" / "job.log"
    with pytest.raises(HTTPException) as e:                                  # job en curso: no está en el manifest
        archive.archive_file(path=rel(running))
    assert e.value.status_code == 404


# ---------- tail ----------

def data(r) -> bytes:
    assert r["encoding"] == "base64"
    return base64.b64decode(r["data"])


def test_tail_by_offset_only_complete_lines(bench):
    p = bench.events
    with open(p, "ab") as f:
        f.write(b'{"a":1}\n{"b":2}\n{"c":')
    r = archive.archive_tail(path=rel(p), offset="0")
    assert data(r) == b'{"a":1}\n{"b":2}\n' and r["next_offset"] == 16 and r["more"] is False
    assert r["rotated"] is False and r["size"] == p.stat().st_size
    r = archive.archive_tail(path=rel(p), offset=str(r["next_offset"]))
    assert data(r) == b"" and r["next_offset"] == 16                          # la línea a medio escribir, después
    r = archive.archive_tail(path=rel(p), offset="0", limit="9")
    assert data(r) == b'{"a":1}\n' and r["more"] is True
    assert archive.archive_tail(path=rel(p), offset="999")["rotated"] is True   # reemplazado: desde 0


def test_tail_rejects_other_paths_and_bad_params(bench):
    for bad in (rel(bench.seg0), f"devices/{MAC}/../{MAC}/output.log", "devices.json",
                "devices/unknown-ttyUSB3/output.log"):
        with pytest.raises(HTTPException) as e:
            archive.archive_tail(path=bad, offset="0")
        assert e.value.status_code == 400
    for kw in ({"offset": "-1"}, {"limit": "0"}, {"limit": str(archive.TAIL_MAX + 1)}, {"session": "x/.."},
               {"segment": "a"}):
        with pytest.raises(HTTPException) as e:
            archive.archive_tail(path=rel(bench.current), **{"offset": "0", **kw})
        assert e.value.status_code == 400, kw


def test_tail_with_the_segment_rotating_in_the_middle():
    """El master sigue output.log; el DeviceLog real parte el segmento entre dos tails: `rotated` y el path del
    cerrado. Lo que el master ya tenía + el resto del cerrado (por `file`) = el segmento entero, y el nuevo desde 0."""
    log = DeviceLog("ttyUSB0", autoflush=False, segment_bytes=600)
    log.adopt(MAC)
    log.write_serial(b"primera\n")
    live = rel(log.path)
    r = archive.archive_tail(path=live, offset="0")
    got, sid, seg = data(r), r["session"], r["segment"]
    assert (sid, seg) == (log.session_id, 0) and got.endswith(b"> primera\n")
    i = 0
    while log.segment == 0:                     # la línea que pasa el tope ya va al segmento 1
        log.write_serial(f"linea {i} {'w' * 30}\n".encode())
        i += 1
    log.write_serial(b"ya en el segmento 1\n")
    r = archive.archive_tail(path=live, offset=str(len(got)), session=sid, segment=str(seg))
    assert r["rotated"] is True and r["closed_path"] == f"devices/{MAC}/output_{sid}_0.log"
    assert (r["session"], r["segment"]) == (sid, 1)
    closed = paths.esp_base() / r["closed_path"]
    whole = pathlib.Path(archive.archive_file(path=r["closed_path"]).path).read_bytes()
    assert whole.startswith(got) and whole == closed.read_bytes() and whole.endswith(f"linea {i - 2} {'w' * 30}\n".encode())
    r = archive.archive_tail(path=live, offset="0", session=sid, segment="1")
    assert r["rotated"] is False and data(r).endswith(b"> ya en el segmento 1\n")
    assert data(r).split(b"\n")[0].endswith(f"sesión {sid} tty=ttyUSB0 segmento 1".encode())
    log.close()


def test_tail_rotated_when_a_new_session_started(bench):
    """Sesión nueva: el último segmento de la anterior quedó como output_<sesión>.log."""
    old_sid = "20261120_090000_5"
    put(bench.home / f"output_{old_sid}.log", hdr(old_sid, 4) + b"fin\n")
    r = archive.archive_tail(path=rel(bench.current), offset="10", session=old_sid, segment="4")
    assert r["rotated"] is True and r["closed_path"] == f"devices/{MAC}/output_{old_sid}.log"
    r = archive.archive_tail(path=rel(bench.current), offset="10", session="20261120_080000_1", segment="0")
    assert r["rotated"] is True and r["closed_path"] is None                  # ya no está (borrado)


# ---------- ack ----------

def inprocess(calls):
    """archive.runner: cleanup.py de verdad, en el proceso (sin sudo); guarda el comando."""
    def run(cmd, **kw):
        calls.append(cmd)
        argv = cmd[cmd.index("server.cleanup") + 1:]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cleanup.main(argv)
        return types.SimpleNamespace(returncode=rc, stdout=out.getvalue(), stderr="")
    return run


@pytest.fixture
def runner(monkeypatch):
    calls = []
    monkeypatch.setattr(archive, "runner", inprocess(calls))
    monkeypatch.setattr(cleanup.shutil, "disk_usage", lambda _p: (10**12, 10**10, 99 * 10**10))
    return calls


def test_ack_with_another_sha256_does_not_count(bench, runner):
    manifest()
    r = archive.archive_ack({"items": [{"path": rel(bench.seg0), "sha256": "0" * 64},
                                       {"path": f"devices/{MAC}/output_{SID}_7.log", "sha256": "0" * 64},
                                       {"path": 3}]})
    assert r["acked"] == [] and [x["error"] for x in r["rejected"]] == ["sha256_mismatch", "unknown", "bad_request"]
    assert archive.read_acked() == {} and bench.seg0.exists()


def test_ack_deletes_right_away_except_the_last_closed(bench, runner):
    manifest()
    items = [{"path": rel(p), "sha256": sha(p).upper()} for p in (bench.old_session, bench.seg0, bench.seg1)]
    r = archive.archive_ack({"items": items})
    assert r["acked"] == [i["path"] for i in items] and r["rejected"] == []
    assert runner[0][:2] == ["sudo", "-n"] and "--archive" in runner[0]
    assert r["cleanup"]["ok"] and sorted(r["cleanup"]["deleted"]) == sorted([rel(bench.old_session), rel(bench.seg0)])
    assert not bench.old_session.exists() and not bench.seg0.exists()
    assert bench.seg1.exists() and bench.current.exists()                    # el último cerrado y el que se escribe
    assert archive.read_acked()[rel(bench.seg1)]["sha256"] == sha(bench.seg1)
    assert by_path(manifest())[rel(bench.seg1)]["acked"] is True
    # la Pi borra y el índice se pone al día solo
    assert rel(bench.seg0) not in archive.read_index()["items"]


def test_ack_keeps_the_last_job(bench, runner):
    running = paths.device_jobs_dir(MAC) / "job_20261121_100000"
    os.utime(running, (OLD, OLD))
    newer = paths.device_jobs_dir(MAC) / "job_20261116_100000"
    for n in ("job.log", "result.json"):
        put(newer / n, b"x", OLD + 1)
    os.utime(newer, (OLD + 1, OLD + 1))
    manifest()
    files = bench.job_files + [newer / "job.log", newer / "result.json"]
    r = archive.archive_ack({"items": [{"path": rel(p), "sha256": sha(p)} for p in files]})
    assert len(r["acked"]) == 5
    assert not bench.job.exists() and newer.exists()                # el más nuevo de la placa queda


def test_ack_survives_a_failing_cleanup(bench, monkeypatch):
    manifest()
    monkeypatch.setattr(archive, "runner", lambda cmd, **kw: types.SimpleNamespace(returncode=1, stdout="",
                                                                                   stderr="sudo: a password is required"))
    r = archive.archive_ack({"items": [{"path": rel(bench.seg0), "sha256": sha(bench.seg0)}]})
    assert r["ok"] and r["acked"] == [rel(bench.seg0)]
    assert r["cleanup"] == {"ok": False, "error": "sudo: a password is required"}

    def boom(cmd, **kw):
        raise FileNotFoundError("sudo")
    monkeypatch.setattr(archive, "runner", boom)
    assert archive.archive_ack({"items": []})["cleanup"]["ok"] is False


def test_ack_bad_body():
    for body in ({}, {"items": "x"}, {"items": [{}] * (archive.ACK_MAX + 1)}, []):
        with pytest.raises(HTTPException) as e:
            archive.archive_ack(body)
        assert e.value.status_code == 400


# ---------- autorización y registro en el api ----------

def test_all_archive_endpoints_require_the_token(bench, runner):
    paths.api_token_file().parent.mkdir(parents=True, exist_ok=True)
    paths.api_token_file().write_text("s3cret\n")
    calls = [lambda a: archive.archive_manifest(authorization=a),
             lambda a: archive.archive_file(path="devices.json", authorization=a),
             lambda a: archive.archive_tail(path=rel(bench.events), authorization=a),
             lambda a: archive.archive_ack({"items": []}, authorization=a)]
    for call in calls:
        for bad in (None, "Bearer otro", "s3cret"):
            with pytest.raises(HTTPException) as e:
                call(bad)
            assert e.value.status_code == 401 and err(e) == "auth"
        call("Bearer s3cret")


def test_archive_roles_with_users(bench, runner):
    """Con users.json (spec bench-v3 §4.4): archiver y admin sí (benchmaster lee el archivo), user no (403), sin
    credencial no (ni en optional), el api_token como admin heredado."""
    import common
    doc = common.empty_users_doc("optional")
    keys = {}
    for name, role in (("bm", "archiver"), ("jefa", "admin"), ("alejo", "user")):
        doc, keys[name] = common.users_change(doc, "add", name, role)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    paths.api_token_file().write_text("s3cret\n")
    call = lambda a: archive.archive_manifest(authorization=a)
    for ok in (f"Bearer bm:{keys['bm']}", f"Bearer jefa:{keys['jefa']}", "Bearer s3cret"):
        assert "seq" in call(ok)
    for bad, code in ((f"Bearer alejo:{keys['alejo']}", 403), (None, 401), ("Bearer bm:mal", 401)):
        with pytest.raises(HTTPException) as e:
            call(bad)
        assert e.value.status_code == code
    paths.api_token_file().unlink()
    with pytest.raises(HTTPException) as e:                # optional y sin token: igual pide usuario
        call(None)
    assert e.value.status_code == 401


def test_archive_without_users_or_token_is_open_as_before(bench, runner):
    assert "seq" in archive.archive_manifest(authorization=None)


def test_routes_are_registered_before_the_static_files():
    routes = [getattr(r, "path", None) for r in api.app.routes]
    static = next(i for i, r in enumerate(api.app.routes) if r.__class__.__name__ == "Mount")
    for path in ("/api/archive/manifest", "/api/archive/file", "/api/archive/tail", "/api/archive/ack"):
        assert routes.index(path) < static, path


def test_index_lives_in_meta_and_devices_are_not_touched(bench):
    """El api escribe solo en meta/ (devices/<MAC>/ es root 755): el índice y nada más."""
    before = {p: p.stat().st_mtime for p in paths.devices_dir().rglob("*")}
    manifest()
    data_ = json.loads(paths.archive_index_file().read_text())
    assert data_["seq"] == 6 and all(e["sha256"] for e in data_["items"].values())
    assert {p: p.stat().st_mtime for p in paths.devices_dir().rglob("*")} == before
    assert events.read(bench.events) == []
