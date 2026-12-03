"""
history.py — historial de un device para el dashboard: flasheos (jobs) y
sesiones de log anteriores.

Solo lectura de disco. Los jobs viven en devices/<mac>/jobs/<job_id>/ (y, del
esquema anterior o sin MAC, en jobs/<job_id>_<tty>/); cada uno tiene job.log y,
desde que protocol.py lo escribe, result.json. Las sesiones son los
output_<session_id>.log que deja DeviceLog al rotar, al lado del output.log
actual. El session_id (YYYYMMDD_HHMMSS_<pid>) es el INICIO de la sesión; su fin
es el mtime del archivo. Los logs anteriores al header de sesión rotaron como
output_<ts>.log, con la hora de rotación.

Una sesión larga está partida en segmentos (spec bench-v3 §6.2):
output_<session_id>_<n>.log son los cerrados de una sesión, y el último es
output.log (sigue) u output_<session_id>.log (terminó). Cada archivo dice en su
header de qué sesión y segmento es: list_sessions los trae con `session` y
`segment`, agrupados por sesión, y session_path encuentra un segmento por su
nombre de cerrado aunque sea el último (output.log u output_<sesión>.log).

Todo nombre que llega de la URL se valida contra un patrón antes de armar una
ruta: nada de `..` ni separadores.
"""
import json
import pathlib
import re
from typing import Optional

from server import events, paths, runstate

JOB_ID_RE = re.compile(r"job_[A-Za-z0-9_.-]+")
SESSION_RE = re.compile(r"output(_[0-9_]+)?\.log")
_JOB_TS_RE = re.compile(r"job_(\d{8})_(\d{6})")
_SEGMENT_NAME_RE = re.compile(r"output_(\d{8}_\d{6}_\d+)_(\d+)\.log")

MAX_READ = 2 * 1024 * 1024   # lo que se devuelve de un log como mucho (la cola)


def _job_dirs(tty_name: str, mac: Optional[str]) -> list:
    dirs = []
    if mac:
        d = paths.device_jobs_dir(mac)
        if d.is_dir():
            dirs += [p for p in d.iterdir() if p.is_dir() and JOB_ID_RE.fullmatch(p.name)]
    legacy = paths.jobs_dir()
    if legacy.is_dir():
        dirs += [p for p in legacy.glob(f"job_*_{tty_name}") if p.is_dir()]
    return dirs


def job_timestamp(name: str) -> Optional[str]:
    m = _JOB_TS_RE.match(name)
    if not m:
        return None
    d, t = m.groups()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}"


def _read_result(jobdir: pathlib.Path) -> Optional[dict]:
    try:
        return json.loads((jobdir / "result.json").read_text())
    except (OSError, ValueError):
        return None


def list_jobs(tty_name: str, mac: Optional[str], limit: int = 30) -> list:
    """Flasheos del device, el más reciente primero. `ok` es None en jobs
    anteriores a result.json (no se sabe cómo terminaron)."""
    return sort_jobs([job_entry(d) for d in _job_dirs(tty_name, mac)], limit)


def job_entry(d: pathlib.Path, job_id: Optional[str] = None) -> dict:
    """Un flasheo del historial, desde su directorio (job.log, result.json). `job_id`: si el directorio se llama
    distinto (el archivo de bench-master le pone el bench adelante)."""
    job_id = job_id or d.name
    r = _read_result(d) or {}
    return {
        "job_id": job_id,
        "ts": job_timestamp(job_id) or r.get("requested_at"),
        "finished_at": r.get("finished_at"),
        "ok": r.get("ok"),
        "status": r.get("status"),
        "user": r.get("user"),
        "error": r.get("error"),
        "message": r.get("message") or r.get("error_hint"),
        "missing_app": r.get("missing_app"),
        "has_log": (d / "job.log").exists(),
    }


def sort_jobs(jobs: list, limit: int = 30) -> list:
    jobs.sort(key=lambda j: j["ts"] or "", reverse=True)
    return jobs[:limit]


def job_log(tty_name: str, mac: Optional[str], job_id: str) -> Optional[str]:
    if not JOB_ID_RE.fullmatch(job_id):
        return None
    for d in _job_dirs(tty_name, mac):
        if d.name == job_id:
            return _tail(d / "job.log")
    return None


def _log_dir(tty_name: str, mac: Optional[str]) -> Optional[pathlib.Path]:
    """Donde están output.log y las sesiones rotadas: lo dice el estado runtime
    (cubre el hogar provisorio de un device sin MAC); si no, devices/<mac>/."""
    state = runstate.read(tty_name) or {}
    if state.get("log_path"):
        return pathlib.Path(state["log_path"]).parent
    if mac:
        return paths.device_home(mac)
    return None


def list_sessions(tty_name: str, mac: Optional[str]) -> list:
    """Sesiones de log: la actual (output.log) y las rotadas, la más reciente primero."""
    d = _log_dir(tty_name, mac)
    if d is None or not d.is_dir():
        return []
    out = []
    for p in d.iterdir():
        if not SESSION_RE.fullmatch(p.name):
            continue
        st = p.stat()
        out.append(session_entry(p.name, st.st_size, st.st_mtime, events.read_log_id(p)))
    return sort_sessions(out)


def session_entry(name: str, size: int, mtime: float, ident) -> dict:
    """Una sesión del historial. `ident`: (sesión, segmento) de su header, o None."""
    return {"name": name, "size": size, "mtime": mtime, "current": name == "output.log",
            "session": ident[0] if ident else None, "segment": ident[1] if ident else 0}


def sort_sessions(out: list) -> list:
    """La actual primero; después por sesión (el id empieza con la hora de inicio) y segmento, del más nuevo al más
    viejo. Sin header (logs viejos), por el nombre, que lleva la hora de la rotación."""
    out.sort(key=lambda s: (s["current"], s["session"] or s["name"][len("output_"):], s["segment"], s["name"]),
             reverse=True)
    return out


def session_path(tty_name: str, mac: Optional[str], name: str) -> Optional[pathlib.Path]:
    if not SESSION_RE.fullmatch(name):
        return None
    d = _log_dir(tty_name, mac)
    if d is None:
        return None
    p = d / name
    if p.is_file():
        return p
    m = _SEGMENT_NAME_RE.fullmatch(name)
    if m is None:
        return None
    # output_<sesión>_<n>.log que todavía no se cerró, o el último de una sesión que terminó
    want = (m.group(1), int(m.group(2)))
    for other in (d / "output.log", d / f"output_{m.group(1)}.log"):
        if other.is_file() and events.read_log_id(other) == want:
            return other
    return None


def _tail(path: pathlib.Path, limit: Optional[int] = None) -> Optional[str]:
    limit = limit or MAX_READ
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - limit))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def read_tail(path: pathlib.Path) -> Optional[str]:
    """Lo que se devuelve de un log (la cola, hasta MAX_READ). Lo usa también el archivo de bench-master."""
    return _tail(path)


def read_session(tty_name: str, mac: Optional[str], name: str) -> Optional[str]:
    p = session_path(tty_name, mac, name)
    return _tail(p) if p else None
