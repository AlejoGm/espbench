#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cleanup.py — liberar espacio en el bench: sesiones de log rotadas y flasheos viejos.

Qué borra (lo que no se modificó en los últimos `days` días):
- devices/<MAC>/output_<sesión>.log (y en devices/unknown-<tty>/): sesiones de log rotadas por DeviceLog.
  Nunca output.log: es la sesión en curso.
- devices/<MAC>/jobs/job_*/ y jobs/job_*_<tty>/ (esquema anterior): artifact.zip, bins, firmware.elf, job.log,
  result.json. De cada placa queda siempre el flasheo más reciente (el "último flash" del dashboard).

No toca events.jsonl (los eventos de una sesión borrada quedan; su cursor da `cursor_expired`), current.elf,
devices.json, meta/, locks/ ni run/.

La vista previa (plan) solo lee, la hace el api (sfypi). Borrar necesita root (devices/<MAC>/ lo crea el
proceso del device): el api lanza `sudo -n <python> -m server.cleanup --days N --json --base <ESP_BASE>`.
A mano en la Pi: `cd /opt/esp && sudo venv/bin/python -m server.cleanup --days 14 --dry-run`.

Política del archivo (`--archive`, spec bench-v3 §6.5, D9; la lanza `POST /api/archive/ack`):
- Lo que bench-master respaldó (ack en meta/archive_acked.json con el mismo sha256 que meta/archive_index.json, y el
  archivo sin cambios desde que se indexó) se borra enseguida: sesiones y segmentos cerrados, y jobs con todos sus
  archivos (job.log, result.json, firmware.elf) respaldados.
- Nunca: el archivo que se está escribiendo (output.log, events.jsonl) ni el último cerrado de cada placa (sesión o
  segmento; un agente que acaba de reiniciar la sesión todavía lee el boot que falló) ni el último job.
- Con el disco arriba del 90 %, además lo más viejo aunque no esté respaldado, hasta bajar del 90 %, con un evento
  `cleanup` (`unarchived: true`) en la placa.
- Sin ack, lo demás queda como hoy (por días, a mano).
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import sys
import time
from typing import Callable, Optional

from server import events, paths

DEFAULT_DAYS = 14
MIN_DAYS = 1
MAX_DAYS = 3650
DISK_HIGH = 0.90            # uso del disco desde el que se borra aunque no esté respaldado
JOB_FILES = ("job.log", "result.json", "firmware.elf")   # lo que queda de un job y se respalda (D8)

_SESSION_RE = re.compile(r"output_[0-9_]+\.log")
_JOB_RE = re.compile(r"job_[A-Za-z0-9_.-]+")


def _newest_mtime(p: pathlib.Path) -> float:
    """mtime de un archivo, o el más nuevo entre un directorio y lo que tiene adentro (un job en curso
    escribe job.log aunque el directorio no cambie)."""
    st = p.lstat()
    newest = st.st_mtime
    if p.is_dir() and not p.is_symlink():
        for root, dirs, files in os.walk(p):
            for name in dirs + files:
                try:
                    newest = max(newest, os.lstat(os.path.join(root, name)).st_mtime)
                except OSError:
                    pass
    return newest


def _size(p: pathlib.Path) -> int:
    if p.is_symlink() or not p.is_dir():
        return p.lstat().st_size
    total = 0
    for root, _dirs, files in os.walk(p):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _job_dirs_by_owner() -> dict:
    """{dueño: [job dirs]}: dueño = devices/<MAC>/ o "legacy:<tty>" para jobs/job_*_<tty>."""
    owners = {}
    devices = paths.devices_dir()
    if devices.is_dir():
        for home in devices.iterdir():
            jobs = home / "jobs"
            if home.is_symlink() or jobs.is_symlink() or not jobs.is_dir():
                continue
            owners[str(home)] = [j for j in jobs.iterdir()
                                 if _JOB_RE.fullmatch(j.name) and j.is_dir() and not j.is_symlink()]
    legacy = paths.jobs_dir()
    if legacy.is_dir() and not legacy.is_symlink():
        for j in legacy.iterdir():
            if _JOB_RE.fullmatch(j.name) and j.is_dir() and not j.is_symlink():
                owners.setdefault("legacy:" + j.name.rsplit("_", 1)[-1], []).append(j)
    return owners


def plan(days: int = DEFAULT_DAYS, now: Optional[float] = None) -> list:
    """Lo que se borraría: [{path, kind: "session"|"job", bytes, mtime}], más viejo primero. Solo lee."""
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(f"days entre {MIN_DAYS} y {MAX_DAYS}")
    cutoff = (now if now is not None else time.time()) - days * 86400
    items = []

    def add(p: pathlib.Path, kind: str, mtime: float) -> None:
        try:
            items.append({"path": str(p), "kind": kind, "bytes": _size(p), "mtime": mtime})
        except OSError:
            pass

    devices = paths.devices_dir()
    if devices.is_dir():
        for home in devices.iterdir():
            if home.is_symlink() or not home.is_dir():
                continue
            for f in home.iterdir():
                if not _SESSION_RE.fullmatch(f.name) or f.is_symlink() or not f.is_file():
                    continue
                try:
                    mtime = f.lstat().st_mtime
                except OSError:
                    continue
                if mtime < cutoff:
                    add(f, "session", mtime)

    for jobs in _job_dirs_by_owner().values():
        dated = []
        for j in jobs:
            try:
                dated.append((_newest_mtime(j), j))
            except OSError:
                pass
        dated.sort(key=lambda t: (t[0], t[1].name))
        for mtime, j in dated[:-1]:      # el más reciente de cada placa queda siempre
            if mtime < cutoff:
                add(j, "job", mtime)

    items.sort(key=lambda i: i["mtime"])
    return items


# ---------- política del archivo (bench-master) ----------

def read_json(path: pathlib.Path) -> dict:
    """Un JSON de meta/ (índice, acks), o {} si no está o está roto."""
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def rel_path(p: pathlib.Path) -> str:
    """Ruta relativa a ESP_BASE, como la usan el índice y los acks."""
    return p.relative_to(paths.esp_base()).as_posix()


def _closed_logs(home: pathlib.Path) -> list:
    """Sesiones y segmentos cerrados de una placa, del más viejo al más nuevo (por mtime: se cierran en orden)."""
    out = []
    for f in home.iterdir():
        if not _SESSION_RE.fullmatch(f.name) or f.is_symlink() or not f.is_file():
            continue
        try:
            out.append((f.lstat().st_mtime, f.name, f))
        except OSError:
            pass
    out.sort(key=lambda t: (t[0], t[1]))
    return [(mtime, f) for mtime, _name, f in out]


def plan_archive(disk_usage: Optional[Callable] = None) -> list:
    """Lo que borra la política del archivo: [{path, kind, bytes, mtime, reason: acked|disk, unarchived}]. Solo lee.
    disk_usage: como shutil.disk_usage (los tests lo cambian)."""
    disk_usage = disk_usage or shutil.disk_usage
    index = read_json(paths.archive_index_file()).get("items") or {}
    acked = read_json(paths.archive_acked_file()).get("items") or {}

    def archived(f: pathlib.Path) -> bool:
        try:
            rel = rel_path(f)
            st = f.lstat()
        except (OSError, ValueError):
            return False
        a, i = acked.get(rel), index.get(rel)
        return (isinstance(a, dict) and isinstance(i, dict) and bool(i.get("sha256"))
                and a.get("sha256") == i.get("sha256") and st.st_size == i.get("size") and st.st_mtime == i.get("mtime"))

    candidates = []                     # (item, respaldado)

    def add(p: pathlib.Path, kind: str, mtime: float, ok: bool) -> None:
        try:
            candidates.append(({"path": str(p), "kind": kind, "bytes": _size(p), "mtime": mtime}, ok))
        except OSError:
            pass

    devices = paths.devices_dir()
    if devices.is_dir():
        for home in devices.iterdir():
            if home.is_symlink() or not home.is_dir():
                continue
            for mtime, f in _closed_logs(home)[:-1]:          # el último cerrado de cada placa queda
                add(f, "session", mtime, archived(f))
    for jobs in _job_dirs_by_owner().values():
        dated = []
        for j in jobs:
            try:
                dated.append((_newest_mtime(j), j))
            except OSError:
                pass
        dated.sort(key=lambda t: (t[0], t[1].name))
        for mtime, j in dated[:-1]:                           # el último job de cada placa queda
            files = [j / n for n in JOB_FILES if (j / n).is_file()]
            add(j, "job", mtime, bool(files) and all(archived(f) for f in files))

    items = [{**it, "reason": "acked", "unarchived": False} for it, ok in candidates if ok]
    try:
        total, used, _free = disk_usage(str(paths.esp_base()))
    except OSError:
        return items
    used -= sum(it["bytes"] for it in items)
    rest = sorted((it for it, ok in candidates if not ok), key=lambda it: it["mtime"])
    for it in rest:
        if total <= 0 or used <= DISK_HIGH * total:
            break
        items.append({**it, "reason": "disk", "unarchived": True})
        used -= it["bytes"]
    return items


def _record_unarchived(item: dict) -> None:
    """Evento `cleanup` en la placa: se borró algo que el master no tenía."""
    p = pathlib.Path(item["path"])
    home = p.parent.parent if item["kind"] == "job" else p.parent
    if home.parent != paths.devices_dir():
        return                                                # jobs del esquema viejo, sin placa
    detail = {"path": rel_path(p), "kind": item["kind"], "bytes": item["bytes"], "unarchived": True,
              "reason": item["reason"]}
    try:
        if events.record(home / "output.log", "cleanup", detail, by="cleanup") is None:
            events.append(home / "events.jsonl", events.make("cleanup", None, detail, by="cleanup"))
    except OSError:
        pass


def summary_archive(items: list) -> dict:
    out = {"total_bytes": sum(i["bytes"] for i in items)}
    for reason in ("acked", "disk"):
        mine = [i for i in items if i["reason"] == reason]
        out[reason] = {"count": len(mine), "bytes": sum(i["bytes"] for i in mine)}
    out["deleted"] = [rel_path(pathlib.Path(i["path"])) for i in items]
    return out


def run_archive(disk_usage: Optional[Callable] = None) -> dict:
    """plan_archive() + apply() + eventos de lo borrado sin respaldo: summary_archive() de lo borrado, con
    `freed_bytes` y `errors`."""
    items = plan_archive(disk_usage)
    done, errors = apply(items)
    for i in done:
        if i["unarchived"]:
            _record_unarchived(i)
    res = summary_archive(done)
    res["freed_bytes"] = res.pop("total_bytes")
    res["errors"] = errors
    return res


def summary(items: list, days: int) -> dict:
    out = {"days": days, "total_bytes": sum(i["bytes"] for i in items)}
    for kind, key in (("session", "sessions"), ("job", "jobs")):
        mine = [i for i in items if i["kind"] == kind]
        out[key] = {"count": len(mine), "bytes": sum(i["bytes"] for i in mine)}
    return out


def _inside_base(p: pathlib.Path) -> bool:
    base = paths.esp_base().resolve()
    try:
        p.resolve().relative_to(base)
    except ValueError:
        return False
    return p.resolve() != base


def apply(items: list) -> tuple:
    """Borra lo de plan() (solo dentro de ESP_BASE). Devuelve (borrados, errores)."""
    done, errors = [], []
    for i in items:
        p = pathlib.Path(i["path"])
        if not _inside_base(p):
            errors.append({"path": i["path"], "error": "fuera de ESP_BASE"})
            continue
        try:
            if i["kind"] == "job":
                shutil.rmtree(p)
            else:
                p.unlink()
            done.append(i)
        except FileNotFoundError:
            pass
        except OSError as e:
            errors.append({"path": i["path"], "error": str(e)})
    return done, errors


def run(days: int = DEFAULT_DAYS, now: Optional[float] = None) -> dict:
    """plan() + apply(): summary() de lo borrado con `freed_bytes` y `errors`. Sin taglog: su sink es stdout, que
    con --json lee el api."""
    items = plan(days, now)
    done, errors = apply(items)
    res = summary(done, days)
    res["freed_bytes"] = res.pop("total_bytes")
    res["errors"] = errors
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m server.cleanup",
                                 description="Borra sesiones de log rotadas y flasheos viejos del bench.")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS, help=f"más viejos que N días (default {DEFAULT_DAYS})")
    ap.add_argument("--dry-run", action="store_true", help="solo mostrar qué se borraría")
    ap.add_argument("--json", action="store_true", help="salida JSON (la usa el api)")
    ap.add_argument("--base", help="ESP_BASE (sudo no pasa el entorno)")
    ap.add_argument("--archive", action="store_true",
                    help="política del archivo: lo respaldado en bench-master, y lo más viejo con el disco > 90%%")
    args = ap.parse_args(argv)
    if args.base:
        os.environ["ESP_BASE"] = args.base
    if args.archive:
        return _main_archive(args)
    try:
        if args.dry_run:
            items = plan(args.days)
            res = summary(items, args.days)
        else:
            items = None
            res = run(args.days)
    except ValueError as e:
        print(json.dumps({"error": str(e)}) if args.json else f"error: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res))
        return 0
    if items is not None:
        for i in items:
            print(f"{i['kind']:7} {i['bytes'] / 1e6:8.1f} MB  {i['path']}")
    mb = (res.get("freed_bytes", res.get("total_bytes")) or 0) / 1e6
    verb = "se liberarían" if args.dry_run else "liberados"
    print(f"{res['sessions']['count']} sesiones, {res['jobs']['count']} jobs: {mb:.1f} MB {verb}")
    for e in res.get("errors", []):
        print(f"error: {e['path']}: {e['error']}", file=sys.stderr)
    return 1 if res.get("errors") else 0


def _main_archive(args) -> int:
    if args.dry_run:
        items = plan_archive()
        res = summary_archive(items)
    else:
        items = None
        res = run_archive()
    if args.json:
        print(json.dumps(res))
        return 0
    for i in items or []:
        print(f"{i['reason']:6} {i['bytes'] / 1e6:8.1f} MB  {i['path']}")
    mb = (res.get("freed_bytes", res.get("total_bytes")) or 0) / 1e6
    verb = "se liberarían" if args.dry_run else "liberados"
    print(f"{res['acked']['count']} respaldados, {res['disk']['count']} sin respaldo (disco): {mb:.1f} MB {verb}")
    for e in res.get("errors", []):
        print(f"error: {e['path']}: {e['error']}", file=sys.stderr)
    return 1 if res.get("errors") else 0


if __name__ == "__main__":
    sys.exit(main())
