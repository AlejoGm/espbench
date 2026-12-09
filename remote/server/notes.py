"""Vida de la nota de una placa (devices.json): atada a la reserva vigente al escribirla, con vencimiento, o para
siempre. Lo que se guarda (`note_lock` / `note_expires`) lo decide `life`; `sweep` borra las que ya no valen (lo
corre el reaper del api cada 30 s y cada endpoint que suelta un lock).

- Con una reserva (o el lock del flash) vigente y sin `ttl_s` ni `keep`: `note_lock` = {tty, user, id}. Se borra
  cuando ese lock deja de estar: liberado, forzado, vencido o con la sesión del agente muerta. Renovar la reserva no
  la cambia (mismo dueño, mismo par). Un hold (la cola de bench-master) no ata.
- `ttl_s`: `note_expires` (ISO con la zona de la Pi). Se borra a esa hora, haya reserva o no.
- `keep`, o una placa libre sin `ttl_s`: para siempre (como antes).
"""
import datetime as dt
import hashlib
import re
import time
from typing import Optional

from server import events, locks, paths, runstate, taglog

TAG = "notes"

TTL_MIN_S = 60
TTL_MAX_S = 30 * 86400
_TTY_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}")


class NoteLifeError(ValueError):
    """Pedido inválido (400 bad_request)."""


def lock_id(lock: locks.Lock) -> str:
    """Huella del dueño del lock (user + token): el token del par es secreto y devices.json es 666."""
    return hashlib.sha256(f"{lock.user}\0{lock.token}".encode()).hexdigest()[:16]


def parse_life(ttl_s, keep) -> tuple:
    """(ttl_s, keep) validados del pedido. NoteLifeError si no."""
    if keep is not None and not isinstance(keep, bool):
        raise NoteLifeError("note_keep tiene que ser true o false")
    if ttl_s is None:
        return None, bool(keep)
    if keep:
        raise NoteLifeError("note_ttl_s o note_keep, no los dos")
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or ttl_s != int(ttl_s):
        raise NoteLifeError("note_ttl_s tiene que ser un entero (segundos)")
    if not TTL_MIN_S <= int(ttl_s) <= TTL_MAX_S:
        raise NoteLifeError(f"note_ttl_s entre {TTL_MIN_S} y {TTL_MAX_S} (30 días): para más, note_keep")
    return int(ttl_s), False


def live_lock(mac: str, now: Optional[float] = None) -> Optional[tuple]:
    """(tty, lock) vigente de la placa (reserva o flash, no hold), o None. Por la MAC del lock o, si no la tiene
    (lock permanente viejo), por la del run/<tty>.json."""
    bare = locks.normalize_mac(mac)
    try:
        names = sorted(p.name for p in paths.locks_dir().iterdir()
                       if p.is_file() and _TTY_RE.fullmatch(p.name) and not p.name.endswith(".lck"))
    except OSError:
        return None
    for tty in names:
        lock = locks.read(tty, now)
        if lock is None or lock.hold:
            continue
        lock_mac = lock.mac or locks.normalize_mac((runstate.read(tty) or {}).get("mac"))
        if lock_mac == bare:
            return tty, lock
    return None


def life(mac: str, ttl_s: Optional[int] = None, keep: bool = False, now: Optional[float] = None) -> dict:
    """Campos de vida de una nota nueva para devices.json ({} = para siempre)."""
    now = time.time() if now is None else now
    if keep:
        return {}
    if ttl_s is not None:
        return {"note_expires": dt.datetime.fromtimestamp(now + ttl_s).astimezone().isoformat(timespec="seconds")}
    held = live_lock(mac, now)
    if held is None:
        return {}
    tty, lock = held
    return {"note_lock": {"tty": tty, "user": lock.user, "id": lock_id(lock)}}


def _epoch(iso) -> Optional[float]:
    try:
        return dt.datetime.fromisoformat(str(iso)).timestamp()
    except ValueError:
        return None


def ended(entry: dict, now: Optional[float] = None) -> Optional[str]:
    """Por qué la nota de la entrada ya no vale: "expired" | "released", o None (sigue)."""
    if not entry.get("note"):
        return None
    now = time.time() if now is None else now
    exp = entry.get("note_expires")
    if exp:
        t = _epoch(exp)
        if t is None or t <= now:
            return "expired"
    tied = entry.get("note_lock")
    if tied:
        tty = tied.get("tty") if isinstance(tied, dict) else None
        lock = locks.read(tty, now) if isinstance(tty, str) and _TTY_RE.fullmatch(tty) else None
        if lock is None or lock_id(lock) != tied.get("id"):
            return "released"
    return None


def sweep(devices_file, now: Optional[float] = None) -> list:
    """Borra las notas que ya no valen y deja un evento `note` (text null, `reason`) en cada placa.
    Devuelve [(mac, nota, reason)]. Nunca levanta: lo llaman el reaper y los endpoints que sueltan locks."""
    try:
        cleared = devices_file.clear_notes(lambda e: ended(e, now))
    except Exception as e:
        taglog.error(TAG, f"barrido de notas: {e}")
        return []
    for mac, note, reason in cleared:
        taglog.info(TAG, f"nota de {mac} borrada ({reason}): {note}")
        try:
            events.record(str(paths.device_output_log(mac)), "note",
                          {"text": None, "user": "espbench", "reason": reason, "was": note})
        except OSError:
            pass
    return cleared
