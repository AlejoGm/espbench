"""
Tests para protocol.py — el flujo completo de un pedido de flash, sin hardware.

Cliente y server hablan por socket.socketpair(); esptool, la lectura de MAC y
el monitor son fakes. build_esptool_cmd es el real (lee flasher_args.json del
artefacto que se sube).
"""
import hashlib
import io
import json
import pathlib
import socket
import sys
import threading
import zipfile

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from common import recv_msg, send_msg
from server import protocol
from server.flash import build_esptool_cmd
from server.device import DeviceManager, DeviceState

TTY = "/dev/ttyUSB0"
MAC = "AA:BB:CC:DD:EE:FF"
CFG = {"tty": TTY, "token": "", "chip": "esp32", "flash_baud": 921600, "port": 5000}


def make_artifact(with_app=True, with_elf=True) -> bytes:
    files = {"0x1000": "bootloader.bin", "0x8000": "partition-table.bin"}
    if with_app:
        files["0x10000"] = "app.bin"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("flasher_args.json", json.dumps({"flash_files": files}))
        for name in files.values():
            z.writestr(name, b"\x00" * 16)
        if with_elf:
            z.writestr("firmware.elf", b"ELF")
    return buf.getvalue()


class FakeMonitor:
    def __init__(self):
        self.calls = []

    def stop(self):
        self.calls.append("stop")

    def start(self):
        self.calls.append("start")


class FakeTools(protocol.FlashTools):
    def __init__(self, rcs=(0,), mac=MAC, esptool_error=None, run_error=None, outputs=()):
        self.cmds = []
        self._rcs = list(rcs)
        self._outputs = list(outputs)       # líneas que imprime cada corrida (después de "Writing at...")
        self._mac = mac
        self._esptool_error = esptool_error
        self._run_error = run_error
        super().__init__(find_esptool=self._find, read_mac=lambda tty: self._mac,
                         build_cmd=build_esptool_cmd, run=self._run)

    def _find(self):
        if self._esptool_error:
            raise RuntimeError(self._esptool_error)
        return ["esptool"]

    def _run(self, cmd, log=None, on_line=None):
        self.cmds.append(cmd)
        if self._run_error:
            raise self._run_error
        extra = self._outputs.pop(0) if self._outputs else []
        if on_line:
            on_line("Writing at 0x00010000...")
            for line in extra:
                on_line(line)
        return self._rcs.pop(0) if self._rcs else 0


@pytest.fixture(autouse=True)
def esp_base(monkeypatch, tmp_path):
    monkeypatch.setenv("ESP_BASE", str(tmp_path))
    return tmp_path


def make_device(mac=MAC):
    manager = DeviceManager(TTY, mac_reader=lambda: mac, tcp_port=5000, publish_state=False)
    manager.discover()
    return manager.device


class _PeerSock:
    """El socket del server con la IP de quien se conecta (un socketpair no tiene): la persona de Tailscale."""

    def __init__(self, sock, peer):
        self._sock, self._peer = sock, peer

    def getpeername(self):
        return (self._peer, 50000)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def request(header, payload=b"", tools=None, mon=None, cfg=CFG, device=None, peer=None):
    """Corre un pedido completo contra serve_connection y devuelve todos los
    mensajes que recibió el cliente. `peer`: la IP del que se conecta (D15: la persona de Tailscale)."""
    tools = tools or FakeTools()
    mon = mon or FakeMonitor()
    device = device or make_device()
    client, server = socket.socketpair()
    if peer:
        server = _PeerSock(server, peer)
    t = threading.Thread(target=protocol.serve_connection, args=(server, cfg, mon, device, tools))
    t.start()
    send_msg(client, header)
    msgs = []
    try:
        first = recv_msg(client)
        msgs.append(first)
        if first.get("phase") == "ready" and payload:
            client.sendall(payload)
        if first.get("phase") == "ready":
            while True:
                m = recv_msg(client)
                msgs.append(m)
                if "ok" in m:
                    break
    except ConnectionError:
        pass
    t.join(timeout=10)
    client.close()
    return msgs


def flash_header(payload, **extra):
    h = {"action": "upload_and_flash", "job_id": "job_20261005_120000_board1",
         "artifact_size": len(payload), "artifact_sha256": hashlib.sha256(payload).hexdigest(),
         "lock_user": "alejo", "lock_token": "t0k", "encrypt": True, "stream": True}
    h.update(extra)
    return h


def final(msgs):
    return msgs[-1]


def _flash_lock(esp_base, session=None, ttl=4 * 3600):
    """El lock del flash (D7): tipo flash, de la placa, con vencimiento (4 h sin sesión). Devuelve (user, token)."""
    import time
    from server import locks
    lock = locks.parse((esp_base / "locks" / "ttyUSB0").read_text())
    assert lock.kind == "flash" and lock.mac == "AABBCCDDEEFF" and lock.session == session
    assert abs(lock.expires - (time.time() + ttl)) < 30 and not lock.reservation
    return lock.user, lock.token


# ---------- autenticación / acción / lock ----------

def test_unauthorized():
    msgs = request({"action": "upload_and_flash", "token": "mal"}, cfg={**CFG, "token": "bien"})
    assert msgs == [{"ok": False, "error": "unauthorized"}]


def test_api_token_file_is_the_flash_token(esp_base):
    """A2: sin --token, el token del flash es /opt/esp/api_token."""
    (esp_base / "api_token").write_text("s3cret\n")
    assert request({"action": "upload_and_flash"}) == [{"ok": False, "error": "unauthorized"}]
    assert request({"action": "xyz", "token": "s3cret"}) == [{"ok": False, "error": "bad_action"}]
    # --token explícito manda sobre el archivo
    msgs = request({"action": "xyz", "token": "otro"}, cfg={**CFG, "token": "otro"})
    assert msgs == [{"ok": False, "error": "bad_action"}]


def test_unreadable_api_token_rejects_flash(esp_base):
    (esp_base / "api_token").mkdir()
    msgs = request({"action": "xyz"})
    assert msgs[0]["error"] == "auth_config"


def test_non_ascii_token_is_unauthorized(esp_base):
    (esp_base / "api_token").write_text("s3cret")
    assert request({"action": "xyz", "token": "ñandú"}) == [{"ok": False, "error": "unauthorized"}]


def test_bad_action():
    """deploy.py hace auth_ping con action 'xyz': tiene que recibir bad_action."""
    assert request({"action": "xyz"}) == [{"ok": False, "error": "bad_action"}]


def test_lock_credentials_required():
    msgs = request({"action": "upload_and_flash"})
    assert msgs[0]["error"] == "lock_credentials_required"


def test_device_locked_by_other_user(esp_base):
    (esp_base / "locks").mkdir()
    (esp_base / "locks" / "ttyUSB0").write_text("otro:xyz")
    msgs = request(flash_header(b"x"))
    assert msgs[0]["error"] == "device_locked"


def test_unlock(esp_base):
    (esp_base / "locks").mkdir()
    lock = esp_base / "locks" / "ttyUSB0"
    lock.write_text("alejo:t0k")
    assert request({"action": "unlock", "lock_user": "alejo", "lock_token": "mal"})[0]["error"] == "token_mismatch"
    assert lock.exists()
    assert request({"action": "unlock", "lock_user": "alejo", "lock_token": "t0k"})[0]["ok"] is True
    assert not lock.exists()


def test_flash_keeps_own_reservation(esp_base):
    """El flash del mismo usuario no convierte su reserva en un lock permanente."""
    import time
    future = int(time.time()) + 600
    (esp_base / "locks").mkdir()
    lock = esp_base / "locks" / "ttyUSB0"
    lock.write_text(f"alejo:t0k:{future}:AABBCCDDEEFF")
    payload = make_artifact()
    assert final(request(flash_header(payload), payload))["ok"]
    assert lock.read_text() == f"alejo:t0k:{future}:AABBCCDDEEFF"


def test_expired_reservation_of_other_user_does_not_block(esp_base):
    (esp_base / "locks").mkdir()
    (esp_base / "locks" / "ttyUSB0").write_text("otro:xyz:1000:AABBCCDDEEFF")
    payload = make_artifact()
    assert final(request(flash_header(payload), payload))["ok"]
    assert _flash_lock(esp_base) == ("alejo", "t0k")


def test_valid_reservation_of_other_user_blocks(esp_base):
    import time
    (esp_base / "locks").mkdir()
    (esp_base / "locks" / "ttyUSB0").write_text(f"otro:xyz:{int(time.time()) + 600}")
    assert request(flash_header(b"x"))[0]["error"] == "device_locked"


def test_lock_token_with_colon_is_accepted_again(esp_base):
    """Los .flashcfg.json viejos con ':' en lock_token vuelven a flashear (en el
    archivo del lock va escapado). Antes: lock_credentials_required."""
    payload = make_artifact()
    assert final(request(flash_header(payload, lock_token="a:1"), payload))["ok"]
    assert _flash_lock(esp_base) == ("alejo", "a:1")
    assert final(request(flash_header(payload, lock_token="a:1"), payload))["ok"]      # el mismo par pasa
    assert request(flash_header(b"x", lock_token="a:2"))[0]["error"] == "token_mismatch"
    assert request(flash_header(b"x", lock_token="a\n1"))[0]["error"] == "lock_credentials_required"


# ---------- flash ----------

def test_happy_path(esp_base):
    payload = make_artifact()
    mon, tools, device = FakeMonitor(), FakeTools(), make_device()
    states_during_flash = []
    real_run = tools._run
    tools.run = lambda cmd, log=None, on_line=None: states_during_flash.append(device.state) or real_run(cmd, log, on_line)
    msgs = request(flash_header(payload), payload, tools, mon, device=device)

    assert msgs[0] == {"ok": True, "phase": "ready", "job_id": "job_20261005_120000_board1"}
    streamed = [m["line"] for m in msgs if m.get("phase") == "log"]
    assert any("artifact OK" in l for l in streamed) and "Writing at 0x00010000..." in streamed
    done = final(msgs)
    assert done["ok"] and done["phase"] == "done" and done["status"] == "exitoso"
    assert done["missing_app"] is False and done["write_rc"] == 0
    assert mon.calls == ["stop", "start"]
    assert "--encrypt" in tools.cmds[0]
    assert states_during_flash == [DeviceState.FLASHING]
    assert device.state == DeviceState.MONITORING
    home = esp_base / "devices" / "AABBCCDDEEFF"
    jobdir = home / "jobs" / "job_20261005_120000_board1"
    assert (jobdir / "job.log").exists() and done["log_file"] == str(jobdir / "job.log")
    assert (home / "current.elf").read_bytes() == b"ELF"
    assert (home / "last_user").read_text() == "alejo"
    assert _flash_lock(esp_base) == ("alejo", "t0k")


def _artifact_with_dirs() -> bytes:
    """Como un build real: bins en subdirectorios, el .elf y algo más (sdkconfig)."""
    files = {"0x1000": "bootloader/bootloader.bin", "0x8000": "partition_table/partition-table.bin",
             "0x10000": "app.bin"}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("flasher_args.json", json.dumps({"flash_files": files}))
        for name in files.values():
            z.writestr(name, b"\x00" * 16)
        z.writestr("firmware.elf", b"ELF")
        z.writestr("config/sdkconfig.json", b"{}")
    return buf.getvalue()


def _job_contents(esp_base, mac_dir="AABBCCDDEEFF"):
    jobdir = esp_base / "devices" / mac_dir / "jobs" / "job_20261005_120000_board1"
    return sorted(p.relative_to(jobdir).as_posix() for p in jobdir.rglob("*"))


def test_binaries_are_deleted_after_a_successful_flash(esp_base):
    """D8 (spec bench-v3 §6.3): del job quedan job.log, result.json y firmware.elf; current.elf aparte."""
    payload = _artifact_with_dirs()
    done = final(request(flash_header(payload), payload))
    assert done["ok"]
    assert _job_contents(esp_base) == ["firmware.elf", "job.log", "result.json"]
    assert (esp_base / "devices" / "AABBCCDDEEFF" / "current.elf").read_bytes() == b"ELF"


def test_binaries_are_deleted_after_a_failed_flash(esp_base):
    payload = _artifact_with_dirs()
    done = final(request(flash_header(payload, encrypt=False), payload, FakeTools(rcs=[1])))
    assert not done["ok"]
    assert _job_contents(esp_base) == ["firmware.elf", "job.log", "result.json"]


def test_artifact_zip_is_deleted_when_the_artifact_is_rejected(esp_base):
    payload = make_artifact()
    request(flash_header(payload, artifact_sha256="00" * 32), payload)
    assert _job_contents(esp_base) == ["result.json"]


def test_unknown_device_uses_tty_paths(esp_base):
    """Sin MAC (flash encryption, esptool no la lee) se flashea igual, con las
    rutas por tty de siempre, y la FSM vuelve a UNKNOWN."""
    payload = make_artifact()
    device = make_device(mac=None)
    done = final(request(flash_header(payload), payload, FakeTools(mac=None), device=device))
    assert done["ok"]
    assert device.state == DeviceState.UNKNOWN
    assert (esp_base / "jobs" / "job_20261005_120000_board1_ttyUSB0").is_dir()
    assert (esp_base / "current_ttyUSB0.elf").read_bytes() == b"ELF"
    assert (esp_base / "logs" / "ttyUSB0" / "last_user").read_text() == "alejo"


def test_unknown_device_adopts_mac_read_before_flash(esp_base):
    payload = make_artifact()
    device = make_device(mac=None)
    done = final(request(flash_header(payload), payload, FakeTools(mac=MAC), device=device))
    assert done["ok"] and device.mac == MAC
    assert device.state == DeviceState.MONITORING
    assert (esp_base / "devices" / "AABBCCDDEEFF" / "current.elf").exists()


def test_rejects_flash_while_erasing():
    """Antes, un flash en medio de un erase interactivo paraba el monitor igual."""
    device = make_device()
    device.start_erase()
    mon = FakeMonitor()
    msgs = request(flash_header(b"x"), tools=FakeTools(), mon=mon, device=device)
    assert msgs == [{"ok": False, "error": "device_busy", "message": "Device ocupado (erasing)"}]
    assert mon.calls == [] and device.state == DeviceState.ERASING


# Lo que imprime esptool (4.8 y 5.1) con --encrypt en un chip sin key de flash encryption.
NO_KEY = ["Unexpected FLASH_CRYPT_CONFIG value: 0x0", "Flash encryption key is not programmed.",
          "A fatal error occurred: Can't perform encrypted flash write, consult Flash Encryption documentation "
          "for more information"]


def test_retries_without_encrypt_when_the_chip_has_no_key():
    payload = make_artifact()
    tools = FakeTools(rcs=[2, 0], outputs=[NO_KEY])
    done = final(request(flash_header(payload), payload, tools))
    assert done["ok"] and len(tools.cmds) == 2
    assert "--encrypt" in tools.cmds[0] and "--encrypt" not in tools.cmds[1]


@pytest.mark.parametrize("out", [
    [],                                                                           # nada que diga por qué
    ["A fatal error occurred: Failed to connect to ESP32: No serial data received."],
    ["File app.bin address 0x10001 is not 16 byte aligned, can't flash encrypted",   # sin alinear, con key
     "A fatal error occurred: Can't perform encrypted flash write, consult Flash Encryption documentation"],
])
def test_no_plain_retry_on_other_rc2(out):
    """Un rc=2 con --encrypt que no es "el chip no tiene key" puede ser una placa con flash encryption en modo
    development: esptool la deja escribir en plano y queda en loop en el ROM. Falla sin reintentar."""
    payload = make_artifact()
    tools = FakeTools(rcs=[2, 0], outputs=[out])
    msgs = request(flash_header(payload), payload, tools)
    done = final(msgs)
    assert not done["ok"] and len(tools.cmds) == 1 and "--encrypt" in tools.cmds[0]
    assert done["write_rc"] == 2 and "no se reintenta en plano" in done["error_hint"]
    assert any("no se reintenta en plano" in str(m.get("line", "")) for m in msgs)


def test_no_retry_when_encrypt_disabled():
    payload = make_artifact()
    tools = FakeTools(rcs=[2])
    done = final(request(flash_header(payload, encrypt=False), payload, tools))
    assert not done["ok"] and len(tools.cmds) == 1
    assert "puerto ocupado" in done["error_hint"]


def test_erase_runs_before_write():
    payload = make_artifact()
    tools = FakeTools()
    done = final(request(flash_header(payload, erase=True), payload, tools))
    assert done["ok"] and "erase-flash" in tools.cmds[0] and "write-flash" in tools.cmds[1]


def test_missing_app_is_partial():
    payload = make_artifact(with_app=False)
    done = final(request(flash_header(payload), payload))
    assert done["ok"] and done["missing_app"] and done["status"] == "parcial (sin aplicación)"


def test_failed_flash_does_not_copy_elf(esp_base):
    payload = make_artifact()
    done = final(request(flash_header(payload, encrypt=False), payload, FakeTools(rcs=[1])))
    assert not done["ok"] and done["status"] == "fallido"
    assert not (esp_base / "devices" / "AABBCCDDEEFF" / "current.elf").exists()


def test_sha256_mismatch_is_reported_as_exception():
    payload = make_artifact()
    msgs = request(flash_header(payload, artifact_sha256="00" * 32), payload)
    assert final(msgs)["error"] == "exception" and "SHA256" in final(msgs)["message"]


def test_device_changed_aborts_and_restarts_monitor():
    payload = make_artifact()
    mon, tools, device = FakeMonitor(), FakeTools(mac="11:22:33:44:55:66"), make_device()
    done = final(request(flash_header(payload), payload, tools, mon, device=device))
    assert done["error"] == "device_changed" and MAC in done["message"]
    assert tools.cmds == [] and mon.calls == ["stop", "start"]
    assert device.state == DeviceState.MONITORING


def test_esptool_not_found_restarts_monitor():
    payload = make_artifact()
    mon = FakeMonitor()
    done = final(request(flash_header(payload), payload, FakeTools(esptool_error="no hay esptool"), mon))
    assert done["error"] == "esptool_not_found" and mon.calls == ["stop", "start"]


def test_runner_crash_reports_rc_minus_one_and_restarts_monitor():
    payload = make_artifact()
    mon, device = FakeMonitor(), make_device()
    done = final(request(flash_header(payload), payload, FakeTools(run_error=OSError("boom")), mon, device=device))
    assert not done["ok"] and done["write_rc"] == -1
    assert done["error_hint"] == "Error interno al lanzar esptool."
    assert mon.calls == ["stop", "start"] and device.state == DeviceState.MONITORING


def test_upload_progress_is_not_logged_per_recv(tmp_path):
    """Regresión: con la condición "remaining < CHUNK_SIZE", en el último MB se
    logueaba CADA recv() (pocos KB): cientos de líneas en el log del device."""
    from server import taglog
    payload = b"x" * (11 * 1024 * 1024 + 12345)

    class TrickleSock:
        """recv() devuelve de a 4 KB, como un socket real con red de por medio."""
        def __init__(self, data):
            self.data, self.pos = data, 0

        def recv(self, n):
            chunk = self.data[self.pos:self.pos + min(n, 4096)]
            self.pos += len(chunk)
            return chunk

    lines = []
    taglog.add_sink(lambda ts, lvl, tag, msg: lines.append(msg) if "progreso" in msg else None)
    try:
        protocol.receive_artifact(TrickleSock(payload), {"artifact_size": len(payload)},
                                  "upload_and_flash", tmp_path / "artifact.zip")
    finally:
        taglog.reset_default_sinks()
    assert (tmp_path / "artifact.zip").stat().st_size == len(payload)
    assert 2 <= len(lines) <= 4, lines          # cada 5 MB + el final
    assert lines[-1].endswith(f"{len(payload)}/{len(payload)} bytes")


# ---------- result.json (historial del dashboard) ----------

def _result(esp_base):
    jobdir = esp_base / "devices" / "AABBCCDDEEFF" / "jobs" / "job_20261005_120000_board1"
    return json.loads((jobdir / "result.json").read_text())


def test_result_json_on_success(esp_base):
    payload = make_artifact()
    request(flash_header(payload), payload)
    r = _result(esp_base)
    assert r["ok"] and r["status"] == "exitoso" and r["user"] == "alejo" and r["mac"] == MAC
    assert r["action"] == "upload_and_flash" and r["write_rc"] == 0
    assert r["requested_at"] and r["finished_at"] and "phase" not in r


def test_result_json_on_failure_before_flash(esp_base):
    payload = make_artifact()
    request(flash_header(payload), payload, FakeTools(mac="11:22:33:44:55:66"))
    r = _result(esp_base)
    assert not r["ok"] and r["error"] == "device_changed" and r["status"] == "fallido"


def test_result_json_on_bad_artifact(esp_base):
    payload = make_artifact()
    request(flash_header(payload, artifact_sha256="00" * 32), payload)
    r = _result(esp_base)
    assert not r["ok"] and r["error"] == "exception" and "SHA256" in r["message"]


# ---------- evento flash (events.jsonl) ----------

def _flash_events(esp_base):
    from server import events
    return [e for e in events.read(esp_base / "devices" / "AABBCCDDEEFF" / "events.jsonl")
            if e["type"] == "flash"]


def test_flash_event_on_success(esp_base):
    payload = make_artifact()
    device = make_device()
    request(flash_header(payload), payload, device=device)
    (ev,) = _flash_events(esp_base)
    assert ev["detail"] == {"job_id": "job_20261005_120000_board1", "ok": True, "status": "exitoso",
                            "error": None, "user": "alejo", "auth": "pair"}
    assert ev["by"] == "device" and ev["cursor"].startswith(f"c:{device.device_log.session_id}:")


def test_flash_event_on_failure(esp_base):
    payload = make_artifact()
    request(flash_header(payload), payload, FakeTools(mac="11:22:33:44:55:66"))
    request(flash_header(payload, artifact_sha256="00" * 32), payload)
    evs = _flash_events(esp_base)
    assert [(e["detail"]["ok"], e["detail"]["error"], e["detail"]["status"]) for e in evs] == \
        [(False, "device_changed", "fallido"), (False, "exception", "fallido")]


def test_rejected_request_is_not_a_flash_event(esp_base):
    request({"action": "upload_and_flash", "lock_user": "", "lock_token": ""})
    assert _flash_events(esp_base) == []


# ---------- respuesta final fuera de monitor_paused (spec §8.2) ----------

def test_done_arrives_with_monitor_restarted_and_fsm_monitoring(esp_base):
    """Antes el done salía dentro de monitor_paused: un send inmediato del
    cliente daba 409 (flashing) y el monitor todavía no estaba. start() espera
    (con tope) a que el cliente vea el done: con el orden viejo, el cliente lo
    ve con el monitor parado y la FSM en flashing."""
    payload = make_artifact()
    device = make_device()
    done_seen = threading.Event()

    class SlowStartMonitor(FakeMonitor):
        def start(self):
            done_seen.wait(1.0)
            super().start()

    mon = SlowStartMonitor()
    client, server = socket.socketpair()
    t = threading.Thread(target=protocol.serve_connection, args=(server, CFG, mon, device, FakeTools()))
    t.start()
    send_msg(client, flash_header(payload))
    assert recv_msg(client)["phase"] == "ready"
    client.sendall(payload)
    while True:
        m = recv_msg(client)
        if "ok" in m:
            break
    seen = (list(mon.calls), device.state)
    done_seen.set()
    t.join(timeout=10)
    client.close()
    assert m["phase"] == "done" and m["ok"]
    assert seen == (["stop", "start"], DeviceState.MONITORING)


def test_done_carries_flash_event_cursor_before_monitor_lines(esp_base):
    """El cursor del flash es anterior a todo lo que imprime el monitor
    relanzado (si no, --since flash perdería el rst: del firmware nuevo)."""
    from server import events

    class TalkingMonitor(FakeMonitor):
        def __init__(self, device):
            super().__init__()
            self.device = device

        def start(self):
            super().start()
            self.device.device_log.write_serial(b"rst:0x1 (POWERON_RESET),boot:0x13\r\n")

    payload = make_artifact()
    device = make_device()
    done = final(request(flash_header(payload), payload, mon=TalkingMonitor(device), device=device))
    (flash,) = _flash_events(esp_base)
    assert done["cursor"] == flash["cursor"]
    boot = [e for e in events.read(esp_base / "devices" / "AABBCCDDEEFF" / "events.jsonl") if e["type"] == "boot"]
    assert events.parse_cursor(boot[-1]["cursor"])[1:] >= events.parse_cursor(flash["cursor"])[1:]
    assert _result(esp_base)["cursor"] == flash["cursor"]


def test_failed_flash_also_answers_after_resume_with_cursor():
    payload = make_artifact()
    mon, device = FakeMonitor(), make_device()
    done = final(request(flash_header(payload), payload, FakeTools(mac="11:22:33:44:55:66"), mon, device=device))
    assert done["error"] == "device_changed" and done["cursor"].startswith("c:")
    assert mon.calls == ["stop", "start"] and device.state == DeviceState.MONITORING


# ---------- usuarios (users.json, spec bench-v3 §4.2 y §10): la persona por Tailscale, agente y sesión ----------

def _users(esp_base, mode="optional", **roles):
    """users.json con las personas por Tailscale (tests/tailnet.py) y las cuentas de sistema con clave. Devuelve la
    Tailnet: `net.ip("alejo")` es la IP con la que alejo se conecta."""
    from tests.tailnet import Tailnet
    net = Tailnet()
    net.write_users(mode, **(roles or {"alejo": "user"}))
    return net


def _person_header(payload, agent=None, session=None, **extra):
    """El header del cliente de ahora: sin user/key ni par (el bench reconoce a la persona por la IP)."""
    h = flash_header(payload, **extra)
    del h["lock_user"], h["lock_token"]
    if agent:
        h["agent"] = agent
    if session:
        h["session"] = session
    return h


def test_flash_as_a_person_takes_lock_as_principal(esp_base):
    """La persona de Tailscale reemplaza al token y al par: el lock queda a nombre de alejo/ota con ~auth y el evento
    lleva el principal y auth=tailscale. El api_token no hace falta."""
    net = _users(esp_base)
    (esp_base / "api_token").write_text("s3cret")
    payload = make_artifact()
    done = final(request(_person_header(payload, agent="ota"), payload, peer=net.ip("alejo")))
    assert done["ok"], done
    assert _flash_lock(esp_base) == ("alejo/ota", "~auth")
    (ev,) = _flash_events(esp_base)
    assert ev["detail"]["user"] == "alejo/ota" and ev["detail"]["auth"] == "tailscale"


def test_flash_with_user_key_or_bad_role_is_rejected(esp_base):
    """user/key en el header (el cliente de antes) se rechazan siempre, con el motivo; una cuenta de sistema no
    flashea; un agente con nombre inválido, bad_request."""
    net = _users(esp_base, alejo="user", benchmaster="archiver")
    for h in (flash_header(b"x", user="alejo", key="lo-que-sea"), flash_header(b"x", user="nadie", key="mal"),
              flash_header(b"x", key="sola")):
        msgs = request(h, peer=net.ip("alejo"))
        assert msgs[0]["error"] == "unauthorized" and "Tailscale" in msgs[0]["message"], msgs
    assert request(_person_header(b"x", agent="Mal Nombre"), peer=net.ip("alejo"))[0]["error"] == "bad_request"
    assert not (esp_base / "locks" / "ttyUSB0").exists()


def test_flash_owner_rules(esp_base):
    """El usuario flashea la placa que tiene su agente (y el lock sigue siendo del agente); un hermano no; otro
    usuario no."""
    net = _users(esp_base, alejo="user", facu="user")
    (esp_base / "locks").mkdir()
    lock = esp_base / "locks" / "ttyUSB0"
    lock.write_text("alejo/a:~auth")
    payload = make_artifact()
    assert final(request(_person_header(payload), payload, peer=net.ip("alejo")))["ok"]
    assert _flash_lock(esp_base) == ("alejo/a", "~auth")
    msgs = request(_person_header(payload, agent="b"), payload, peer=net.ip("alejo"))
    assert msgs[0]["error"] == "device_locked" and "agente" in msgs[0]["message"]
    msgs = request(_person_header(payload), payload, peer=net.ip("facu"))
    assert msgs[0]["error"] == "device_locked"


def test_flash_with_pair_still_works_in_optional_and_not_in_required(esp_base):
    _users(esp_base, "optional")
    payload = make_artifact()
    assert final(request(flash_header(payload), payload))["ok"]
    (esp_base / "locks" / "ttyUSB0").unlink()
    _users(esp_base, "required")
    msgs = request(flash_header(payload), payload)
    assert msgs[0]["error"] == "unauthorized" and "usuario" in msgs[0]["message"]
    (esp_base / "api_token").write_text("s3cret")          # admin heredado: el token + el par
    assert final(request(flash_header(payload, token="s3cret"), payload))["ok"]


def test_flash_pair_can_not_fake_an_auth_lock(esp_base):
    msgs = request(flash_header(b"x", lock_user="alejo", lock_token="~auth"))
    assert msgs[0]["error"] == "lock_credentials_required"


def test_unlock_by_owner_of_the_agent(esp_base):
    net = _users(esp_base, alejo="user")
    (esp_base / "locks").mkdir()
    (esp_base / "locks" / "ttyUSB0").write_text("alejo/ota:~auth")
    assert request({"action": "unlock"}, peer=net.ip("alejo"))[0]["ok"]
    assert not (esp_base / "locks" / "ttyUSB0").exists()


# ---------- F2 (spec bench-v3 §5.2, D7): sesión de agente y lock del flash con vencimiento ----------

def test_flash_with_session_dies_with_the_session(esp_base):
    import time
    from server import locks, sessions
    net = _users(esp_base)
    payload = make_artifact()
    done = final(request(_person_header(payload, agent="ota", session="sess-0001"), payload, peer=net.ip("alejo")))
    assert done["ok"], done
    assert _flash_lock(esp_base, session="sess-0001", ttl=24 * 3600) == ("alejo/ota", "~auth")
    assert sessions.get("sess-0001")["principal"] == "alejo/ota"
    later = time.time() + sessions.LEASE_S + sessions.GRACE_S + 1
    assert locks.read("ttyUSB0", later) is None                 # sesión muerta = sin lock
    assert sessions.reap(later)[0]["released"] == ["ttyUSB0"]
    assert not (esp_base / "locks" / "ttyUSB0").exists()


def test_flash_session_of_another_principal_is_rejected(esp_base):
    from server import sessions
    net = _users(esp_base, alejo="user", facu="user")
    sessions.touch("sess-0001", "facu")
    msgs = request(_person_header(b"x", session="sess-0001"), peer=net.ip("alejo"))
    assert msgs[0]["error"] == "session_mismatch"


def test_flash_lock_is_renewed_by_flashing_again_and_does_not_block_the_console(esp_base):
    """D7: 4 h desde el último flash; tipo flash: la consola de otros sigue andando (no es una reserva)."""
    import time
    from server import locks
    (esp_base / "locks").mkdir()
    old = int(time.time()) + 60
    (esp_base / "locks" / "ttyUSB0").write_text(f"alejo:t0k:{old}:AABBCCDDEEFF::flash")
    payload = make_artifact()
    assert final(request(flash_header(payload), payload))["ok"]
    lock = locks.read("ttyUSB0")
    assert lock.expires > old + 3600 and lock.kind == "flash" and not lock.reservation


def test_flash_claims_a_hold_of_the_waiting_principal(esp_base):
    import time
    net = _users(esp_base, alejo="user", facu="user")
    (esp_base / "locks").mkdir()
    (esp_base / "locks" / "ttyUSB0").write_text(f"alejo:~auth:{int(time.time()) + 300}:AABBCCDDEEFF::hold")
    payload = make_artifact()
    msgs = request(_person_header(payload), payload, peer=net.ip("facu"))
    assert msgs[0]["error"] == "device_locked" and "espera" in msgs[0]["message"]
    assert final(request(_person_header(payload), payload, peer=net.ip("alejo")))["ok"]
    assert _flash_lock(esp_base) == ("alejo", "~auth")


# ---------- D15: el flash por la persona de Tailscale (sin user/key) ----------

def test_flash_as_the_tailscale_person(esp_base, monkeypatch):
    import common
    from server import auth, tsid
    doc, _ = common.users_change(common.empty_users_doc(), "add", "alejo", tailscale=["alejo@sensify.com"],
                                 with_key=False)
    (esp_base / "meta").mkdir(exist_ok=True)
    (esp_base / "meta" / "users.json").write_text(json.dumps(doc))
    whois = {"100.101.1.2": {"Node": {"Tags": []}, "UserProfile": {"LoginName": "alejo@sensify.com"}},
             "100.101.9.9": {"Node": {"Tags": ["tag:bench"]}, "UserProfile": {"LoginName": "tagged-devices"}}}
    monkeypatch.setattr(auth, "tailscale", tsid.TailscaleIdentity(whois=whois.get, self_ips=lambda: set()))
    h = flash_header(b"", agent="ci")
    del h["lock_user"], h["lock_token"]
    who = protocol.flash_auth(h, CFG, "100.101.1.2")
    assert (who.user, who.token, who.how) == ("alejo/ci", "~auth", "tailscale")
    tagged = protocol.flash_auth(h, CFG, "100.101.9.9")       # un nodo con tag y sin par: el camino de siempre
    assert (tagged.how, tagged.user) == ("pair", "")           # (después, LockStore: lock_credentials_required)
    assert protocol.flash_auth(flash_header(b""), CFG, "100.101.9.9").how == "pair"
