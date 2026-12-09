"""Vida de la nota (notes.py): atada a la reserva vigente al escribirla, con vencimiento (note_ttl_s) o para siempre
(note_keep, o placa libre). El barrido la borra con un evento `note` (text null, reason)."""
import asyncio
import dataclasses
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
from server import api, events, locks, notes, paths, runstate, sessions
from server.device_registry import DevicesFile

MAC = "AA:BB:CC:DD:EE:FF"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def b():
    """users.json con alejo y facu (user) y jefa (admin); la placa en ttyUSB0 con su entrada en devices.json."""
    doc, keys = common.empty_users_doc(), {}
    for name, role in (("alejo", "user"), ("facu", "user"), ("jefa", "admin")):
        doc, keys[name] = common.users_change(doc, "add", name, role)
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(json.dumps(doc))
    log = paths.device_output_log(MAC)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("2026-12-09 10:00:00.000 | INFO  | devicelog      | sesión 20261209_100000_1 tty=ttyUSB0\n")
    runstate.write("ttyUSB0", {"mac": MAC, "state": "monitoring", "log_path": str(log)})
    DevicesFile().update_device_key(MAC, "placa-1")
    return {n: f"Bearer {n}:{k}" for n, k in keys.items()}


def req(agent=None, session=None):
    h = {}
    if agent:
        h["x-espbench-agent"] = agent
    if session:
        h["x-espbench-session"] = session
    return types.SimpleNamespace(headers=h, client=None)


def note(b, text, who="alejo", **life):
    return run(api.patch_device(MAC, {"note": text, **life}, authorization=b[who], request=req()))


def stored():
    return DevicesFile().get_all()[MAC]


def shown():
    return dataclasses.asdict(api.registry._build_device_info("ttyUSB0"))


def note_events():
    return [e["detail"] for e in events.read(paths.device_events_file(MAC)) if e["type"] == "note"]


def test_note_on_a_reserved_board_goes_away_with_the_release(b):
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    r = note(b, "probando OTA")
    assert r["note_on_release"] is True and r["note_expires"] is None
    assert note_events()[-1]["until"] == "release"
    assert "tok" not in json.dumps(stored()["note_lock"]) and stored()["note_lock"]["user"] == "alejo"
    run(api.device_reserve("ttyUSB0", {"ttl_s": 600}, authorization=b["alejo"]))       # renovar no la toca
    assert notes.sweep(DevicesFile()) == [] and stored()["note"] == "probando OTA"
    run(api.device_release("ttyUSB0", {}, authorization=b["alejo"]))
    assert "note" not in stored() and "note_lock" not in stored() and shown()["note"] is None
    ev = note_events()[-1]
    assert (ev["text"], ev["reason"], ev["was"]) == (None, "released", "probando OTA")


def test_note_tied_to_a_reservation_that_expires(b):
    run(api.device_reserve("ttyUSB0", {"ttl_s": 60}, authorization=b["alejo"]))
    note(b, "no tocar")
    later = time.time() + 120
    assert notes.ended(stored(), later) == "released"
    assert notes.sweep(DevicesFile(), time.time()) == []                    # todavía vigente
    assert notes.sweep(DevicesFile(), later) == [("AA:BB:CC:DD:EE:FF", "no tocar", "released")]
    assert "note" not in stored()


def test_expired_reservation_hides_the_note_before_the_sweep(b):
    locks.write("ttyUSB0", locks.Lock("alejo", locks.AUTH_TOKEN, int(time.time()) + 3600, "AABBCCDDEEFF"))
    note(b, "testeando")
    assert shown()["note"] == "testeando" and shown()["note_on_release"] is True
    locks.write("ttyUSB0", locks.Lock("alejo", locks.AUTH_TOKEN, int(time.time()) - 1, "AABBCCDDEEFF"))
    d = shown()
    assert d["note"] is None and d["note_by"] is None and not d["note_on_release"]
    assert stored()["note"] == "testeando"                                  # en disco hasta que barra el reaper


def test_another_owner_reserving_after_expiry_drops_the_old_note(b):
    locks.write("ttyUSB0", locks.Lock("alejo", locks.AUTH_TOKEN, int(time.time()) + 3600, "AABBCCDDEEFF"))
    note(b, "de alejo")
    locks.write("ttyUSB0", locks.Lock("facu", locks.AUTH_TOKEN, int(time.time()) + 3600, "AABBCCDDEEFF"))
    assert notes.sweep(DevicesFile())[0][2] == "released"


def test_forced_unlock_and_session_end_clear_the_tied_note(b):
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    note(b, "uno")
    run(api.device_unlock("ttyUSB0", {"force": True}, authorization=b["jefa"], request=req()))
    assert "note" not in stored()
    sessions.touch("sess-0001", "alejo/ota")
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"], request=req("ota", "sess-0001")))
    note(b, "dos")
    assert stored()["note_lock"]["user"] == "alejo/ota"
    run(api.session_end("sess-0001", authorization=b["alejo"]))
    assert "note" not in stored()


def test_note_with_its_own_expiry(b):
    r = note(b, "vuelvo en un rato", note_ttl_s=3600)
    assert r["note_expires"] and not r["note_on_release"] and note_events()[-1]["expires"] == r["note_expires"]
    assert notes.sweep(DevicesFile(), time.time() + 60) == []
    assert notes.sweep(DevicesFile(), time.time() + 3601)[0][2] == "expired"
    assert note_events()[-1]["reason"] == "expired"
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))     # con reserva, el ttl explícito manda
    note(b, "una hora", note_ttl_s=3600)
    run(api.device_release("ttyUSB0", {}, authorization=b["alejo"]))
    assert stored()["note"] == "una hora"


def test_keep_and_free_board_notes_stay(b):
    note(b, "placa de demo")                                                 # libre: para siempre
    assert "note_lock" not in stored() and "note_expires" not in stored()
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    note(b, "fija", note_keep=True)
    run(api.device_release("ttyUSB0", {}, authorization=b["alejo"]))
    assert stored()["note"] == "fija" and notes.sweep(DevicesFile(), time.time() + 10 ** 7) == []


def test_same_text_changes_only_its_life(b):
    note(b, "x", note_ttl_s=3600)
    note(b, "x", note_keep=True)
    assert "note_expires" not in stored() and len(note_events()) == 1      # sin evento: el texto no cambió


def test_handoff_note_outlives_the_reservation(b):
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    note(b, "OTA a medias")
    r = run(api.device_release("ttyUSB0", {"handoff_note": "queda con fw 1.2"}, authorization=b["alejo"]))
    assert r["note"] == "queda con fw 1.2" and "note_lock" not in stored()
    run(api.device_reserve("ttyUSB0", {}, authorization=b["alejo"]))
    note(b, "otra")
    r = run(api.device_release("ttyUSB0", {"handoff_note": "otra"}, authorization=b["alejo"]))   # dejarla tal cual
    assert stored()["note"] == "otra" and "note_lock" not in stored()


def test_hold_does_not_tie_the_note(b):
    locks.write("ttyUSB0", locks.Lock("alejo", locks.AUTH_TOKEN, int(time.time()) + 300, "AABBCCDDEEFF",
                                      kind=locks.HOLD))
    note(b, "esperando")
    assert "note_lock" not in stored()


@pytest.mark.parametrize("life, msg", [
    ({"note_ttl_s": 3600, "note_keep": True}, "no los dos"), ({"note_ttl_s": 10}, "entre"),
    ({"note_ttl_s": 31 * 86400}, "entre"), ({"note_ttl_s": "1h"}, "entero"), ({"note_ttl_s": True}, "entero"),
    ({"note_keep": "si"}, "true o false")])
def test_life_validation(b, life, msg):
    with pytest.raises(HTTPException) as e:
        note(b, "x", **life)
    assert e.value.status_code == 400 and msg in e.value.detail["message"]
    assert "note" not in stored()


def test_bad_tty_in_devices_json_does_not_escape_the_locks_dir(b):
    DevicesFile().set_meta(MAC, "alejo", note="x", note_life={"note_lock": {"tty": "../users.json", "id": "a"}})
    assert notes.ended(stored()) == "released"
