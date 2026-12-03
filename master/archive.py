"""
archive.py — el archivo de bench-master (spec bench-v3 §6.6, §6.7 y §7.1; D8–D10).

El master le pide a cada bench (pull por el 8080, nunca push) lo que expone remote/server/archive.py:

    manifest?since=<seq>  →  los archivos cerrados nuevos: se bajan con `file`, se verifica el sha256, se escriben
                             atómicos y se manda el ack (el bench los puede borrar: D9)
    tail?path=&offset=    →  la copia incremental de output.log (con session/segment: si rotó, se baja el segmento
                             cerrado entero y se sigue el nuevo desde 0) y de events.jsonl

Cuándo (D10, §6.6), en el hilo `Archiver`, una vuelta cada `poll_s`:
- los cerrados, apenas aparecen en el manifest;
- la sesión viva (output.log y events.jsonl de cada placa), cada `live_every` (1 h); enseguida si en /api/devices
  (lo que el master ya pollea) aparece un reset, un panic, un boot loop o un flash de esa placa, como mucho una vez
  cada `trigger_every` (10 min) por placa;
- un archivo por vez (un solo hilo), con tope de `rate` (1 MB/s); en pausa en un bench mientras alguna de sus placas
  flashea, borra o corre tests;
- bench offline o que falla: backoff (1 min, 2, 4... hasta 1 h); retoma por offset y por seq (state.json).

Dónde (§6.7), en --archive-dir:

    devices/<MAC>/sessions/<bench>__output_<sesión>[_<n>].log.gz   sesiones y segmentos cerrados
    devices/<MAC>/live/<bench>__output.log                         copia incremental del segmento en curso
    devices/<MAC>/events/<bench>.jsonl                             eventos
    devices/<MAC>/jobs/<bench>__<job_id>/                          job.log, result.json, firmware.elf
    devices/<MAC>/meta.json                                        último bench, nombre, props, nota; benches
    benches/<bench_id>/                                            state.json (el del archiver), devices.json y
                                                                   properties.json (snapshot diario)

`<bench>` es el nombre del bench la primera vez que se lo vio (queda en state.json: renombrarlo no parte los
archivos). Retención: lo cerrado (sesiones y jobs) de más de `days` días, por la fecha del original.

Lectura offline (§7.1): ArchiveReader arma, para un bench que no contesta, las mismas respuestas que el bench
(/api/board/{key}/events|log, /api/device/{tty}/sessions|jobs) con logrange y history apuntados al archivo
(ArchiveBoardLog: las sesiones comprimidas se descomprimen a .cache/ cuando hacen falta).
"""
import asyncio
import base64
import datetime
import gzip
import hashlib
import json
import os
import pathlib
import re
import shutil
import struct
import sys
import threading
import time
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs

import httpx
from fastapi import HTTPException
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "remote"))
sys.path.insert(0, str(REPO_DIR))

from client import benches  # noqa: E402
from server import events as bench_events  # noqa: E402
from server import history, logrange  # noqa: E402

DEFAULT_DIR = "/opt/esp/archive"
DEFAULT_DAYS = 180
RATE = 1024 * 1024              # bytes/s por transferencia (D10)
CHUNK = 256 * 1024
TAIL_LIMIT = 1024 * 1024
POLL_S = 60.0
LIVE_EVERY = 3600.0             # la sesión viva, sin novedades
TRIGGER_EVERY = 600.0           # con novedades, como mucho una vez cada 10 min por placa
BYTES_PER_TICK = 64 * 1024 * 1024   # cerrados por bench por vuelta (después siguen los demás benches)
BACKOFF_MAX = 3600.0
META_EVERY = 86400.0            # snapshot de devices.json / properties.json
MISMATCH_RETRIES = 3            # sha256 distinto: se reintenta y después se deja (el bench lo rehashea con otro seq)
CACHE_MAX = 1024 * 1024 * 1024  # sesiones descomprimidas para leer offline
AUTH_ENV = "ESPBENCH_ARCHIVE_AUTH"
SOURCE_HEADER = "X-Espbench-Source"
ARCHIVED_AT_HEADER = "X-Espbench-Archived-At"

BUSY_STATES = ("flashing", "erasing")
_LOG_RE = re.compile(r"devices/([0-9A-F]{12})/(output_[0-9_]+\.log)")
_JOB_RE = re.compile(r"devices/([0-9A-F]{12})/jobs/(job_[A-Za-z0-9_.-]+)/(job\.log|result\.json|firmware\.elf)")
_MAC_RE = re.compile(r"[0-9A-F]{12}")
_SID_RE = re.compile(r"output_(\d{8}_\d{6}_\d+)(?:_(\d+))?\.log")


class ArchiveError(Exception):
    pass


class ShaMismatch(ArchiveError):
    pass


def _iso(epoch: Optional[float]) -> Optional[str]:
    if not epoch:
        return None
    return datetime.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _norm_mac(mac: str) -> str:
    return (mac or "").upper().replace(":", "").replace("-", "")


def slugify(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", name or "").strip(".-") or "bench"


def bench_dir_id(bench) -> str:
    """Directorio de un bench en benches/: su MAC (sin separadores), o el nombre si es un bench viejo sin id."""
    return _norm_mac(bench.id) if bench.id else "name-" + slugify(bench.name)


def read_json(path: pathlib.Path) -> dict:
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def _paused(bench) -> Optional[str]:
    """Por qué no se le pide nada a un bench ahora: una placa flasheando, borrando o corriendo tests."""
    for d in bench.devices:
        if d.get("state") in BUSY_STATES:
            return f"{d.get('tty_name')}: {d.get('state')}"
        if (d.get("test") or {}).get("status") == "running":
            return f"{d.get('tty_name')}: tests"
    return None


def _signature(d: dict) -> tuple:
    """Lo que cambia con una novedad de la placa: un reset, un panic, un boot loop o un flash."""
    h = d.get("health") or {}
    return (h.get("boots"), h.get("panics"), bool(h.get("boot_loop")), d.get("last_flash_ts"))


# ---------- disposición del archivo ----------

class Layout:
    def __init__(self, root):
        self.root = pathlib.Path(root)

    def device(self, mac: str) -> pathlib.Path:
        return self.root / "devices" / _norm_mac(mac)

    def bench(self, bid: str) -> pathlib.Path:
        return self.root / "benches" / bid

    def session(self, mac: str, slug: str, name: str) -> pathlib.Path:
        return self.device(mac) / "sessions" / f"{slug}__{name}.gz"

    def live(self, mac: str, slug: str) -> pathlib.Path:
        return self.device(mac) / "live" / f"{slug}__output.log"

    def events(self, mac: str, slug: str) -> pathlib.Path:
        return self.device(mac) / "events" / f"{slug}.jsonl"

    def job(self, mac: str, slug: str, job_id: str) -> pathlib.Path:
        return self.device(mac) / "jobs" / f"{slug}__{job_id}"

    def meta(self, mac: str) -> pathlib.Path:
        return self.device(mac) / "meta.json"

    def cache(self) -> pathlib.Path:
        return self.root / ".cache"

    def dest(self, rel: str, slug: str) -> pathlib.Path:
        """Dónde va en el archivo un path del manifest del bench (lista blanca: otro path → ArchiveError)."""
        m = _LOG_RE.fullmatch(rel)
        if m:
            return self.session(m.group(1), slug, m.group(2))
        m = _JOB_RE.fullmatch(rel)
        if m:
            return self.job(m.group(1), slug, m.group(2)) / m.group(3)
        raise ArchiveError(f"path inesperado en el manifest: {rel!r}")


# ---------- el hilo ----------

class Archiver:
    """Pull del archivo de todos los benches que conoce el BenchCache. `tick()` es una vuelta (los tests la llaman
    directo, con reloj y sleep falsos); `start()` la repite cada `poll_s` en un hilo."""

    def __init__(self, root, cache, days: int = DEFAULT_DAYS, auth_file: Optional[str] = None,
                 authorization: Optional[str] = None,
                 client: Optional[httpx.Client] = None, poll_s: float = POLL_S, rate: float = RATE,
                 live_every: float = LIVE_EVERY, trigger_every: float = TRIGGER_EVERY,
                 bytes_per_tick: int = BYTES_PER_TICK, now: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic,
                 log: Callable[[str], None] = lambda m: print(f"[archiver] {m}", file=sys.stderr)):
        self.layout = Layout(root)
        self.root = self.layout.root
        self.cache = cache
        self.days = days
        self.auth_file = auth_file
        self.authorization = authorization      # Bearer benchmaster:<clave> (F1): si no hay auth_file ni env
        self.client = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=5.0))
        self.poll_s, self.rate = poll_s, rate
        self.live_every, self.trigger_every = live_every, trigger_every
        self.bytes_per_tick = bytes_per_tick
        self.now, self.sleep, self.mono, self.log = now, sleep, monotonic, log
        self._states: Dict[str, dict] = {}       # bench_id → state (también en benches/<id>/state.json)
        self._runtime: Dict[str, dict] = {}      # bench_id → lo que no se guarda (pausa, pendientes)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_retention = 0.0
        self._size_cache = (0.0, 0)

    # ----- ciclo -----

    def start(self) -> None:
        """Arranca el hilo. Con poll_s <= 0 no (tests: llaman tick())."""
        self.root.mkdir(parents=True, exist_ok=True)
        if self._thread is None and self.poll_s > 0:
            self._thread = threading.Thread(target=self._run, name="archiver", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:          # una vuelta rota no mata el hilo
                self.log(f"vuelta falló: {e}")
            self._stop.wait(self.poll_s)

    def tick(self) -> None:
        for st in list(self.cache.states()):
            if self._stop.is_set():
                return
            self.bench_round(st)
        if self.now() - self._last_retention >= 86400:
            self.retention()

    # ----- estado por bench -----

    def _state(self, bench) -> dict:
        bid = bench_dir_id(bench)
        with self._lock:
            s = self._states.get(bid)
            if s is None:
                s = read_json(self.layout.bench(bid) / "state.json")
                s.setdefault("slug", slugify(bench.name))
                for k, v in (("seq", 0), ("queue", []), ("live", {}), ("done", {}), ("fails", 0)):
                    s.setdefault(k, v)
                self._states[bid] = s
                self._runtime[bid] = {}
            s["bid"], s["name"], s["url"] = bid, bench.name, bench.url
            return s

    def _save(self, s: dict) -> None:
        with self._lock:
            write_json(self.layout.bench(s["bid"]) / "state.json", s)

    def bench_states(self) -> List[dict]:
        """Los benches del archivo, también los que no están en el cache (master recién arrancado)."""
        out = {}
        for p in sorted((self.root / "benches").glob("*/state.json")):
            s = read_json(p)
            if s.get("bid"):
                out[s["bid"]] = s
        with self._lock:
            out.update({bid: s for bid, s in self._states.items()})
        return list(out.values())

    # ----- una vuelta por bench -----

    def bench_round(self, st) -> None:
        b = st.bench
        s = self._state(b)
        rt = self._runtime[s["bid"]]
        now = self.now()
        self._devices_seen(b, s, now)
        if not st.online:
            rt["status"] = "offline"
            return
        reason = _paused(b)
        rt["paused"] = reason
        if reason:
            rt["status"] = "paused"
            return
        if now < s.get("next_try", 0):
            rt["status"] = "backoff"
            return
        try:
            rt["status"] = "pulling"
            m = self._get_json(b, "api/archive/manifest", {"since": s["seq"]})
            self._enqueue(s, m)
            rt["bench_pending"] = m.get("pending", 0)
            self._save(s)
            self._closed(b, s)
            self._live(b, s, m.get("live") or [])
            self._meta_snapshot(b, s, m.get("meta") or [])
            s["fails"], s["last_error"], s["next_try"] = 0, None, 0
            s["last_pull"] = self.now()
            rt["status"] = "ok"
        except (httpx.HTTPError, ArchiveError, OSError, ValueError) as e:
            s["fails"] = s.get("fails", 0) + 1
            s["last_error"] = f"{type(e).__name__}: {e}"
            s["next_try"] = self.now() + min(BACKOFF_MAX, 60.0 * 2 ** (s["fails"] - 1))
            rt["status"] = "error"
            self.log(f"{b.name}: {s['last_error']} (reintento en {s['next_try'] - self.now():.0f} s)")
        finally:
            self._save(s)

    def _devices_seen(self, b, s: dict, now: float) -> None:
        """meta.json de cada placa (para la lectura offline y el historial) y las novedades que adelantan su pull."""
        for d in b.devices:
            mac = _norm_mac(d.get("mac") or "")
            if not _MAC_RE.fullmatch(mac):
                continue
            lv = s["live"].setdefault(mac, {})
            sig = list(_signature(d))
            if lv.get("sig") is not None and lv["sig"] != sig:
                lv["trigger"] = True
            lv["sig"] = sig
            self._write_meta(mac, b, s, d, now)

    def _write_meta(self, mac: str, b, s: dict, d: dict, now: float) -> None:
        path = self.layout.meta(mac)
        meta = read_json(path)
        info = {k: d.get(k) for k in ("device_key", "sn", "hw_model", "note", "props", "tty_name",
                                      "fw_project", "fw_version")}
        entry = {"name": b.name, "bench_id": s["bid"], "tty_name": d.get("tty_name")}
        old_seen = (meta.get("benches") or {}).get(s["slug"], {}).get("last_seen", 0)
        changed = any(meta.get(k) != v for k, v in info.items()) or meta.get("bench") != s["slug"] \
            or (meta.get("benches") or {}).get(s["slug"], {}).get("tty_name") != entry["tty_name"]
        if not changed and now - old_seen < 3600:
            return
        meta.update(info, mac=mac, bench=s["slug"], bench_name=b.name)
        meta.setdefault("benches", {})[s["slug"]] = {**entry, "last_seen": now}
        write_json(path, meta)

    def _enqueue(self, s: dict, m: dict) -> None:
        q = {it["path"]: it for it in s["queue"]}
        for it in m.get("items") or []:
            done = s["done"].get(it.get("path"))
            if done and done.get("sha256") == it.get("sha256") and it.get("acked"):
                continue
            q[it["path"]] = {k: it.get(k) for k in ("path", "sha256", "mtime", "size", "seq", "kind")}
        s["queue"] = sorted(q.values(), key=lambda it: it.get("seq") or 0)
        s["seq"] = max(s["seq"], int(m.get("seq") or 0))

    # ----- cerrados -----

    def _closed(self, b, s: dict) -> None:
        budget = self.bytes_per_tick
        for it in list(s["queue"]):
            if budget <= 0:
                return
            done = s["done"].get(it["path"])
            try:
                if not (done and done.get("sha256") == it.get("sha256")):     # ya bajado: falta el ack
                    self._download(b, s, it["path"], it.get("sha256"), it.get("mtime"))
            except ShaMismatch as e:
                it["mismatch"] = it.get("mismatch", 0) + 1
                self.log(f"{b.name}: {e}")
                if it["mismatch"] >= MISMATCH_RETRIES:
                    s["queue"].remove(it)
                self._save(s)
                continue
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (400, 404):         # ya no está (o no es para nosotros): se deja
                    s["queue"].remove(it)
                    self._save(s)
                    continue
                raise
            s["queue"].remove(it)
            self._ack(b, [{"path": it["path"], "sha256": it["sha256"]}])
            budget -= it.get("size") or 0
            self._save(s)

    def _download(self, b, s: dict, rel: str, sha: Optional[str], mtime: Optional[float] = None) -> str:
        """`file` → destino del archivo (gzip para las sesiones), atómico, con el sha256 verificado contra el del
        manifest (o, si no se tiene, el del header del bench). Devuelve el sha256."""
        dest = self.layout.dest(rel, s["slug"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        h = hashlib.sha256()
        try:
            with self.client.stream("GET", self._url(b, "api/archive/file"), params={"path": rel},
                                    headers=self._headers()) as r:
                r.raise_for_status()
                expected = (sha or r.headers.get("x-archive-sha256") or "").lower()
                with open(tmp, "wb") as raw:
                    out = gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) if dest.name.endswith(".gz") else raw
                    t0, sent = self.mono(), 0
                    for chunk in r.iter_bytes(CHUNK):
                        h.update(chunk)
                        out.write(chunk)
                        sent += len(chunk)
                        self._throttle(t0, sent)
                    if out is not raw:
                        out.close()
                    raw.flush()
                    os.fsync(raw.fileno())
            got = h.hexdigest()
            if not expected or got != expected:
                raise ShaMismatch(f"{rel}: sha256 {got[:12]}… ≠ {expected[:12] or '?'}… "
                                  "(no se guarda ni se ackea)")
            if mtime:
                os.utime(tmp, (mtime, mtime))
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                tmp.unlink()
        s["done"][rel] = {"sha256": got, "at": self.now()}
        return got

    def _ack(self, b, items: list) -> None:
        r = self.client.post(self._url(b, "api/archive/ack"), json={"items": items}, headers=self._headers())
        r.raise_for_status()
        rejected = r.json().get("rejected") or []
        if rejected:
            self.log(f"{b.name}: ack rechazado: {rejected}")

    # ----- sesión viva -----

    def _live(self, b, s: dict, live: list) -> None:
        """output.log y events.jsonl de cada placa: cada live_every, o antes si hubo una novedad (como mucho cada
        trigger_every por placa)."""
        now = self.now()
        kinds: Dict[str, set] = {}
        for e in live:
            if e.get("mac") and _MAC_RE.fullmatch(e["mac"]):
                kinds.setdefault(e["mac"], set()).add(e.get("kind"))
        for mac, have in kinds.items():
            lv = s["live"].setdefault(mac, {})
            due = now - lv.get("pulled", 0) >= self.live_every
            trig = bool(lv.get("trigger")) and now - lv.get("trigger_pulled", 0) >= self.trigger_every
            if not (due or trig):
                continue
            if "live" in have:
                self._tail_log(b, s, mac, lv)
            if "events" in have:
                self._tail_events(b, s, mac, lv)
            lv["pulled"] = self.now()
            if trig:
                lv["trigger"], lv["trigger_pulled"] = False, self.now()
            self._save(s)

    def _tail(self, b, path: str, offset: int, session=None, segment=None) -> dict:
        params = {"path": path, "offset": offset, "limit": TAIL_LIMIT}
        if session:
            params.update(session=session, segment=segment or 0)
        t0 = self.mono()
        r = self._get_json(b, "api/archive/tail", params)
        if not r.get("rotated"):
            self._throttle(t0, len(r.get("data") or "") * 3 // 4)
        return r

    def _tail_log(self, b, s: dict, mac: str, lv: dict) -> None:
        dest = self.layout.live(mac, s["slug"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        path = f"devices/{mac}/output.log"
        while True:
            r = self._tail(b, path, lv.get("offset", 0), lv.get("session"), lv.get("segment"))
            if r.get("rotated"):
                self._rotated(b, s, mac, lv, r.get("closed_path"))
                lv.update(session=r.get("session"), segment=r.get("segment"), offset=0)
                dest.write_bytes(b"")
                self._save(s)
                continue
            if lv.get("session") is None:
                lv.update(session=r.get("session"), segment=r.get("segment"))
                if lv.get("offset", 0) == 0:
                    dest.write_bytes(b"")
            data = base64.b64decode(r.get("data") or "")
            if data:
                with open(dest, "ab") as f:
                    f.write(data)
            lv["offset"] = r.get("next_offset", lv.get("offset", 0))
            self._save(s)
            if not r.get("more"):
                return

    def _rotated(self, b, s: dict, mac: str, lv: dict, closed: Optional[str]) -> None:
        """El segmento que se venía siguiendo se cerró: se baja entero (y se ackea) y la copia parcial se descarta.
        Si ya no está en el bench, lo que se tenía queda como <...>.partial.log.gz."""
        live = self.layout.live(mac, s["slug"])
        if closed:
            done = s["done"].get(closed)
            if not done:
                sha = self._download(b, s, closed, None)
                self._ack(b, [{"path": closed, "sha256": sha}])
                s["queue"] = [it for it in s["queue"] if it["path"] != closed]
            return
        if lv.get("session") and live.exists() and live.stat().st_size:
            seg = lv.get("segment") or 0
            name = f"output_{lv['session']}_{seg}.partial.log"
            dest = self.layout.session(mac, s["slug"], name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(live, "rb") as src, gzip.open(dest.with_name(dest.name + ".part"), "wb") as out:
                shutil.copyfileobj(src, out)
            os.replace(dest.with_name(dest.name + ".part"), dest)

    def _tail_events(self, b, s: dict, mac: str, lv: dict) -> None:
        dest = self.layout.events(mac, s["slug"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        path = f"devices/{mac}/events.jsonl"
        while True:
            r = self._tail(b, path, lv.get("events_offset", 0))
            if r.get("rotated"):                          # reemplazado en el bench: lo que se tenía queda aparte
                if dest.exists() and dest.stat().st_size:
                    os.replace(dest, dest.with_name(f"{dest.stem}.{int(self.now())}.jsonl"))
                lv["events_offset"] = 0
                continue
            data = base64.b64decode(r.get("data") or "")
            if data:
                with open(dest, "ab") as f:
                    f.write(data)
            lv["events_offset"] = r.get("next_offset", lv.get("events_offset", 0))
            self._save(s)
            if not r.get("more"):
                return

    def _meta_snapshot(self, b, s: dict, meta: list) -> None:
        if self.now() - s.get("meta_at", 0) < META_EVERY:
            return
        for e in meta:
            rel = e.get("path")
            if rel not in ("devices.json", "meta/properties.json"):
                continue
            r = self.client.get(self._url(b, "api/archive/file"), params={"path": rel}, headers=self._headers())
            r.raise_for_status()
            dest = self.layout.bench(s["bid"]) / pathlib.PurePosixPath(rel).name
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(r.content)
            os.replace(tmp, dest)
        s["meta_at"] = self.now()

    # ----- utilidades -----

    def auth(self) -> Optional[str]:
        """El valor del header Authorization: --archive-auth-file (se relee en cada pedido), ESPBENCH_ARCHIVE_AUTH, o
        la credencial de benchmaster del master (F1: `Bearer benchmaster:<clave>`, rol archiver; --users-key-file /
        ESPBENCH_MASTER_KEY). Sin nada, sin header (un bench sin users.json ni token)."""
        if self.auth_file:
            try:
                return pathlib.Path(self.auth_file).read_text().strip() or None
            except OSError:
                return None
        return os.environ.get(AUTH_ENV) or self.authorization or None

    def _headers(self) -> dict:
        a = self.auth()
        return {"Authorization": a} if a else {}

    @staticmethod
    def _url(b, path: str) -> str:
        return f"{b.url.rstrip('/')}/{path}"

    def _get_json(self, b, path: str, params: dict) -> dict:
        r = self.client.get(self._url(b, path), params=params, headers=self._headers())
        r.raise_for_status()
        return r.json()

    def _throttle(self, t0: float, sent: int) -> None:
        wait = sent / self.rate - (self.mono() - t0)
        if wait > 0:
            self.sleep(wait)

    # ----- retención y estado -----

    def retention(self) -> dict:
        """Borra lo cerrado (sesiones y jobs) de más de `days` días, por la fecha del original."""
        self._last_retention = self.now()
        cutoff = self.now() - self.days * 86400
        removed = 0
        for d in (self.root / "devices").glob("*"):
            for f in (d / "sessions").glob("*.gz"):
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    removed += 1
            for j in (d / "jobs").glob("*"):
                if j.is_dir() and max([p.stat().st_mtime for p in j.iterdir()] or [j.stat().st_mtime]) < cutoff:
                    shutil.rmtree(j)
                    removed += 1
        with self._lock:
            for s in self._states.values():
                s["done"] = {k: v for k, v in s["done"].items() if v.get("at", 0) >= cutoff}
        return {"removed": removed}

    def size_bytes(self) -> int:
        t, size = self._size_cache
        if self.now() - t < 60:
            return size
        size = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file() and ".cache" not in p.parts)
        self._size_cache = (self.now(), size)
        return size

    def status(self) -> dict:
        out = []
        for s in self.bench_states():
            rt = self._runtime.get(s["bid"], {})
            out.append({"name": s.get("name"), "id": s["bid"], "slug": s.get("slug"),
                        "last_pull": _iso(s.get("last_pull")), "last_error": s.get("last_error"),
                        "next_try": _iso(s.get("next_try")), "seq": s.get("seq"),
                        "pending": len(s.get("queue") or []) + (rt.get("bench_pending") or 0),
                        "status": rt.get("status", "idle"), "paused": rt.get("paused")})
        return {"enabled": True, "dir": str(self.root), "retention_days": self.days, "size_bytes": self.size_bytes(),
                "benches": sorted(out, key=lambda b: b["name"] or "")}


# ---------- lectura offline (§7.1) ----------

def _gzip_size(path: pathlib.Path) -> int:
    """Tamaño descomprimido (ISIZE del trailer, módulo 4 GB) sin descomprimir."""
    try:
        with open(path, "rb") as f:
            f.seek(-4, os.SEEK_END)
            return struct.unpack("<I", f.read(4))[0]
    except OSError:
        return 0


class ArchiveBoardLog(logrange.BoardLog):
    """Una placa en un bench, desde el archivo: la copia viva es output.log, events/<bench>.jsonl los eventos, y las
    sesiones comprimidas se descomprimen a .cache/ cuando un rango las necesita."""

    def __init__(self, layout: Layout, mac: str, slug: str):
        super().__init__(layout.device(mac))
        self.layout, self.mac, self.slug = layout, mac, slug
        self.current_path = layout.live(mac, slug)
        self.events_path = layout.events(mac, slug)

    def session_files(self, sid: str) -> list:
        sessions = self.home / "sessions"
        found = [sessions / f"{self.slug}__output_{sid}.log.gz"] + \
            sorted(sessions.glob(f"{self.slug}__output_{sid}_*.log.gz"))
        return [p for p in (self.plain(f) for f in found if f.is_file()) if p is not None]

    def plain(self, gz: pathlib.Path) -> Optional[pathlib.Path]:
        """La sesión descomprimida en .cache/ (una vez; se rehace si el .gz es más nuevo)."""
        out = self.layout.cache() / self.mac / gz.name[:-len(".gz")]
        try:
            if out.exists() and out.stat().st_mtime >= gz.stat().st_mtime:
                return out
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
            with gzip.open(gz, "rb") as src, open(tmp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, out)
        except (OSError, EOFError):
            return None
        _prune_cache(self.layout.cache())
        return out


def _prune_cache(cache: pathlib.Path, limit: int = CACHE_MAX) -> None:
    files = sorted((p for p in cache.rglob("*.log") if p.is_file()), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for p in files[:-1]:
        if total <= limit:
            return
        total -= p.stat().st_size
        p.unlink()


_RANGE_STATUS = {"bad_anchor": 400, "bad_request": 400, "cursor_expired": 410, "not_found": 404}
_TRUE = ("1", "true", "True")


class ArchiveReader:
    """Las lecturas de historial de un bench que no contesta, desde el archivo, con la forma del bench."""

    def __init__(self, root, archiver: Optional[Archiver] = None):
        self.layout = Layout(root)
        self.archiver = archiver

    def _bench_states(self) -> List[dict]:
        if self.archiver is not None:
            return self.archiver.bench_states()
        return [read_json(p) for p in sorted((self.layout.root / "benches").glob("*/state.json"))]

    def bench(self, name: str) -> Optional[dict]:
        for s in self._bench_states():
            if name in (s.get("name"), s.get("slug")):
                return s
        return None

    def _metas(self):
        for p in sorted((self.layout.root / "devices").glob("*/meta.json")):
            m = read_json(p)
            if m.get("mac"):
                yield m

    def board(self, key: str, slug: Optional[str] = None) -> Optional[dict]:
        """meta.json de la placa `key` (device_key, SN, MAC, tty) que pasó por el bench `slug` (None: cualquiera)."""
        for m in self._metas():
            for s, e in (m.get("benches") or {}).items():
                if slug is not None and s != slug:
                    continue
                d = {**m, "tty_name": e.get("tty_name")}
                if benches.device_matches(key, e.get("name") or s, d) or benches.device_matches(key, s, d):
                    return m
        return None

    def respond(self, name: str, path: str, query: str) -> Optional[Response]:
        """La respuesta del archivo para un GET de historial al bench `name`, o None (no es una lectura de historial,
        o el archivo no tiene ese bench)."""
        s = self.bench(name)
        if s is None:
            return None
        parts = path.strip("/").split("/")
        q = {k: v[-1] for k, v in parse_qs(query or "", keep_blank_values=True).items()}
        slug = s.get("slug")
        headers = {SOURCE_HEADER: "archive"}
        if s.get("last_pull"):
            headers[ARCHIVED_AT_HEADER] = _iso(s["last_pull"])
        if len(parts) == 4 and parts[:2] == ["api", "board"] and parts[3] in ("events", "log"):
            m = self.board(parts[2], slug)
            if m is None:
                return JSONResponse({"detail": {"error": "not_found", "message": f"no hay placa '{parts[2]}' en el "
                                                f"archivo de {name}"}}, status_code=404, headers=headers)
            board = ArchiveBoardLog(self.layout, m["mac"], slug)
            try:
                body = self._range(parts[3], board, q)
            except logrange.RangeError as e:
                return JSONResponse({"detail": {"error": e.error, "message": e.message}},
                                    status_code=_RANGE_STATUS.get(e.error, 400), headers=headers)
            return JSONResponse(body, headers=headers)
        if len(parts) >= 4 and parts[:2] == ["api", "device"] and parts[3] in ("sessions", "jobs"):
            m = self.board(parts[2], slug)
            if m is None:
                return JSONResponse({"detail": f"'{parts[2]}' no está en el archivo de {name}"}, status_code=404,
                                    headers=headers)
            if parts[3] == "sessions":
                return self._sessions(m["mac"], slug, parts[4:], q, headers, parts[2])
            return self._jobs(m["mac"], slug, parts[4:], headers)
        return None

    @staticmethod
    def _range(kind: str, board: ArchiveBoardLog, q: dict) -> dict:
        if kind == "events":
            return logrange.list_events(board, types=q.get("type"), since=q.get("since"), limit=q.get("limit"),
                                        order=q.get("order"), counts=q.get("counts") in _TRUE)
        return logrange.read_range(board, since=q.get("since"), until=q.get("until"), around=q.get("around"),
                                   before=q.get("before"), after=q.get("after"), max_lines=q.get("max_lines"),
                                   grep=q.get("grep"), src=q.get("src"), raw=q.get("raw") in _TRUE,
                                   echo=q.get("echo"), live=False, cat=q.get("cat"), level=q.get("level"))

    def sessions(self, mac: str, slug: str) -> list:
        out = []
        live = self.layout.live(mac, slug)
        if live.is_file():
            st = live.stat()
            out.append(history.session_entry("output.log", st.st_size, st.st_mtime, bench_events.read_log_id(live)))
        for gz in sorted((self.layout.device(mac) / "sessions").glob(f"{slug}__output_*.log.gz")):
            name = gz.name[len(slug) + 2:-len(".gz")]
            m = _SID_RE.fullmatch(name)
            if m is None:                                  # .partial y logs viejos sin pid: no se listan
                continue
            try:
                with gzip.open(gz, "rb") as f:
                    ident = bench_events._log_id_from_header(f.readline(1024))
            except (OSError, EOFError):
                ident = None
            out.append(history.session_entry(name, _gzip_size(gz), gz.stat().st_mtime, ident))
        return history.sort_sessions(out)

    def _sessions(self, mac: str, slug: str, rest: list, q: dict, headers: dict, tty: str) -> Response:
        if not rest:
            return JSONResponse(self.sessions(mac, slug), headers=headers)
        name = rest[0]
        if len(rest) != 1 or not history.SESSION_RE.fullmatch(name):
            return JSONResponse({"detail": f"sesión '{name}' no encontrada"}, status_code=404, headers=headers)
        if name == "output.log":
            path = self.layout.live(mac, slug)
        else:
            gz = self.layout.session(mac, slug, name)
            path = ArchiveBoardLog(self.layout, mac, slug).plain(gz) if gz.is_file() else None
            if path is None:                               # el último segmento, por el header
                path = self._segment_by_header(mac, slug, name)
        if path is None or not path.is_file():
            return JSONResponse({"detail": f"sesión '{name}' no encontrada"}, status_code=404, headers=headers)
        if q.get("download") in _TRUE:
            return FileResponse(path, media_type="text/plain", filename=f"{tty}_{name}", headers=headers)
        return PlainTextResponse(history.read_tail(path) or "", headers=headers)

    def _segment_by_header(self, mac: str, slug: str, name: str) -> Optional[pathlib.Path]:
        m = _SID_RE.fullmatch(name)
        if m is None or m.group(2) is None:
            return None
        want = (m.group(1), int(m.group(2)))
        board = ArchiveBoardLog(self.layout, mac, slug)
        live = self.layout.live(mac, slug)
        if bench_events.read_log_id(live) == want:
            return live
        for p in board.session_files(want[0]):
            if bench_events.read_log_id(p) == want:
                return p
        return None

    def jobs(self, mac: str, slug: str, limit: int = 30) -> list:
        jobs = []
        for d in sorted((self.layout.device(mac) / "jobs").glob(f"{slug}__job_*")):
            if d.is_dir():
                jobs.append(history.job_entry(d, job_id=d.name[len(slug) + 2:]))
        return history.sort_jobs(jobs, limit)

    def _jobs(self, mac: str, slug: str, rest: list, headers: dict) -> Response:
        if not rest:
            return JSONResponse(self.jobs(mac, slug), headers=headers)
        if len(rest) == 2 and rest[1] == "log" and history.JOB_ID_RE.fullmatch(rest[0]):
            log = self.layout.job(mac, slug, rest[0]) / "job.log"
            if log.is_file():
                return PlainTextResponse(history.read_tail(log) or "", headers=headers)
        return JSONResponse({"detail": f"job '{rest[0]}' sin log"}, status_code=404, headers=headers)

    def history(self, key: str) -> Optional[dict]:
        """Todo lo que el archivo tiene de una placa, de todos los benches por los que pasó."""
        m = self.board(key)
        if m is None:
            return None
        mac = m["mac"]
        out = []
        for slug, e in sorted((m.get("benches") or {}).items(), key=lambda kv: -(kv[1].get("last_seen") or 0)):
            evs = self.layout.events(mac, slug)
            n, last = 0, None
            if evs.is_file():
                for raw in bench_events.read_back(evs):
                    ev = bench_events.parse_line(raw)
                    if ev is not None:
                        last = last or ev.get("ts")
                        n += 1
            s = self.bench(slug) or {}
            live = self.layout.live(mac, slug)
            out.append({"bench": slug, "name": e.get("name") or s.get("name"), "tty_name": e.get("tty_name"),
                        "last_seen": _iso(e.get("last_seen")), "archived_at": _iso(s.get("last_pull")),
                        "sessions": self.sessions(mac, slug), "jobs": self.jobs(mac, slug, limit=1000),
                        "events": {"count": n, "last_ts": last},
                        "live": bench_events.read_log_id(live) is not None})
        return {"mac": mac, "meta": m, "benches": out}


# ---------- enganche con master/app.py ----------

def install(app, cache, archiver: Optional[Archiver], root=None) -> None:
    """Rutas del archivo en el master (antes de los estáticos) y app.state.archive_read para el proxy."""
    root = root if root is not None else (archiver.root if archiver is not None else None)
    reader = ArchiveReader(root, archiver) if root is not None else None
    app.state.archiver = archiver
    app.state.archive_reader = reader

    @app.get("/api/archive/status")
    async def archive_status():
        if archiver is None:
            return {"enabled": False, "dir": str(root) if root else None, "benches": []}
        return archiver.status()

    @app.get("/api/board/{key}/history")
    async def board_history(key: str):
        if reader is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": "sin archivo"})
        h = await asyncio.to_thread(reader.history, key)
        if h is None:
            raise HTTPException(status_code=404, detail={"error": "not_found",
                                                         "message": f"'{key}' no está en el archivo"})
        return h

    async def archive_read(name: str, path: str, request) -> Optional[Response]:
        if reader is None or request.method not in ("GET", "HEAD"):
            return None
        return await asyncio.to_thread(reader.respond, name, path, request.url.query)

    app.state.archive_read = archive_read
