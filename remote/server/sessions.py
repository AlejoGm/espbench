#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sessions.py — sesiones de agente con lease (docs/specs/bench-v3.md §5.1, D6).

Una sesión es "este agente está vivo trabajando". La crea el cliente (`espbench agent start`: un id propio) y el
bench la registra al verla por primera vez (`X-Espbench-Session` en HTTP, `session` en el flash TCP):

    meta/sessions/<id>.json = {"id", "principal", "purpose", "host", "created", "last_seen", "lease_s",
                               "kept_by", "kept_at"}

- Heartbeat: cualquier pedido autenticado con la sesión actualiza `last_seen` (`touch`); además
  `POST /api/sessions/{id}/heartbeat` (`espbench agent ping`).
- Lease (D6): 15 min sin señal → `stale` (el master avisa al dueño, que puede "Mantener": `keep`); 5 min más de
  gracia → muerta. Muerta = sus locks no existen (`locks.read` la consulta con `dead`) y el reaper del api (cada
  30 s) los borra, con un evento `release` con `reason: lease_expired`, y borra el archivo.
- `end` (DELETE /api/sessions/{id}, `espbench agent stop`) suelta todo lo de la sesión.

Las escrituras van con un flock (sessions/.lck) y temp + os.replace. Las lee también el proceso de cada placa (un
lock con sesión), así que `dead` solo hace un stat + json.
"""
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import tempfile
import time
from typing import List, Optional

from server import events, locks, paths, runstate, taglog

TAG = "sessions"

LEASE_S = 15 * 60
GRACE_S = 5 * 60
REAP_EVERY_S = 30
ID_RE = re.compile(r"[0-9A-Za-z_-]{8,64}")
PURPOSE_MAX = 120
HOST_MAX = 64


class SessionError(Exception):
    def __init__(self, status: int, error: str, message: str):
        super().__init__(message)
        self.status, self.error, self.message = status, error, message


def sessions_dir():
    return paths.meta_dir() / "sessions"


def _file(sid: str):
    return sessions_dir() / f"{sid}.json"


def valid_id(sid) -> bool:
    return isinstance(sid, str) and bool(ID_RE.fullmatch(sid))


def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")


@contextlib.contextmanager
def _exclusive():
    d = sessions_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(d / ".lck"), os.O_RDWR | os.O_CREAT, 0o666)
    try:
        try:
            os.fchmod(fd, 0o666)
        except OSError:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(s: dict) -> None:
    path = _file(s["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".s.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(s, f)
        os.chmod(tmp, 0o666)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def get(sid: str) -> Optional[dict]:
    if not valid_id(sid):
        return None
    try:
        s = json.loads(_file(sid).read_text())
    except (OSError, ValueError):
        return None
    return s if isinstance(s, dict) and s.get("id") == sid else None


def deadline(s: dict) -> float:
    """Cuándo la suelta el reaper: última señal + lease + gracia."""
    return float(s.get("last_seen") or 0) + float(s.get("lease_s") or LEASE_S) + GRACE_S


def status(s: dict, now: Optional[float] = None) -> str:
    """alive | stale (sin señal más que el lease: en la gracia) | dead."""
    now = time.time() if now is None else now
    last = float(s.get("last_seen") or 0)
    if now < last + float(s.get("lease_s") or LEASE_S):
        return "alive"
    return "stale" if now < deadline(s) else "dead"


def dead(sid: str, now: Optional[float] = None) -> bool:
    """Para locks.read: la sesión no existe (terminó o la reapearon) o venció."""
    s = get(sid)
    return s is None or status(s, now) == "dead"


def view(s: dict, now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    last = float(s.get("last_seen") or 0)
    out = {k: s.get(k) for k in ("id", "principal", "purpose", "host", "lease_s", "kept_by")}
    out.update(created=_iso(float(s.get("created") or last)), last_seen=_iso(last), status=status(s, now),
               silent_s=max(0, int(now - last)), expires_in=max(0, int(deadline(s) - now)),
               stale_in=max(0, int(last + float(s.get("lease_s") or LEASE_S) - now)),
               boards=boards(s["id"], now))
    if s.get("kept_at"):
        out["kept_at"] = _iso(float(s["kept_at"]))
    return out


def touch(sid: str, principal: str, purpose: Optional[str] = None, host: Optional[str] = None,
          now: Optional[float] = None) -> dict:
    """Heartbeat (lo registra si es la primera vez). La sesión es de un principal: otro → 409 session_mismatch;
    una ya muerta no revive (409 session_expired: el agente arranca otra con `agent start`)."""
    if not valid_id(sid):
        raise SessionError(400, "bad_request", "id de sesión inválido (8 a 64: letras, números, '-', '_')")
    now = time.time() if now is None else now
    with _exclusive():
        s = get(sid)
        if s is not None and s.get("principal") != principal:
            raise SessionError(409, "session_mismatch", f"la sesión {sid} es de {s.get('principal')}, no de {principal}")
        if s is not None and status(s, now) == "dead":
            raise SessionError(409, "session_expired", f"la sesión {sid} venció (sin señal más de "
                                                       f"{(LEASE_S + GRACE_S) // 60} min): `espbench agent start` de nuevo")
        if s is None:
            s = {"id": sid, "principal": principal, "created": now, "lease_s": LEASE_S}
            taglog.info(TAG, f"sesión nueva {sid} de {principal}")
        s["last_seen"] = now
        if purpose:
            s["purpose"] = str(purpose)[:PURPOSE_MAX]
        if host:
            s["host"] = str(host)[:HOST_MAX]
        _write(s)
    return s


def keep(sid: str, by: str, now: Optional[float] = None) -> dict:
    """"Mantener" (D6): el dueño (o un admin) renueva una sesión sin señal, como un heartbeat del humano."""
    now = time.time() if now is None else now
    with _exclusive():
        s = get(sid)
        if s is None or status(s, now) == "dead":
            raise SessionError(404, "not_found", f"no hay sesión {sid} (o ya se soltó)")
        s["last_seen"] = now
        s["kept_by"], s["kept_at"] = by, now
        _write(s)
    return s


def list_all(now: Optional[float] = None, include_dead: bool = False) -> List[dict]:
    out = []
    d = sessions_dir()
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        s = get(f.stem)
        if s is not None and (include_dead or status(s, now) != "dead"):
            out.append(s)
    return out


def boards(sid: str, now: Optional[float] = None) -> List[dict]:
    """Los locks (reservas, flash, hold) de la sesión: [{tty, kind, expires, mac}]."""
    out = []
    d = paths.locks_dir()
    for f in sorted(d.iterdir()) if d.is_dir() else []:
        if f.suffix or f.name.startswith("."):
            continue
        try:
            lock = locks.parse(f.read_text())
        except OSError:
            continue
        if lock is not None and lock.session == sid and not lock.expired(now):
            out.append({"tty": f.name, "kind": lock.kind_name, "expires": lock.expires_iso_tz(), "mac": lock.mac,
                        "holder": lock.user})
    return out


def release_all(sid: str, reason: str, by: Optional[str] = None) -> List[str]:
    """Borra todos los locks de la sesión (bajo el flock de cada tty) y deja un evento `release` en cada placa."""
    out = []
    d = paths.locks_dir()
    for f in sorted(d.iterdir()) if d.is_dir() else []:
        if f.suffix or f.name.startswith("."):
            continue
        tty = f.name
        with locks.exclusive(tty):
            try:
                lock = locks.parse(paths.lock_file(tty).read_text())
            except OSError:
                continue
            if lock is None or lock.session != sid:
                continue
            locks.remove(tty)
        out.append(tty)
        detail = {"user": lock.user, "expires": lock.expires_iso_tz(), "session": sid, "reason": reason}
        if by:
            detail["by_user"] = by
        log_path = (runstate.read(tty) or {}).get("log_path")
        if log_path:
            try:
                events.record(log_path, "release", detail)
            except OSError:
                pass
    if out:
        taglog.info(TAG, f"sesión {sid}: liberadas {', '.join(out)} ({reason})")
    return out


def end(sid: str, by: Optional[str] = None, reason: str = "session_end") -> List[str]:
    """DELETE /api/sessions/{id}: suelta todo y borra la sesión."""
    released = release_all(sid, reason, by)
    with _exclusive():
        try:
            _file(sid).unlink()
        except OSError:
            pass
    return released


def reap(now: Optional[float] = None) -> List[dict]:
    """Sesiones muertas (sin señal más que lease + gracia): suelta sus locks (`reason: lease_expired`) y borra el
    archivo. Lo corre el api cada REAP_EVERY_S. Devuelve [{id, principal, released}]."""
    now = time.time() if now is None else now
    out = []
    for s in list_all(now, include_dead=True):
        if status(s, now) != "dead":
            continue
        released = end(s["id"], reason="lease_expired")
        taglog.warn(TAG, f"sesión {s['id']} de {s.get('principal')} vencida: {len(released)} placas liberadas")
        out.append({"id": s["id"], "principal": s.get("principal"), "released": released})
    return out
