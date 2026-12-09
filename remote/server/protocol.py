#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
protocol.py — protocolo TCP de control para flasheo remoto de ESP32.

Una conexión = un pedido (upload_and_flash, pull_and_flash o unlock). Flujo:

    authenticate → validate_action → LockStore (unlock termina acá)
    → ACK → receive_artifact → extract_artifact
    → monitor_paused { verificar MAC → run_flash } → copiar .elf → respuesta
    → borrar los binarios del job (D8: quedan job.log, result.json y firmware.elf)

monitor_paused pasa por la FSM del device (start_flash/finish_flash): no se
flashea en medio de un erase, y mientras dura el proceso no se deja matar por
una señal. Los datos del flash (job, .elf, último usuario) van a
devices/<mac>/ si se conoce la MAC; si no, a las rutas por tty de siempre.

Cada paso es una función con entrada y salida propias, testeable con fakes
(ver tests/test_protocol.py). Antes todo esto era una única función de 375
líneas que solo se podía probar con socket, esptool y monitor reales.

Las herramientas externas (buscar esptool, leer MAC, armar y correr comandos)
llegan en FlashTools, así los tests corren sin hardware.
"""
import contextlib
import dataclasses
import datetime as dt
import json
import logging
import os
import pathlib
import shutil
import socket
import sys
import time
import zipfile
from typing import Callable, Optional
from urllib.request import Request, urlopen

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from common import recv_msg, send_msg, sha256_file
from server import auth, locks, paths, sessions, taglog, users
from server.flash import build_esptool_cmd, find_esptool_cmd, read_mac, run_cmd
from server.device import Device, DeviceState, InvalidTransition

TAG = "protocol"

CHUNK_SIZE = 1024 * 1024
CHUNK_PROGRESS_INTERVAL = 5 * CHUNK_SIZE
TCP_BACKLOG = 5
TIMEOUT_DOWNLOAD = 120  # segundos
ACTIONS = ("upload_and_flash", "pull_and_flash", "unlock")
APP_OFFSETS = ("0x10000", "0x120000")
ESPTOOL_RC_HINTS = {
    0: "OK",
    1: "Error general de esptool.",
    2: "Error fatal de conexión: boot mode incorrecto, chip no responde o puerto ocupado.",
    -1: "Error interno al lanzar esptool.",
}

# Lo que imprime esptool (4.x y 5.x, cmds.write_flash) cuando no puede escribir cifrado porque el chip no tiene la
# key de flash encryption: sin key no hay encryption, y escribir en plano es lo correcto. Cualquier otro rc=2 con
# --encrypt (no conectó, se cortó a mitad, dirección sin alinear) puede ser una placa con encryption en modo
# development: esptool la deja escribir en plano y queda en loop en el ROM (`invalid header`). Ahí no se reintenta.
ENCRYPT_UNAVAILABLE = ("Can't perform encrypted flash write", "Flash encryption key is not programmed")
NO_PLAIN_RETRY_HINT = (ESPTOOL_RC_HINTS[2] + " Con --encrypt no se reintenta en plano: esptool no dijo que el chip "
                       "no tenga la key de flash encryption, y escribir en plano una placa cifrada la deja en loop en "
                       "el ROM. Si el chip no usa encryption, flashear con --no-encrypt.")


def encrypt_unavailable(lines) -> bool:
    """La salida de un write_flash --encrypt dice que el chip no tiene flash encryption (no tiene la key)."""
    text = "\n".join(lines)
    return all(m in text for m in ENCRYPT_UNAVAILABLE)


def ensure_dir(p: pathlib.Path):
    p.mkdir(parents=True, exist_ok=True)


@dataclasses.dataclass
class FlashTools:
    """Todo lo que protocol necesita de afuera. En tests se reemplaza por fakes."""
    find_esptool: Callable[[], list] = find_esptool_cmd
    read_mac: Callable[[str], Optional[str]] = read_mac
    build_cmd: Callable = build_esptool_cmd
    run: Callable = run_cmd


@dataclasses.dataclass
class FlashResult:
    rc_erase: int
    rc_write: int
    pairs: list
    started_at: str
    finished_at: str
    hint: Optional[str] = None      # error_hint propio (le gana al de ESPTOOL_RC_HINTS)

    @property
    def ok(self) -> bool:
        return self.rc_erase == 0 and self.rc_write == 0

    @property
    def missing_app(self) -> bool:
        return not any(off in APP_OFFSETS for off, _ in self.pairs)


class RequestRejected(Exception):
    """Pedido rechazado con una respuesta de error ya armada para el cliente."""

    def __init__(self, response: dict):
        super().__init__(response.get("error"))
        self.response = response


# ---------- 1. autenticación y acción ----------

def authenticate(header: dict, token: str) -> None:
    if token and not auth.same_secret(str(header.get("token") or ""), token):
        taglog.warn(TAG, "token inválido, rechazando conexión")
        raise RequestRejected({"ok": False, "error": "unauthorized"})


@dataclasses.dataclass
class FlashAuth:
    """Quién pide el flash: el holder del lock (user, token) y cómo se identificó (`how`: user | pair, para el
    evento). Con usuario, `user` es el principal y `token` el centinela ~auth (locks.AUTH_TOKEN)."""
    user: str
    token: str
    how: str
    session: Optional[str] = None     # sesión de agente (F2): el lock del flash muere con ella


def _person_user(header: dict, peer: Optional[str]):
    """D15: sin user/key, la persona de Tailscale de la IP que se conectó (auth.tailscale: whois) si es un usuario
    de users.json. None si no hay (sin tailscaled, un nodo con tag, nadie con ese login)."""
    if not peer or not auth.tailscale.enabled:
        return None
    try:
        doc = users.load()
        if doc is None:
            return None
        ident = auth.identify(None, header.get("agent"), person=lambda: auth.tailscale.identify(peer, {}))
    except (users.UsersConfigError, auth.Denied, auth.AuthConfigError):
        return None
    return ident if ident.is_user else None


def _with_session(header: dict, ident) -> Optional[str]:
    sid = str(header.get("session") or "").strip() or None
    if sid:
        try:
            sessions.touch(sid, ident.principal)
        except sessions.SessionError as e:
            raise RequestRejected({"ok": False, "error": e.error, "message": e.message})
    return sid


def flash_auth(header: dict, cfg: dict, peer: Optional[str] = None) -> FlashAuth:
    """docs/specs/bench-v3.md §4.2: si el header trae `user` + `key` (y opcional `agent`), se validan contra
    users.json y reemplazan al token y al par. Si no, la persona de Tailscale de `peer` (D15) si es un usuario. Si
    no, el camino de siempre (token + lock_user/lock_token), que en mode required solo vale con el api_token (admin
    heredado, §4.7)."""
    if not (header.get("user") or header.get("key")):
        ident = _person_user(header, peer)
        if ident is not None:
            if auth.allowed(ident, "write") is not None:
                raise RequestRejected({"ok": False, "error": "forbidden",
                                       "message": f"{ident.principal} ({ident.role}) no puede flashear"})
            return FlashAuth(ident.principal, locks.AUTH_TOKEN, "tailscale", _with_session(header, ident))
    if header.get("user") or header.get("key"):
        try:
            doc = users.load()
        except users.UsersConfigError as e:
            taglog.error(TAG, f"users.json ilegible, rechazando: {e}")
            raise RequestRejected({"ok": False, "error": "auth_config", "message": f"users.json del bench: {e}"})
        if doc is None:
            raise RequestRejected({"ok": False, "error": "unauthorized",
                                   "message": "este bench no tiene usuarios (users.json): usá lock_user/lock_token"})
        try:
            ident = auth.check_user(doc, header.get("user"), header.get("key"), header.get("agent"))
        except auth.Denied as e:
            taglog.warn(TAG, f"usuario rechazado: {e.message}")
            raise RequestRejected({"ok": False, "error": "unauthorized" if e.status == 401 else e.error,
                                   "message": e.message})
        if auth.allowed(ident, "write") is not None:
            raise RequestRejected({"ok": False, "error": "forbidden",
                                   "message": f"{ident.principal} ({ident.role}) no puede flashear"})
        return FlashAuth(ident.principal, locks.AUTH_TOKEN, "user", _with_session(header, ident))
    if users.mode() == "required":
        token = flash_token(cfg)
        if not token or not auth.same_secret(str(header.get("token") or ""), token):
            taglog.warn(TAG, "bench con usuarios obligatorios y pedido sin usuario, rechazando")
            raise RequestRejected({"ok": False, "error": "unauthorized",
                                   "message": "este bench pide usuario: user/key (ESPBENCH_USER/ESPBENCH_KEY)"})
    else:
        authenticate(header, flash_token(cfg))
    user = str(header.get("lock_user") or "").strip()
    token = str(header.get("lock_token") or "").strip()
    if token == locks.AUTH_TOKEN:
        raise RequestRejected({"ok": False, "error": "lock_credentials_required",
                               "message": "lock_token no puede ser '~auth'"})
    return FlashAuth(user, token, "pair")


def flash_token(cfg: dict) -> str:
    """--token manda; si no, el de /opt/esp/api_token (el mismo del API, A2).
    Si el archivo existe pero no se puede leer, falla cerrado."""
    if cfg.get("token"):
        return str(cfg["token"])
    try:
        return auth.read_token()
    except auth.AuthConfigError as e:
        taglog.error(TAG, f"token ilegible, rechazando: {e}")
        raise RequestRejected({"ok": False, "error": "auth_config",
                               "message": "el token de la Pi (/opt/esp/api_token) no se puede leer"})


def validate_action(header: dict) -> str:
    action = header.get("action")
    if action not in ACTIONS:
        taglog.error(TAG, f"acción inválida: {action}")
        raise RequestRejected({"ok": False, "error": "bad_action"})
    return action


# ---------- 2. lock por device ----------

class LockStore:
    """Lock de uso de un device (locks.py). Lo toma quien flashea (el principal con `~auth`, o el par); lo sueltan
    él, su usuario o su agente (locks.relation, spec bench-v3 §4.3). Si ya era suyo (una reserva), conserva el
    vencimiento y la MAC: flashear no convierte la reserva en otra cosa. Uno vencido no existe.

    El lock del flash (D7, spec §5.2) ya no es permanente: con sesión de agente vence con la sesión (y a las 24 h
    como tope); sin sesión (un humano con deploy.py) es de 4 h, y volver a flashear lo renueva. Es tipo `flash`:
    no bloquea la consola de los demás, como el permanente de antes."""

    FLASH_HOLD_S = 4 * 3600
    SESSION_FLASH_S = 24 * 3600

    def __init__(self, tty_name: str, mac: Optional[str] = None, now: Callable[[], float] = time.time):
        self.tty_name = tty_name
        self.mac = locks.normalize_mac(mac)
        self._now = now

    def unlock(self, user: str, token: str) -> dict:
        if not user or not token:
            return {"ok": False, "error": "lock_credentials_required"}
        with locks.exclusive(self.tty_name):
            lock = locks.read(self.tty_name)
            if lock is not None:
                rel = locks.relation(lock, user, token)
                if rel == locks.SIBLING:
                    return {"ok": False, "error": "device_locked", "message": f"la tiene tu agente '{lock.user}'"}
                if rel not in locks.MINE:
                    return {"ok": False, "error": "token_mismatch", "message": "Par user/token incorrecto"}
                locks.remove(self.tty_name)
        return {"ok": True, "message": "desbloqueado"}

    def _flash_lock(self, user: str, token: str, session: Optional[str]) -> locks.Lock:
        ttl = self.SESSION_FLASH_S if session else self.FLASH_HOLD_S
        return locks.Lock(user, token, int(self._now()) + ttl, self.mac, session, locks.FLASH)

    def acquire(self, user: str, token: str, session: Optional[str] = None) -> None:
        if not user or not token:
            taglog.warn(TAG, "lock_user/lock_token ausente, rechazando")
            raise RequestRejected({"ok": False, "error": "lock_credentials_required",
                                   "message": "Configurá user/key (o 'lock_user' y 'lock_token' en .flashcfg.json "
                                              "> remote)"})
        if token != locks.AUTH_TOKEN and (not locks.valid_credential(user) or not locks.valid_credential(token)):
            raise RequestRejected({"ok": False, "error": "lock_credentials_required",
                                   "message": "lock_user y lock_token no pueden tener saltos de línea"})
        with locks.exclusive(self.tty_name):
            lock = locks.read(self.tty_name)
            if lock is not None:
                rel = locks.relation(lock, user, token)
                if rel == locks.MISMATCH:
                    taglog.warn(TAG, f"token incorrecto para '{user}'")
                    raise RequestRejected({"ok": False, "error": "token_mismatch", "message": "Token incorrecto"})
                if rel == locks.SIBLING:
                    taglog.warn(TAG, f"device de '{lock.user}', agente hermano de '{user}': rechazando")
                    raise RequestRejected({"ok": False, "error": "device_locked",
                                           "message": f"La tiene tu agente '{lock.user}'"})
                if rel == locks.OTHER:
                    taglog.warn(TAG, f"device bloqueado por '{lock.user}', rechazando '{user}'")
                    what = "en espera para" if lock.hold else "bloqueado por"
                    raise RequestRejected({"ok": False, "error": "device_locked",
                                           "message": f"Dispositivo {what} '{lock.user}'"})
                if lock.reservation and not lock.hold:
                    taglog.info(TAG, f"lock de '{lock.user}': su reserva sigue (vence {lock.expires_iso()})")
                    return
                if not lock.hold and rel != locks.SELF:
                    # el flash de otro principal del mismo usuario: el lock sigue siendo de quien lo tenía, renovado
                    locks.write(self.tty_name, self._flash_lock(lock.user, lock.token, lock.session))
                    taglog.info(TAG, f"lock de '{lock.user}': lo usa '{user}' (mismo usuario), renovado")
                    return
            locks.write(self.tty_name, self._flash_lock(user, token, session))
        taglog.info(TAG, f"lock del flash de '{user}'" + (f" (sesión {session})" if session else " (4 h)"))


# ---------- 3. artefacto ----------

def _verify_sha(artifact: pathlib.Path, expected: Optional[str], what: str) -> None:
    if not expected:
        return
    actual = sha256_file(artifact).lower()
    if actual != expected.lower():
        taglog.error(TAG, f"SHA256 esperado: {expected}, obtenido: {actual}")
        raise ValueError(f"hash SHA256 {what}no coincide")
    taglog.info(TAG, "SHA256 verificado OK")


def receive_artifact(sock, header: dict, action: str, artifact: pathlib.Path,
                     opener: Callable = urlopen) -> None:
    """Upload por el mismo socket, o pull desde artifact_url. Verifica SHA256."""
    if action == "upload_and_flash":
        size = int(header.get("artifact_size") or 0)
        if size <= 0:
            raise ValueError("artifact_size inválido")
        taglog.info(TAG, f"recibiendo artefacto ({size} bytes)")
        remaining = size
        next_report = CHUNK_PROGRESS_INTERVAL
        with artifact.open("wb") as f:
            while remaining > 0:
                chunk = sock.recv(min(CHUNK_SIZE, remaining))
                if not chunk:
                    raise ConnectionError("transferencia interrumpida")
                f.write(chunk)
                remaining -= len(chunk)
                # Cada 5 MB y al final. recv() trae de a pocos KB: no loguear por recv.
                received = size - remaining
                if received >= next_report or remaining == 0:
                    taglog.debug(TAG, f"progreso: {received}/{size} bytes")
                    next_report = received + CHUNK_PROGRESS_INTERVAL
        _verify_sha(artifact, header.get("artifact_sha256"), "")
    else:
        url = header.get("artifact_url")
        if not url:
            raise ValueError("falta artifact_url")
        taglog.info(TAG, f"descargando artefacto desde {url}")
        downloaded = 0
        req = Request(url, headers={"User-Agent": "remote-esp32/1.0"})
        with opener(req, timeout=TIMEOUT_DOWNLOAD) as r, artifact.open("wb") as f:
            while True:
                chunk = r.read(CHUNK_SIZE)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
        taglog.info(TAG, f"descarga completa: {downloaded} bytes")
        _verify_sha(artifact, header.get("artifact_sha256"), "(pull) ")


def extract_artifact(artifact: pathlib.Path, jobdir: pathlib.Path) -> None:
    with zipfile.ZipFile(artifact, "r") as z:
        taglog.debug(TAG, f"archivos en ZIP: {z.namelist()}")
        z.extractall(jobdir)
    if not (jobdir / "flasher_args.json").exists():
        taglog.error(TAG, f"flasher_args.json no encontrado en {jobdir}")
        raise FileNotFoundError("flasher_args.json no encontrado")


def flash_params(header: dict, cfg: dict) -> dict:
    return {
        "chip": header.get("chip") or cfg["chip"],
        "baud": int(header.get("baud") or cfg["flash_baud"]),
        "encrypt": bool(header.get("encrypt", True)),
        "erase": bool(header.get("erase", False)),
    }


# ---------- 4. flash ----------

@contextlib.contextmanager
def monitor_paused(mon, device: Device):
    """FLASHING en la FSM + puerto serie libre para esptool. El monitor se
    relanza y la FSM vuelve al estado previo siempre, aunque el flash explote."""
    device.start_flash()
    try:
        mon.stop()
        yield
    finally:
        _restart_monitor(mon)
        device.finish_flash()


def _restart_monitor(mon) -> None:
    for attempt in (1, 2):
        try:
            mon.start()
            taglog.info(TAG, "monitor reiniciado")
            return
        except Exception as e:
            taglog.error(TAG, f"no se pudo reiniciar el monitor (intento {attempt}): {e}")
            if attempt == 1:
                time.sleep(1)


def run_flash(tools: FlashTools, esptool: list, tty: str, params: dict,
              jobdir: pathlib.Path, job_log=None, on_line=None) -> FlashResult:
    """erase (opcional) + write. Si write falla con rc=2 y había --encrypt, reintenta sin --encrypt solo si esptool
    dijo que el chip no tiene la key de flash encryption (`encrypt_unavailable`); si no, falla con un hint."""
    erase_cmd, write_cmd, pairs = tools.build_cmd(
        esptool, params["chip"], tty, params["baud"], params["encrypt"], params["erase"], jobdir)
    t0 = dt.datetime.now().isoformat()

    def emit(line):
        if on_line:
            on_line(line)

    emit(f"[espbench] artifact OK — {len(pairs)} archivos a flashear")
    for off, path in pairs:
        emit(f"[espbench]   {off}: {pathlib.Path(path).name}")

    rc_erase = 0
    if erase_cmd:
        emit("[espbench] erase_flash...")
        rc_erase = _safe_run(tools, erase_cmd, job_log, on_line, "erase_flash")

    emit("[espbench] write_flash...")
    out = []

    def write_line(line):
        out.append(line)
        emit(line)

    rc_write = _safe_run(tools, write_cmd, job_log, write_line, "write_flash")
    hint = None
    if rc_write == 2 and params["encrypt"]:
        if encrypt_unavailable(out):
            taglog.warn(TAG, "write_flash --encrypt: el chip no tiene key de flash encryption, reintento en plano")
            emit("[espbench] el chip no tiene flash encryption: reintentando sin --encrypt...")
            rc_write = _safe_run(tools, [c for c in write_cmd if c != "--encrypt"],
                                 job_log, on_line, "write_flash sin --encrypt")
        else:
            taglog.error(TAG, "write_flash --encrypt falló con código 2: no se reintenta en plano")
            emit("[espbench] " + NO_PLAIN_RETRY_HINT)
            hint = NO_PLAIN_RETRY_HINT

    return FlashResult(rc_erase, rc_write, pairs, t0, dt.datetime.now().isoformat(), hint)


def _safe_run(tools, cmd, job_log, on_line, what) -> int:
    try:
        rc = tools.run(cmd, job_log, on_line=on_line)
        taglog.info(TAG, f"{what} terminado con código {rc}")
        return rc
    except Exception as e:
        taglog.error(TAG, f"{what}: {e}")
        return -1


def flash_response(result: FlashResult, job_id: str, tty: str, params: dict, job_log_path) -> dict:
    if result.ok:
        status = "parcial (sin aplicación)" if result.missing_app else "exitoso"
    else:
        status = "fallido"
    resp = {
        "ok": result.ok, "job_id": job_id, "started_at": result.started_at,
        "finished_at": result.finished_at, "device": tty, "chip": params["chip"],
        "baud": params["baud"], "erase_rc": result.rc_erase, "write_rc": result.rc_write,
        "pairs": result.pairs, "log_file": str(job_log_path), "status": status,
        "missing_app": result.missing_app,
    }
    if not result.ok:
        failing = result.rc_write if result.rc_write != 0 else result.rc_erase
        resp["error_hint"] = result.hint or ESPTOOL_RC_HINTS.get(failing, f"exit code {failing} desconocido.")
    return resp


@contextlib.contextmanager
def _job_logger(job_id: str, path: pathlib.Path):
    log = logging.getLogger(f"job.{job_id}")
    log.setLevel(logging.INFO)
    log.propagate = False
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    try:
        yield log
    finally:
        log.removeHandler(handler)
        handler.close()


def write_result(jobdir: pathlib.Path, meta: dict, resp: dict) -> None:
    """jobs/<job_id>/result.json: cómo terminó el job, para el historial del
    dashboard. Se escribe también cuando falla antes de flashear."""
    result = {**meta, **{k: v for k, v in resp.items() if k != "phase"}}
    result["ok"] = bool(resp.get("ok"))
    result.setdefault("status", "fallido" if not result["ok"] else "exitoso")
    result.setdefault("finished_at", dt.datetime.now().isoformat(timespec="seconds"))
    try:
        tmp = jobdir / "result.json.tmp"
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        os.replace(tmp, jobdir / "result.json")
    except OSError as e:
        taglog.warn(TAG, f"no se pudo escribir result.json: {e}")


JOB_KEEP = ("job.log", "result.json", "firmware.elf")


def purge_binaries(jobdir: pathlib.Path) -> None:
    """Al terminar un flash (bien o mal) el job se queda solo con job.log, result.json y firmware.elf (spec bench-v3
    §6.3, D8): los bins y el artifact.zip no sirven después del flash (para volver atrás se manda otro firmware) y son
    propiedad intelectual en una máquina que puede estar en un cliente. El .elf queda para el historial (el master lo
    archiva) y current.elf, aparte, para decodificar backtraces en vivo."""
    try:
        entries = list(jobdir.iterdir())
    except OSError:
        return
    for p in entries:
        if p.name in JOB_KEEP and p.is_file() and not p.is_symlink():
            continue
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError as e:
            taglog.warn(TAG, f"no se pudo borrar {p}: {e}")


def record_flash_event(device: Device, job_id: str, user: str, resp: dict,
                       how: Optional[str] = None) -> Optional[str]:
    """Evento `flash` en events.jsonl, con la respuesta final (éxito o fallo). `user` es el principal (o el
    lock_user del par) y `how`, cómo se identificó (user | pair). Devuelve su cursor (None si no se pudo registrar)."""
    ok = bool(resp.get("ok"))
    detail = {"job_id": job_id, "ok": ok, "status": resp.get("status") or ("exitoso" if ok else "fallido"),
              "error": resp.get("error"), "user": user}
    if how:
        detail["auth"] = how
    try:
        return device.device_log.event("flash", detail)
    except Exception as e:
        taglog.warn(TAG, f"no se pudo registrar el evento flash: {e}")
        return None


# ---------- rutas y estado del device ----------

def check_flashable(device: Device) -> None:
    """Rechazar antes del ACK (y antes de recibir el artefacto) si el device no
    puede flashearse ahora: por ejemplo, un erase interactivo en curso."""
    if device.state not in (DeviceState.MONITORING, DeviceState.UNKNOWN):
        taglog.warn(TAG, f"pedido rechazado: device en {device.state.value}")
        raise RequestRejected({"ok": False, "error": "device_busy",
                               "message": f"Device ocupado ({device.state.value})"})


def job_dir(device: Device, job_id: str) -> pathlib.Path:
    """devices/<mac>/jobs/<job_id> si se conoce la MAC (el historial sigue a la
    placa aunque cambie de puerto). Si no, jobs/<job_id>_<tty>: el tty en el
    nombre es lo que usa DeviceRegistry para atribuir el último flasheo."""
    if device.mac:
        return paths.device_jobs_dir(device.mac) / job_id
    return paths.jobs_dir() / f"{job_id}_{device.tty_name}"


def current_elf(device: Device) -> pathlib.Path:
    if device.mac:
        return paths.device_current_elf(device.mac)
    return paths.current_elf_file(device.tty_name)


# ---------- orquestador ----------

def handle_control(sock, cfg: dict, mon, device: Device, tools: Optional[FlashTools] = None) -> None:
    tools = tools or FlashTools()
    tty = cfg["tty"]

    try:
        header = recv_msg(sock)
        try:
            peer = sock.getpeername()[0]
        except (OSError, TypeError, IndexError):
            peer = None                     # socketpair de los tests: sin IP
        who = flash_auth(header, cfg, peer)
        action = validate_action(header)
        lock_store = LockStore(device.tty_name, device.mac)
        user, token = who.user, who.token
        if action == "unlock":
            send_msg(sock, lock_store.unlock(user, token))
            return
        check_flashable(device)
        lock_store.acquire(user, token, who.session)
    except RequestRejected as r:
        send_msg(sock, r.response)
        return

    stream = bool(header.get("stream", False))

    def stream_line(line: str):
        if not stream:
            return
        try:
            send_msg(sock, {"phase": "log", "line": line})
        except Exception:
            pass

    job_id = header.get("job_id") or time.strftime("job_%Y%m%d_%H%M%S")
    jobdir = job_dir(device, job_id)
    ensure_dir(jobdir)
    taglog.info(TAG, f"job {job_id} ({action}) por '{user}'")
    send_msg(sock, {"ok": True, "phase": "ready", "job_id": job_id})
    meta = {"job_id": job_id, "action": action, "user": user, "mac": device.mac,
            "requested_at": dt.datetime.now().isoformat(timespec="seconds")}

    def finish(resp: dict) -> dict:
        """Evento `flash` + result.json, con el cursor del evento en la respuesta.
        Va ANTES de reanudar el monitor: si no, el primer boot del firmware nuevo
        podría quedar con un cursor anterior al del flash (--since flash no lo ve)."""
        cursor = record_flash_event(device, job_id, user, resp, who.how)
        if cursor:
            resp = {**resp, "cursor": cursor}
        write_result(jobdir, meta, resp)
        purge_binaries(jobdir)
        return resp

    artifact = jobdir / "artifact.zip"
    try:
        receive_artifact(sock, header, action, artifact)   # errores -> control_server responde "exception"
        extract_artifact(artifact, jobdir)
    except Exception as e:
        finish({"ok": False, "error": "exception", "message": str(e)})
        raise
    params = flash_params(header, cfg)
    taglog.info(TAG, f"parámetros: chip={params['chip']} baud={params['baud']} "
                     f"encrypt={params['encrypt']} erase={params['erase']}")

    job_log_path = jobdir / "job.log"

    # La respuesta final sale DESPUÉS de monitor_paused: con el monitor relanzado y
    # la FSM de nuevo en monitoring (un send inmediato del cliente ya no da 409).
    final = None
    try:
        with monitor_paused(mon, device), _job_logger(job_id, job_log_path) as job_log:
            try:
                resp = _flash_job(tools, tty, device, params, jobdir, job_log, job_log_path,
                                  job_id, user, stream_line)
            except Exception as e:
                taglog.error(TAG, f"error crítico durante el flash: {e}")
                resp = {"ok": False, "error": "flash_critical_error", "message": str(e)}
            final = finish(resp)
    except Exception as e:      # al pausar o reanudar (FSM, job.log)
        taglog.error(TAG, f"error crítico durante el flash: {e}")
        if final is None:
            final = finish({"ok": False, "error": "flash_critical_error", "message": str(e)})
    send_msg(sock, final)


def _flash_job(tools: FlashTools, tty: str, device: Device, params: dict, jobdir: pathlib.Path,
               job_log, job_log_path: pathlib.Path, job_id: str, user: str, stream_line) -> dict:
    """Con el monitor pausado: esptool, verificación de MAC, flash. Devuelve la
    respuesta final (éxito o error)."""
    try:
        esptool = tools.find_esptool()
    except Exception as e:
        taglog.error(TAG, f"esptool no encontrado: {e}")
        return {"ok": False, "error": "esptool_not_found", "message": str(e)}

    mismatch = _device_changed(tools, tty, device)
    if mismatch:
        return mismatch

    try:
        result = run_flash(tools, esptool, tty, params, jobdir, job_log, on_line=stream_line)
    except Exception as e:
        taglog.error(TAG, f"no se pudieron armar los comandos de flasheo: {e}")
        return {"ok": False, "error": "build_cmd_failed", "message": str(e)}

    resp = flash_response(result, job_id, tty, params, job_log_path)
    taglog.info(TAG, f"resultado: {resp['status']} (erase={result.rc_erase}, write={result.rc_write})")
    if result.ok:
        _after_success(jobdir, device, user)
    return {**resp, "phase": "done"}


def _device_changed(tools: FlashTools, tty: str, device: Device) -> Optional[dict]:
    """El device del puerto tiene que ser el mismo que se identificó al arrancar
    la sesión. Si se cambió de placa sin reiniciar la sesión, no flashear.
    Si la sesión arrancó sin MAC (UNKNOWN) y ahora se puede leer, se adopta."""
    mac_now = tools.read_mac(tty)
    if not mac_now:
        taglog.warn(TAG, "no se pudo leer la MAC antes de flashear (continuando)")
        return None
    if device.mac is None:
        try:
            device.promote(mac_now)
        except InvalidTransition:
            pass
    elif mac_now.upper() != device.mac.upper():
        taglog.error(TAG, f"MAC cambió: registrada={device.mac}, actual={mac_now}")
        return {"ok": False, "error": "device_changed",
                "message": f"Dispositivo cambiado (MAC esperada: {device.mac}). Reiniciar sesión."}
    taglog.info(TAG, f"MAC verificada: {mac_now}")
    return None


def _after_success(jobdir: pathlib.Path, device: Device, user: str) -> None:
    elf = jobdir / "firmware.elf"
    if elf.exists():
        dst = current_elf(device)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(elf, dst)
        taglog.info(TAG, f"firmware.elf → {dst}")
    try:
        f = (paths.device_last_user(device.mac) if device.mac
             else paths.last_user_file(device.tty_name))
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(user)
        f.chmod(0o666)
    except OSError:
        pass


def serve_connection(conn, cfg: dict, mon, device: Device, tools: Optional[FlashTools] = None) -> None:
    """Atiende una conexión y la cierra. Cualquier error no previsto (SHA256,
    ZIP inválido, transferencia cortada) le llega al cliente como "exception"."""
    try:
        handle_control(conn, cfg, mon, device, tools)
    except Exception as e:
        taglog.error(TAG, f"error atendiendo pedido: {e}")
        try:
            send_msg(conn, {"ok": False, "error": "exception", "message": str(e)})
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def control_server(cfg: dict, mon, device: Device, tools: Optional[FlashTools] = None) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", cfg["port"]))
    srv.listen(TCP_BACKLOG)
    taglog.info(TAG, f"escuchando en 0.0.0.0:{cfg['port']} (tty={cfg['tty']})")
    while True:
        conn, addr = srv.accept()
        taglog.info(TAG, f"conexión desde {addr[0]}:{addr[1]}")
        serve_connection(conn, cfg, mon, device, tools)
