import dataclasses
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
from typing import Optional

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from common import mac_to_sn_sfy, hw_model_from_project_name
from server import board_meta, history, locks, notes, paths, runstate, testrun

# Vida de la nota (notes.py): atada a un lock o con vencimiento. Sin ninguna, para siempre.
NOTE_LIFE_KEYS = ("note_lock", "note_expires")


class DevicesFileCorrupt(ValueError):
    """devices.json no es JSON válido: no se escribe encima (se perderían los nombres)."""


class DevicesFile:
    """Process-safe read/write de devices.json (fcntl.flock). Ver paths.devices_file()."""

    def __init__(self, path: Optional[pathlib.Path] = None):
        self._fixed_path = path
        self._lock = threading.Lock()

    @property
    def _path(self) -> pathlib.Path:
        # Sin path fijo, el de ESP_BASE en cada uso (como paths.*): el de api.py se crea al importar
        return self._fixed_path or paths.devices_file()

    def _update(self, updater, silent: bool = True, write: bool = True):
        """Leer-modificar-escribir bajo el flock. write=False: solo leer con el lock tomado
        (para decidir algo de otro archivo sin que devices.json cambie en el medio).
        Lo escribe en el lugar (r+, sin archivo temporal): /opt/esp es root 755 y el api
        (sfypi) no puede crear archivos ahí, pero devices.json es 666 (install.sh)."""
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.touch(mode=0o666, exist_ok=True)
                with open(self._path, "r+") as f:
                    fcntl.flock(f, fcntl.LOCK_EX)
                    try:
                        content = f.read()
                        try:
                            data = json.loads(content) if content.strip() else {}
                        except ValueError as e:
                            raise DevicesFileCorrupt(f"{self._path} ilegible: {e}")
                        if not isinstance(data, dict):
                            raise DevicesFileCorrupt(f"{self._path} no es un objeto JSON")
                        updater(data)
                        if not write:
                            return
                        f.seek(0)
                        f.truncate()
                        f.write(json.dumps(data, indent=2))
                        # El flush tiene que pasar ANTES de soltar el flock: f.write()
                        # solo llega al buffer de Python, y el cierre del `with` (que
                        # es lo que flushea) ocurre despues del LOCK_UN. Sin esto, dos
                        # procesos que registran MAC a la vez (ej. devremote --reset,
                        # que levanta todos los devices juntos) intercalan truncate y
                        # flush, y el archivo queda con un JSON corto + la cola del
                        # anterior -> "Extra data" al parsear.
                        f.flush()
                        os.fsync(f.fileno())
                    finally:
                        fcntl.flock(f, fcntl.LOCK_UN)
                try:
                    self._path.chmod(0o666)
                except Exception:
                    pass
            except Exception:
                if not silent:
                    raise

    def register_mac(self, mac: str, sn: str):
        """Create entry for MAC if not present. device_key defaults to SN."""
        def _do(data):
            key = mac.upper()
            if key not in data:
                data[key] = {"device_key": sn, "hw_model": None}
        self._update(_do)

    def update_hw_model(self, mac: str, hw_model: str):
        def _do(data):
            entry = data.get(mac.upper())
            if entry is not None:
                entry["hw_model"] = hw_model
        self._update(_do)

    def update_device_key(self, mac: str, device_key: str):
        def _do(data):
            mac_up = mac.upper()
            if mac_up not in data:
                data[mac_up] = {"device_key": device_key, "hw_model": None}
            else:
                data[mac_up]["device_key"] = device_key
        self._update(_do, silent=False)

    def locked(self, fn):
        """fn(data) con el flock de devices.json tomado, sin escribirlo. Devuelve lo que devuelve fn."""
        out = []
        self._update(lambda data: out.append(fn(data)), silent=False, write=False)
        return out[0] if out else None

    def set_meta(self, mac: str, user: Optional[str], note: Optional[str] = None, props: Optional[dict] = None,
                 props_add: Optional[dict] = None, props_remove: Optional[dict] = None,
                 ack: bool = False, now: Optional[dt.datetime] = None, note_life: Optional[dict] = None,
                 ack_note: Optional[str] = None) -> dict:
        """Nota, propiedades y/o ACK de una placa, en un solo leer-modificar-escribir con el
        flock. ack: da por vistos los problemas hasta ahora (ack_at, ack_by; ver acked()); ack_note: qué pasó (la
        del ACK anterior se pisa, y sin texto se borra). Las propiedades se validan contra el catálogo **con el lock tomado**
        (board_meta.plan_props): un valor que otro borra en el medio no se cuela (la baja
        también chequea "en uso" con este lock). note: None = no tocarla, "" = borrarla. note_life: cuánto vive
        una nota con texto (notes.life: note_lock / note_expires; None o {} = para siempre); se aplica aunque el
        texto sea el mismo.
        Devuelve {"entry", "note_changed", "props_changes"}. KeyError si la MAC no está;
        board_meta.MetaError si un valor no es válido; DevicesFileCorrupt."""
        out = {}
        stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")

        def _do(data):
            key = mac.upper()
            if key not in data:
                raise KeyError(mac)
            props_ops = board_meta.plan_props(props, props_add, props_remove)
            entry = data[key]
            out["note_changed"] = False
            if note is not None:
                out["note_changed"] = note != (entry.get("note") or "")
                for k in NOTE_LIFE_KEYS:
                    entry.pop(k, None)
                if note:
                    if out["note_changed"]:
                        entry.update(note=note, note_by=user, note_at=stamp)
                    entry.update(note_life or {})
                else:
                    for k in ("note", "note_by", "note_at"):
                        entry.pop(k, None)
            new, changes = board_meta.apply_props(entry.get("props") or {}, props_ops or {})
            if new:
                entry["props"] = new
            else:
                entry.pop("props", None)
            out["props_changes"] = changes
            if ack:
                entry.update(ack_at=stamp, ack_by=user)
                if ack_note:
                    entry["ack_note"] = ack_note
                else:
                    entry.pop("ack_note", None)
            out["entry"] = dict(entry)
        self._update(_do, silent=False)
        return out

    def clear_notes(self, reason_of) -> list:
        """Borra las notas para las que reason_of(entry) da un motivo (notes.ended); lo vuelve a preguntar con el
        flock tomado. Sin candidatas no escribe. Devuelve [(MAC, nota, motivo)]."""
        if not any(reason_of(e) for e in self.get_all().values() if isinstance(e, dict)):
            return []
        out = []

        def _do(data):
            for mac, entry in data.items():
                reason = reason_of(entry) if isinstance(entry, dict) else None
                if reason:
                    out.append((mac, entry.get("note"), reason))
                    for k in ("note", "note_by", "note_at") + NOTE_LIFE_KEYS:
                        entry.pop(k, None)
        self._update(_do, silent=False)
        return out

    def props_in_use(self, cat: str, value: str, data: Optional[dict] = None) -> list:
        """Placas (device_key o MAC) que tienen `cat=value` (de `data` si viene: ya leído con el lock)."""
        users = []
        for mac, entry in (self.get_all() if data is None else data).items():
            v = (entry.get("props") or {}).get(cat)
            if v == value or (isinstance(v, list) and value in v):
                users.append(entry.get("device_key") or mac)
        return users

    def get_all(self) -> dict:
        with self._lock:
            if not self._path.exists():
                return {}
            try:
                # Lock compartido: sin esto se puede leer un archivo a medio
                # reescribir por otro proceso.
                with open(self._path, "r") as f:
                    fcntl.flock(f, fcntl.LOCK_SH)
                    try:
                        content = f.read()
                    finally:
                        fcntl.flock(f, fcntl.LOCK_UN)
                return json.loads(content) if content.strip() else {}
            except Exception as e:
                # Devolver {} es el fallback, pero en silencio esconde un
                # devices.json corrupto: el dashboard lista los devices sin sus
                # nombres y nadie se entera hasta que falla un rename.
                print(f"[device_registry] devices.json ilegible: {e}", flush=True)
                return {}

    def resolve_board(self, key: str) -> Optional[str]:
        """device_key, SN o MAC (con o sin separadores) → MAC como está en
        devices.json. Una MAC que no está en devices.json pero tiene
        devices/<MAC>/ también vale. None si no hay placa."""
        key = (key or "").strip()
        if not key:
            return None
        data = self.get_all()
        bare = key.upper().replace(":", "").replace("-", "")
        if re.fullmatch(r"[0-9A-F]{12}", bare):
            for mac in data:
                if mac.upper().replace(":", "") == bare:
                    return mac
            if paths.device_home(bare).is_dir():
                return ":".join(bare[i:i + 2] for i in range(0, 12, 2))
        for mac, entry in data.items():
            if entry.get("device_key") == key:
                return mac
        for mac in data:
            try:
                if mac_to_sn_sfy(mac).upper() == key.upper():
                    return mac
            except Exception:
                continue
        return None

    def find_by_key(self, device_key: str) -> Optional[tuple]:
        """Return (mac, entry) for the given device_key, or None."""
        for mac, entry in self.get_all().items():
            if entry.get("device_key") == device_key:
                return mac, entry
        return None


@dataclasses.dataclass
class DeviceInfo:
    tty: str
    tty_name: str
    port_tcp: int
    status: str
    last_flash_ts: Optional[str]
    last_flash_user: Optional[str]
    mac: Optional[str]
    sn: Optional[str]
    device_key: Optional[str]
    hw_model: Optional[str]
    fw_project: Optional[str]
    fw_version: Optional[str]
    fw_idf: Optional[str]
    lock_user: Optional[str]
    # Estado de la FSM del proceso del device (discovering, monitoring, flashing,
    # erasing, unknown, disconnected). None si no hay proceso vivo que lo publique.
    state: Optional[str] = None
    # Lo que SerialWatch publica en run/<tty>.json: reinicios, panics, boot loop.
    health: Optional[dict] = None
    # Cómo terminó el último flasheo (result.json). None si no hay o es anterior a result.json.
    last_flash_ok: Optional[bool] = None
    # Vencimiento del lock si es una reserva (ISO con el offset de la Pi, y en
    # epoch); None si es el lock permanente del flash o no hay lock. Un lock
    # vencido no aparece.
    lock_expires: Optional[str] = None
    lock_expires_epoch: Optional[int] = None
    # Qué es el lock (F2/D7/D11): reservation | flash | hold; y la sesión de agente que lo tiene (si tiene). Con
    # lock_kind "flash" lock_expires puede venir igual (D7: el del flash vence a las 4 h): no bloquea la consola.
    lock_kind: Optional[str] = None
    lock_session: Optional[str] = None
    # Nota y propiedades de la placa (devices.json, por MAC; board_meta). note_at: ISO con la zona de la Pi.
    note: Optional[str] = None
    note_by: Optional[str] = None
    note_at: Optional[str] = None
    # Cuánto vive la nota (notes.py): note_expires (ISO con la zona de la Pi) y/o note_on_release (se borra al
    # soltarse la reserva con la que se escribió). Sin ninguno, para siempre.
    note_expires: Optional[str] = None
    note_on_release: bool = False
    props: dict = dataclasses.field(default_factory=dict)
    # Última escritura del log de la sesión (epoch): el dashboard marca "sin log"
    # una placa que monitorea pero no imprime nada hace rato.
    last_log_epoch: Optional[float] = None
    # ACK de los problemas (devices.json): ack_at ISO con la zona de la Pi. acked: qué de `health`
    # quedó antes del ACK y ya no cuenta como problema ({"panic": bool, "reset": bool}; ver acked()).
    ack_at: Optional[str] = None
    ack_by: Optional[str] = None
    ack_note: Optional[str] = None      # qué pasó, según quien hizo el ACK
    acked: Optional[dict] = None
    # Última corrida de `espbench test` (testrun.view: status running | done | aborted | interrupted, progreso y
    # resultado). Sus reinicios y panics también van en `acked`: no son problemas de la placa.
    test: Optional[dict] = None


def _epoch(ts: Optional[str]) -> Optional[float]:
    """ISO con o sin zona (sin zona = hora local de la Pi, como la escribe SerialWatch) → epoch."""
    try:
        return dt.datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return None


def acked(health: Optional[dict], ack_at: Optional[str], test_windows=(), now: Optional[float] = None) -> Optional[dict]:
    """Qué problemas de `health` no cuentan: el último panic y el último reset anormal que SerialWatch publica son
    de antes (o del mismo segundo) que ack_at, o pasaron durante una corrida de tests (test_windows, de
    testrun.windows: un multietapa reinicia a propósito, un test puede esperar un panic). None sin ACK ni corridas.
    Un boot loop en curso no lo cubre el ACK (está pasando ahora), sí una corrida en curso o recién terminada."""
    ack = _epoch(ack_at)
    wins = list(test_windows or [])
    if ack is None and not wins:
        return None
    h = health or {}

    def covered(ev):
        t = _epoch((ev or {}).get("ts"))
        return t is not None and ((ack is not None and t <= ack) or testrun.in_windows(t, wins))
    out = {"panic": covered(h.get("last_panic")), "reset": covered(h.get("last_reset"))}
    if wins:
        out["boot_loop"] = testrun.loop_covered(wins, time.time() if now is None else now)
    return out


class DeviceRegistry:
    def __init__(self, dev_dir: str = "/dev", jobs_dir: Optional[str] = None,
                 devices_file: Optional[DevicesFile] = None):
        self._dev_dir = pathlib.Path(dev_dir)
        self._jobs_dir = pathlib.Path(jobs_dir) if jobs_dir else paths.jobs_dir()
        self._devices_file = devices_file or DevicesFile()

    def list_devices(self) -> list[DeviceInfo]:
        return [self._build_device_info(name) for name in self._device_names()]

    def _device_names(self) -> list:
        """Un device por puerto físico: /dev/esp-slotK si su puerto está mapeado
        en slots.conf (symlink estable que crea udev), si no /dev/ttyUSBN. El
        ttyUSBN al que apunta un slot no se lista dos veces."""
        slots = list(self._dev_dir.glob("esp-slot*"))
        claimed = {os.path.realpath(s) for s in slots}
        ttys = [t for t in self._dev_dir.glob("ttyUSB*") if os.path.realpath(t) not in claimed]
        return sorted((p.name for p in slots + ttys), key=_natural_key)

    def get_device(self, tty_name: str) -> Optional[DeviceInfo]:
        if not (self._dev_dir / tty_name).exists():
            return None
        return self._build_device_info(tty_name)

    def get_device_by_key(self, device_key: str) -> Optional[DeviceInfo]:
        result = self._devices_file.find_by_key(device_key)
        if result is None:
            return None
        mac, _ = result
        for tty_name in self._device_names():
            tty_mac = self._get_tty_mac(tty_name)
            if tty_mac and tty_mac.upper() == mac.upper():
                return self._build_device_info(tty_name)
        return None

    def update_device_key(self, mac: str, device_key: str):
        self._devices_file.update_device_key(mac, device_key)

    @staticmethod
    def _get_tty_mac(tty_name: str, state: Optional[dict] = None) -> Optional[str]:
        """La MAC la publica el proceso del device en run/<tty>.json. El archivo
        logs/<tty>/mac es del esquema anterior (sesiones viejas todavía vivas)."""
        state = state if state is not None else runstate.read(tty_name)
        if state and state.get("mac"):
            return state["mac"]
        f = paths.mac_file(tty_name)
        try:
            if f.exists():
                return f.read_text().strip() or None
        except Exception:
            pass
        return None

    def _build_device_info(self, tty_name: str) -> DeviceInfo:
        state = runstate.read(tty_name) or {}
        now = time.time()
        # El puerto lo decide la capa de infra y llega por --control-port; el
        # proceso lo publica. Derivarlo del nombre es solo el fallback.
        port_tcp = state.get("tcp_port") or 5000 + self._parse_tty_number(tty_name)
        # El firmware lo publica el proceso del device (SerialWatch), que ve todo el serial.
        fw = {f"fw_{key}": value for key, value in (state.get("fw") or {}).items() if value}
        mac = self._get_tty_mac(tty_name, state)
        sn = device_key = hw_model = None
        entry = {}
        if mac:
            try:
                sn = mac_to_sn_sfy(mac)
            except Exception:
                pass
            entry = self._devices_file.get_all().get(mac.upper(), {})
            device_key = entry.get("device_key")
            hw_model   = entry.get("hw_model")
            if hw_model is None and fw.get("fw_project"):
                hw_model = hw_model_from_project_name(fw["fw_project"])
                self._devices_file.update_hw_model(mac, hw_model)
        last_flash_ts = self._get_last_flash_ts(tty_name, mac)
        latest = history.list_jobs(tty_name, mac, limit=1)
        last_flash_ok = latest[0]["ok"] if latest and latest[0]["ts"] == last_flash_ts else None
        lock = locks.read(tty_name)
        note_on = entry.get("note") and not notes.ended(entry, now)    # la que venció y el reaper no barrió no va
        return DeviceInfo(
            tty=str(self._dev_dir / tty_name),
            tty_name=tty_name,
            port_tcp=port_tcp,
            status=self._get_status(tty_name, state),
            last_flash_ts=last_flash_ts,
            last_flash_user=self._get_last_flash_user(tty_name, mac),
            mac=mac,
            sn=sn,
            device_key=device_key,
            hw_model=hw_model,
            fw_project=fw.get("fw_project"),
            fw_version=fw.get("fw_version"),
            fw_idf=fw.get("fw_idf"),
            lock_user=lock.user if lock else None,
            state=self._live_state(state),
            health=state.get("health"),
            last_flash_ok=last_flash_ok,
            lock_expires=lock.expires_iso_tz() if lock else None,
            lock_expires_epoch=lock.expires if lock else None,
            lock_kind=lock.kind_name if lock else None,
            lock_session=lock.session if lock else None,
            note=entry.get("note") if note_on else None,
            note_by=entry.get("note_by") if note_on else None,
            note_at=entry.get("note_at") if note_on else None,
            note_expires=entry.get("note_expires") if note_on else None,
            note_on_release=bool(note_on and entry.get("note_lock")),
            props={k: v for k, v in (entry.get("props") or {}).items() if k in board_meta.CATEGORY_IDS},
            last_log_epoch=self._log_mtime(state),
            ack_at=entry.get("ack_at"),
            ack_by=entry.get("ack_by"),
            ack_note=entry.get("ack_note"),
            acked=acked(state.get("health"), entry.get("ack_at"), testrun.windows(mac, now) if mac else (), now),
            test=testrun.view(mac, now) if mac else None,
        )

    @staticmethod
    def _log_mtime(state: dict) -> Optional[float]:
        try:
            return os.stat(state["log_path"]).st_mtime if state.get("log_path") else None
        except OSError:
            return None

    @staticmethod
    def _get_last_flash_user(tty_name: str, mac: Optional[str] = None) -> Optional[str]:
        files = ([paths.device_last_user(mac)] if mac else []) + [paths.last_user_file(tty_name)]
        for f in files:
            try:
                if f.exists():
                    return f.read_text().strip() or None
            except Exception:
                pass
        return None

    @staticmethod
    def _parse_tty_number(tty_name: str) -> int:
        """Fallback para sesiones viejas que no publican tcp_port: ttyUSBN / esp-slotK → N/K."""
        m = re.search(r"(\d+)$", tty_name)
        return int(m.group(1)) if m else 0

    @staticmethod
    def _live_state(state: dict) -> Optional[str]:
        if not state:
            return None
        if state.get("state") == "disconnected":
            return "disconnected"
        return state.get("state") if runstate.pid_alive(state.get("pid")) else None

    def _get_status(self, tty_name: str, state: Optional[dict] = None) -> str:
        """RUNNING si el proceso del device publica estado y sigue vivo. Sin
        estado runtime (sesión con código anterior) se infiere por tmux."""
        if state:
            live = self._live_state(state)
            return "RUNNING" if live and live != "disconnected" else "DOWN"
        try:
            result = subprocess.run(
                ["tmux", "has-session", "-t", f"esp32_{tty_name}"],
                capture_output=True,
            )
            return "RUNNING" if result.returncode == 0 else "DOWN"
        except FileNotFoundError:
            return "DOWN"

    def _get_last_flash_ts(self, tty_name: str, mac: Optional[str] = None) -> Optional[str]:
        """Más reciente entre devices/<mac>/jobs/ (si se conoce la MAC) y los jobs
        por tty del esquema anterior (jobs/job_*_<tty>). Sin fallback a
        "cualquier job": devolvía el flasheo de otro device."""
        job_dirs = []
        if mac:
            mac_jobs = paths.device_jobs_dir(mac)
            if mac_jobs.is_dir():
                job_dirs += list(mac_jobs.glob("job_*"))
        if self._jobs_dir.exists():
            job_dirs += list(self._jobs_dir.glob(f"job_*_{tty_name}"))
        stamps = [ts for ts in (self._parse_job_timestamp(d.name) for d in job_dirs) if ts]
        return max(stamps) if stamps else None

    @staticmethod
    def _parse_job_timestamp(dirname: str) -> Optional[str]:
        prefix = "job_"
        if not dirname.startswith(prefix):
            return None
        parts = dirname[len(prefix):].split("_")
        if len(parts) < 2:
            return None
        date_part, time_part = parts[0], parts[1]
        if len(date_part) != 8 or len(time_part) != 6:
            return None
        y, mo, d = date_part[:4], date_part[4:6], date_part[6:]
        h, mi, s = time_part[:2], time_part[2:4], time_part[4:]
        return f"{y}-{mo}-{d}T{h}:{mi}:{s}"


def _natural_key(name: str):
    """esp-slot2 < esp-slot10 < ttyUSB0 < ttyUSB10 (no orden alfabético)."""
    m = re.match(r"(\D*)(\d*)$", name)
    return (m.group(1), int(m.group(2)) if m.group(2) else -1)
