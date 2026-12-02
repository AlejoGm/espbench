#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
archive.py — el archivo del bench para bench-master (spec bench-v3 §6.1–6.5).

El bench no sabe que existe un master: expone lo que se puede respaldar y acepta acks. El master pide (pull, nunca
push) y, cuando tiene una copia con el mismo sha256, le avisa con un ack; ahí la Pi puede borrar (cleanup.py
--archive, D9). Lo que se ve en vivo y lo que lee un agente sigue saliendo de la Pi: el archivo que se está
escribiendo nunca se borra.

    GET  /api/archive/manifest?since=<seq>    archivos cerrados nuevos (seq > since) + los vivos y los metadatos
    GET  /api/archive/file?path=<path>        un archivo cerrado del manifest o un metadato (lista blanca por regex)
    GET  /api/archive/tail?path=&offset=      output.log o events.jsonl de una placa desde offset (incremental)
    POST /api/archive/ack {"items": [{"path", "sha256"}]}    respaldado → borrar (lo lanza acá mismo, como root)

Qué se respalda (todo por MAC: devices/<MAC>/, nunca devices/unknown-<tty>/):
- Sesiones y segmentos cerrados: devices/<MAC>/output_<sesión>[_<n>].log (inmutables: una vez, con sha256).
- Jobs terminados (con result.json): job.log, result.json y firmware.elf (los bins se borran al flashear, D8).
- Vivos (en el manifest, sin seq ni sha256): output.log y events.jsonl de cada placa, por `tail`.
- Metadatos: devices.json y meta/properties.json, por `file` (el master los guarda como snapshot).

Índice (meta/archive_index.json): seq y sha256 de cada archivo cerrado, calculados una vez, cuando aparece en el
disco (un job, cuando lleva SETTLE_S sin cambios). Cada manifest hashea como mucho HASH_BUDGET bytes nuevos
(`pending`: quedan más; el master vuelve a pedir). Un archivo que cambia después de indexado se rehashea con otro
seq. Los acks, en meta/archive_acked.json (path → sha256 + cuándo): un ack con otro sha256 no cuenta. Los dos los
escribe solo el api (meta/ es suyo), con temporal + rename y flock; cleanup.py (root) solo los lee.

Autorización: _authorize(), en un solo lugar: rol `archiver` o `admin` (auth.allowed, need "archive"), el api_token
como admin heredado; sin users.json, el api_token como siempre.
"""
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
from typing import Optional

from fastapi import APIRouter, Body, Header, HTTPException
from fastapi.responses import FileResponse

from server import auth, cleanup, events, paths, taglog

TAG = "archive"

router = APIRouter()

SETTLE_S = 10.0                     # un job se indexa cuando lleva esto sin cambios (job.log puede seguir escribiéndose)
HASH_BUDGET = 256 * 1024 * 1024     # bytes nuevos que hashea un manifest como mucho
TAIL_DEFAULT = 1024 * 1024          # bytes por tail
TAIL_MAX = 4 * 1024 * 1024
ACK_MAX = 1000                      # items por ack

_MAC_RE = re.compile(r"[0-9A-F]{12}")
_MAC_DIR = r"devices/[0-9A-F]{12}"
_LOG_PATH_RE = re.compile(_MAC_DIR + r"/output_[0-9_]+\.log")
_JOB_PATH_RE = re.compile(_MAC_DIR + r"/jobs/job_[A-Za-z0-9_.-]+/(?:job\.log|result\.json|firmware\.elf)")
_TAIL_PATH_RE = re.compile(_MAC_DIR + r"/(?:output\.log|events\.jsonl)")
_SEGMENT_NAME_RE = re.compile(r"output_\d{8}_\d{6}_\d+_\d+\.log")
_SESSION_ID_RE = re.compile(r"\d{8}_\d{6}_\d+")
META_FILES = ("devices.json", "meta/properties.json")

# La limpieza corre como root (devices/<MAC>/ no es del api): `sudo -n`. benchsim y los tests lo cambian.
runner = subprocess.run

_tlock = threading.Lock()


def _fail(status: int, error: str, message: str):
    raise HTTPException(status_code=status, detail={"error": error, "message": message})


def _authorize(authorization, agent=None) -> None:
    """Único chequeo de los endpoints del archivo (lecturas y ack): rol `archiver` o `admin` (spec bench-v3 §4.4; el
    usuario `benchmaster` del master es `archiver`), o el api_token (admin heredado). Sin users.json, como las
    escrituras de siempre: el api_token si el bench lo tiene (sin token, abierto). Con users.json, sin credencial
    nunca (ni en optional)."""
    try:
        ident = auth.identify(authorization if isinstance(authorization, str) else None, agent)
    except auth.Denied as e:
        _fail(e.status, e.error, e.message)
    except auth.AuthConfigError as e:
        taglog.error(TAG, f"auth del bench ilegible, archivo rechazado: {e}")
        _fail(500, "auth_config", f"auth del bench: {e} (ver /opt/esp/api_token y meta/users.json)")
    if ident.mode is None and not ident.authenticated:
        if ident.has_token:
            _fail(401, "auth", "falta el token de la API (Authorization: Bearer <token>) o es incorrecto")
        return
    denied = auth.allowed(ident, "archive")
    if denied is not None:
        _fail(denied.status, denied.error, denied.message)


# ---------- índice y acks ----------

@contextlib.contextmanager
def _locked():
    """Índice y acks: un pedido por vez (hilos del api y, por las dudas, otro proceso)."""
    with _tlock:
        lock = paths.archive_lock_file()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


def _write_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    os.replace(tmp, path)


def read_index() -> dict:
    """{"seq": n, "items": {path: {seq, kind, size, mtime, sha256, mac, ...}}}."""
    data = cleanup.read_json(paths.archive_index_file())
    items = data.get("items")
    return {"seq": int(data.get("seq") or 0), "items": items if isinstance(items, dict) else {}}


def read_acked() -> dict:
    """{path: {sha256, at}}."""
    items = cleanup.read_json(paths.archive_acked_file()).get("items")
    return items if isinstance(items, dict) else {}


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _homes():
    devices = paths.devices_dir()
    if not devices.is_dir():
        return []
    return [h for h in sorted(devices.iterdir())
            if _MAC_RE.fullmatch(h.name) and not h.is_symlink() and h.is_dir()]


def _scan(now: float):
    """(path relativo, archivo, kind, extra) de cada archivo cerrado que se respalda."""
    for home in _homes():
        for f in sorted(home.iterdir()):
            if cleanup._SESSION_RE.fullmatch(f.name) and not f.is_symlink() and f.is_file():
                yield f"devices/{home.name}/{f.name}", f, "log", {"mac": home.name}
        jobs = home / "jobs"
        if jobs.is_symlink() or not jobs.is_dir():
            continue
        for j in sorted(jobs.iterdir()):
            if not cleanup._JOB_RE.fullmatch(j.name) or j.is_symlink() or not j.is_dir():
                continue
            if not (j / "result.json").is_file():        # job en curso
                continue
            try:
                if cleanup._newest_mtime(j) > now - SETTLE_S:
                    continue
            except OSError:
                continue
            for name in cleanup.JOB_FILES:
                f = j / name
                if f.is_file() and not f.is_symlink():
                    yield f"devices/{home.name}/jobs/{j.name}/{name}", f, "job", {"mac": home.name, "job_id": j.name}


def _entry(f: pathlib.Path, kind: str, extra: dict, st, sha: str, seq: int) -> dict:
    entry = {"seq": seq, "kind": kind, "size": st.st_size, "mtime": st.st_mtime, "sha256": sha, **extra}
    if kind == "log":
        ident = events.read_log_id(f)
        entry["session"], entry["segment"] = (ident if ident else (None, 0))
        entry["kind"] = "segment" if _SEGMENT_NAME_RE.fullmatch(f.name) or entry["segment"] else "session"
    return entry


def refresh_index(now: Optional[float] = None):
    """Agrega al índice los archivos cerrados nuevos (o cambiados) y saca los que ya no están (y sus acks). Hashea
    como mucho HASH_BUDGET bytes (siempre al menos uno). Devuelve (índice, cuántos quedaron sin hashear)."""
    now = time.time() if now is None else now
    with _locked():
        idx = read_index()
        seq, old = idx["seq"], idx["items"]
        fresh, budget, pending, changed = {}, HASH_BUDGET, 0, False
        for rel, f, kind, extra in _scan(now):
            try:
                st = f.stat()
            except OSError:
                continue
            cur = old.get(rel)
            if cur and cur.get("sha256") and cur.get("size") == st.st_size and cur.get("mtime") == st.st_mtime:
                fresh[rel] = cur
                continue
            if st.st_size > budget and budget < HASH_BUDGET:
                pending += 1
                continue
            try:
                sha = _sha256(f)
                after = f.stat()
            except OSError:
                continue
            if (after.st_size, after.st_mtime) != (st.st_size, st.st_mtime):     # cambió mientras se hasheaba
                pending += 1
                continue
            budget -= st.st_size
            seq += 1
            fresh[rel] = _entry(f, kind, extra, st, sha, seq)
            changed = True
        if changed or set(fresh) != set(old):
            _write_json(paths.archive_index_file(), {"version": 1, "seq": seq, "items": fresh})
        acked = read_acked()
        gone = [p for p in acked if p not in fresh]
        if gone:
            for p in gone:
                del acked[p]
            _write_json(paths.archive_acked_file(), {"version": 1, "items": acked})
        return {"seq": seq, "items": fresh}, pending


# ---------- rutas ----------

def _safe_path(rel, allowed) -> pathlib.Path:
    """`rel` (relativo a ESP_BASE) si pasa la lista blanca y no sale de ESP_BASE por `..` ni por un symlink."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        _fail(400, "bad_request", "path inválido")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts) or not allowed(rel):
        _fail(400, "bad_request", f"path no permitido: {rel}")
    base = paths.esp_base()
    cur = base
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            _fail(400, "bad_request", f"path no permitido (symlink): {rel}")
    try:
        cur.resolve().relative_to(base.resolve())
    except (OSError, ValueError):
        _fail(400, "bad_request", f"path no permitido: {rel}")
    if not cur.is_file():
        _fail(404, "not_found", f"no existe: {rel}")
    return cur


def _int(value, name: str, default: int, lo: int = 0, hi: Optional[int] = None) -> int:
    if value is None or value == "":
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        _fail(400, "bad_request", f"{name} tiene que ser un entero")
    if n < lo or (hi is not None and n > hi):
        _fail(400, "bad_request", f"{name} fuera de rango")
    return n


def _stat_entry(rel: str, f: pathlib.Path) -> Optional[dict]:
    try:
        st = f.stat()
    except OSError:
        return None
    return {"path": rel, "size": st.st_size, "mtime": st.st_mtime}


def _live() -> list:
    """Lo que se está escribiendo: output.log (con su sesión y segmento) y events.jsonl de cada placa."""
    out = []
    for home in _homes():
        for name, kind in (("output.log", "live"), ("events.jsonl", "events")):
            e = _stat_entry(f"devices/{home.name}/{name}", home / name)
            if e is None:
                continue
            e.update(kind=kind, mac=home.name)
            if name == "output.log":
                ident = events.read_log_id(home / name)
                e["session"], e["segment"] = ident if ident else (None, 0)
            out.append(e)
    return out


def _meta() -> list:
    base = paths.esp_base()
    return [e for e in (_stat_entry(rel, base / rel) for rel in META_FILES) if e is not None]


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


# ---------- endpoints ----------

@router.get("/api/archive/manifest")
def archive_manifest(since: Optional[str] = None, authorization: Optional[str] = Header(None)):
    """Archivos cerrados con seq > since (por seq), con sha256, y `acked` si ya hay un ack con ese sha256. `seq`: el
    último (el próximo pedido va con since=seq). `pending`: archivos nuevos que todavía no se hashearon (pedir de
    nuevo). `live`: output.log y events.jsonl de cada placa (para `tail`). `meta`: los metadatos (para `file`)."""
    _authorize(authorization)
    since_n = _int(since, "since", 0)
    idx, pending = refresh_index()
    acked = read_acked()
    items = []
    for rel, e in idx["items"].items():
        if e.get("seq", 0) > since_n:
            a = acked.get(rel)
            items.append({"path": rel, **e, "acked": isinstance(a, dict) and a.get("sha256") == e.get("sha256")})
    items.sort(key=lambda e: e["seq"])
    return {"seq": idx["seq"], "items": items, "pending": pending, "live": _live(), "meta": _meta(),
            "server_time": _iso(time.time())}


@router.get("/api/archive/file")
def archive_file(path: str = "", authorization: Optional[str] = Header(None)):
    """Un archivo cerrado del manifest (sesión, segmento o archivo de un job), o un metadato. El sha256 y el seq van
    en los headers X-Archive-Sha256 / X-Archive-Seq."""
    _authorize(authorization)
    f = _safe_path(path, lambda rel: bool(_LOG_PATH_RE.fullmatch(rel) or _JOB_PATH_RE.fullmatch(rel))
                   or rel in META_FILES)
    headers = {}
    if path not in META_FILES:
        entry = read_index()["items"].get(path)
        if entry is None:                       # recién cerrado: indexarlo ahora
            entry = refresh_index()[0]["items"].get(path)
        if entry is None:
            _fail(404, "not_found", f"{path} no está en el manifest (todavía abierto, o un job en curso)")
        headers = {"X-Archive-Sha256": entry["sha256"], "X-Archive-Seq": str(entry["seq"])}
    return FileResponse(str(f), media_type="application/octet-stream", headers=headers)


def _closed_segment(home: pathlib.Path, session: str, segment: int) -> Optional[str]:
    """Path del archivo cerrado que fue el segmento (session, segment), o None si ya no está."""
    for name in (f"output_{session}_{segment}.log", f"output_{session}.log"):
        f = home / name
        if f.is_file() and not f.is_symlink() and events.read_log_id(f) == (session, segment):
            return f"devices/{home.name}/{name}"
    return None


@router.get("/api/archive/tail")
def archive_tail(path: str = "", offset: Optional[str] = None, session: Optional[str] = None,
                 segment: Optional[str] = None, limit: Optional[str] = None,
                 authorization: Optional[str] = Header(None)):
    """output.log o events.jsonl de una placa desde `offset`: solo líneas completas, hasta `limit` bytes (default 1
    MB), en base64 (`data`); `next_offset` es el offset del próximo pedido y `more` dice si ya hay más.

    Para output.log se pasan la `session` y el `segment` que devolvió el tail anterior: si el segmento en curso ya
    es otro, `rotated: true` y `closed_path`, el archivo cerrado de ese segmento (bajarlo entero por `file` y seguir
    output.log desde 0). Sin ellos, solo se detecta por un offset más grande que el archivo. events.jsonl solo crece:
    `rotated` si el offset es más grande (archivo reemplazado; empezar de 0)."""
    _authorize(authorization)
    f = _safe_path(path, lambda rel: bool(_TAIL_PATH_RE.fullmatch(rel)))
    off = _int(offset, "offset", 0)
    lim = _int(limit, "limit", TAIL_DEFAULT, lo=1, hi=TAIL_MAX)
    seg = _int(segment, "segment", 0)
    if session is not None and not _SESSION_ID_RE.fullmatch(session):
        _fail(400, "bad_request", f"session inválida: {session}")
    is_log = f.name == "output.log"
    with open(f, "rb") as fh:
        size = os.fstat(fh.fileno()).st_size
        resp = {"path": path, "size": size}
        ident = events.read_log_id_from(fh) if is_log else None
        if ident:
            resp["session"], resp["segment"] = ident
        rotated = off > size or (is_log and session is not None and ident != (session, seg))
        if rotated:
            resp.update(rotated=True, offset=0, next_offset=0,
                        closed_path=_closed_segment(f.parent, session, seg) if is_log and session else None)
            return resp
        fh.seek(off)
        raw = fh.read(min(lim, size - off))
    cut = raw.rfind(b"\n") + 1
    data = raw[:cut]                      # solo líneas completas (una línea a medio escribir, en el próximo)
    nxt = off + len(data)
    resp.update(rotated=False, offset=off, next_offset=nxt, more=len(raw) == lim and nxt < size,
                encoding="base64", data=base64.b64encode(data).decode("ascii"))
    return resp


def cleanup_command() -> list:
    return ["sudo", "-n", sys.executable, "-m", "server.cleanup", "--archive", "--json",
            "--base", str(paths.esp_base())]


def _run_cleanup() -> dict:
    """cleanup.py --archive como root: lo respaldado, y lo más viejo con el disco > 90 %. Que falle no rompe el ack."""
    try:
        r = runner(cleanup_command(), capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as e:
        taglog.warn(TAG, f"no se pudo lanzar la limpieza: {e}")
        return {"ok": False, "error": str(e)}
    try:
        res = json.loads(r.stdout)
    except (TypeError, ValueError):
        res = None
    if r.returncode != 0 or not isinstance(res, dict):
        msg = ((r.stderr or "") or (r.stdout or "")).strip()[-500:]
        taglog.warn(TAG, f"la limpieza falló: {msg}")
        return {"ok": False, "error": msg}
    if res.get("deleted"):
        taglog.info(TAG, f"limpieza del archivo: {res['acked']['count']} respaldados, {res['disk']['count']} sin "
                         f"respaldo, {res['freed_bytes'] / 1e6:.1f} MB")
    return {"ok": True, **res}


@router.post("/api/archive/ack")
def archive_ack(body: dict = Body(...), authorization: Optional[str] = Header(None)):
    """El master tiene estos archivos: {"items": [{"path", "sha256"}]}. Cuenta solo si el path está en el índice con
    ese mismo sha256 (si no, va a `rejected`). Después lanza la limpieza (`cleanup`: qué se borró)."""
    _authorize(authorization)
    items = body.get("items") if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) > ACK_MAX:
        _fail(400, "bad_request", f"items: una lista de hasta {ACK_MAX} {{path, sha256}}")
    done, rejected = [], []
    now = _iso(time.time())
    with _locked():
        index = read_index()["items"]
        acked = read_acked()
        for it in items:
            path = it.get("path") if isinstance(it, dict) else None
            sha = it.get("sha256") if isinstance(it, dict) else None
            if not isinstance(path, str) or not isinstance(sha, str):
                rejected.append({"path": path if isinstance(path, str) else None, "error": "bad_request"})
                continue
            entry = index.get(path)
            if entry is None:
                rejected.append({"path": path, "error": "unknown"})
            elif sha.strip().lower() != entry.get("sha256"):
                rejected.append({"path": path, "error": "sha256_mismatch"})
            else:
                acked[path] = {"sha256": entry["sha256"], "at": now}
                done.append(path)
        if done:
            _write_json(paths.archive_acked_file(), {"version": 1, "items": acked})
    return {"ok": True, "acked": done, "rejected": rejected, "cleanup": _run_cleanup()}
