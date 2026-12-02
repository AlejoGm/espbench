"""
queue.py — cola de espera de placas en bench-master (docs/specs/bench-v3.md §7.5, D11).

Abarca todos los benches: "dame una esp32-s3 con LTE apenas se libere". El master no reserva ni guarda claves de
usuarios: cuando una placa que cumple está libre, le pone un **lock de espera** (`hold`, 5 min) a nombre del primero
de la cola (`POST /api/device/{tty}/hold` en el bench, con su usuario de rol `scheduler`, que solo puede eso) y le
avisa. El cliente la reclama con su propia clave (`POST /reserve` en el bench). Si nadie la reclama a tiempo, el hold
vence solo en el bench y la entrada sale de la cola (`missed`): la placa queda para el siguiente.

    POST   /api/queue          {filter: "chip:esp32-s3 conectividad:lte", ttl_s}   → la entrada (principal = el login)
    GET    /api/queue                                                         → todas, con su posición
    GET    /api/queue/{id}[?wait=25]   long-poll: vuelve apenas deja de estar `waiting` (o a los `wait` s)
    DELETE /api/queue/{id}             el principal, su usuario o un admin (saca el hold si lo había)

Estados: waiting → held (con `hold: {bench, url, tty, mac, board, until}`) → claimed | missed; waiting → expired
(pasó `ttl_s` sin placa). Las terminadas quedan 10 min para que el long-poll las vea y después se borran. En
memoria: reiniciar el master vacía la cola (los holds vencen solos en los benches).

`tick()` corre después de cada scan del BenchCache (el poll del master).
"""
import asyncio
import itertools
import secrets
import sys
import time
from typing import Callable, Dict, List, Optional

from fastapi import Body, HTTPException, Request

from client import espbench_lib

HOLD_S = 300
TTL_DEFAULT_S = 3600
TTL_MAX_S = 24 * 3600
KEEP_DONE_S = 600
WAIT_MAX_S = 60


def parse_filter(text) -> list:
    """"chip:esp32-s3 conectividad:lte" (o cat=valor) → [(cat, valor)]. Vacío: cualquier placa libre."""
    if text is None:
        return []
    if not isinstance(text, str) or len(text) > 300:
        raise ValueError("filter tiene que ser texto: \"chip:esp32-s3 conectividad:lte\"")
    items = [t.replace(":", "=", 1) if "=" not in t else t for t in text.split()]
    try:
        return espbench_lib.parse_where(items)
    except espbench_lib.EspbenchError as e:
        raise ValueError(e.message.replace("--where", "filter"))


def free_boards(devices: List[dict], where: list) -> List[dict]:
    """Placas libres que cumplen, con el criterio de `espbench pick` (pick_order): monitoreando, sin lock, sin estado
    no-tocar/roto, con MAC, sin boot loop; las sin nota primero."""
    summaries = []
    for d in devices:
        if d.get("bench_online") is False or not d.get("tty_name"):
            continue
        s = espbench_lib.summarize_device(d)
        s.update(bench=d.get("bench"), bench_url=d.get("bench_url"), tty_name=d.get("tty_name"))
        summaries.append(s)
    return espbench_lib.pick_order(summaries, where)


class Queue:
    def __init__(self, cache, http, scheduler_auth: Optional[str] = None, now: Callable[[], float] = time.time,
                 hold_s: int = HOLD_S, log: Callable[[str], None] = lambda m: print(f"[queue] {m}", file=sys.stderr)):
        self.cache = cache
        self.http = http
        self.scheduler_auth = scheduler_auth
        self.now = now
        self.hold_s = hold_s
        self.log = log
        self.entries: Dict[str, dict] = {}
        self._seq = itertools.count(1)
        self._changed: Optional[asyncio.Event] = None          # se crea en el loop (long-poll)

    # ----- entradas -----

    def add(self, principal: str, filter_text: Optional[str] = None, ttl_s=None) -> dict:
        where = parse_filter(filter_text)
        ttl = int(TTL_DEFAULT_S if ttl_s in (None, "") else ttl_s)
        if not 1 <= ttl <= TTL_MAX_S:
            raise ValueError(f"ttl_s entre 1 y {TTL_MAX_S}")
        now = self.now()
        e = {"id": secrets.token_hex(8), "seq": next(self._seq), "principal": principal,
             "filter": " ".join(f"{c}:{v}" if v is not None else f"{c}:" for c, v in where),
             "where": where, "created": now, "expires": now + ttl, "state": "waiting", "hold": None}
        self.entries[e["id"]] = e
        self._notify()
        return e

    def view(self, e: dict) -> dict:
        out = {k: v for k, v in e.items() if k not in ("where", "seq")}
        if e["state"] == "waiting":
            out["position"] = 1 + sum(1 for x in self.entries.values()
                                      if x["state"] == "waiting" and x["seq"] < e["seq"])
        return out

    def listing(self) -> List[dict]:
        return [self.view(e) for e in sorted(self.entries.values(), key=lambda x: x["seq"])]

    async def cancel(self, eid: str) -> Optional[dict]:
        e = self.entries.pop(eid, None)
        if e is not None and e["state"] == "held":
            await self._drop_hold(e)
        self._notify()
        return e

    # ----- long-poll -----

    def _notify(self) -> None:
        if self._changed is not None:
            self._changed.set()

    async def wait(self, eid: str, timeout: float) -> Optional[dict]:
        """La entrada apenas deja de estar `waiting` (o a los `timeout` s, como esté)."""
        deadline = time.monotonic() + max(0.0, min(timeout, WAIT_MAX_S))
        while True:
            e = self.entries.get(eid)
            if e is None or e["state"] != "waiting":
                return e
            left = deadline - time.monotonic()
            if left <= 0:
                return e
            if self._changed is None:
                self._changed = asyncio.Event()
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=min(left, 2.0))
            except asyncio.TimeoutError:
                pass

    # ----- la vuelta del scheduler -----

    def _headers(self) -> dict:
        return {"Authorization": self.scheduler_auth} if self.scheduler_auth else {}

    async def _drop_hold(self, e: dict) -> None:
        h = e.get("hold") or {}
        try:
            await self.http.request("DELETE", f"{h['url']}/api/device/{h['tty']}/hold", headers=self._headers())
        except Exception as ex:        # vence solo en el bench
            self.log(f"no pude sacar el hold de {h.get('bench')}/{h.get('tty')}: {ex}")

    async def tick(self) -> None:
        now = self.now()
        devices = self.cache.devices()
        by_place = {(d.get("bench"), d.get("tty_name")): d for d in devices}
        changed = False
        for e in list(self.entries.values()):
            if e["state"] in ("claimed", "missed", "expired"):
                if now - e.get("done_at", now) > KEEP_DONE_S:
                    del self.entries[e["id"]]
                continue
            if e["state"] == "held":
                h = e["hold"]
                d = by_place.get((h["bench"], h["tty"])) or {}
                holder, kind = d.get("lock_user"), d.get("lock_kind")
                if holder and kind != "hold" and _claimed_by(e["principal"], holder):
                    e.update(state="claimed", done_at=now)
                    changed = True
                elif now > h["until"]:
                    e.update(state="missed", done_at=now)      # el hold vence solo: pasa al siguiente
                    changed = True
            elif now > e["expires"]:
                e.update(state="expired", done_at=now)
                changed = True
        taken = {(e["hold"]["bench"], e["hold"]["tty"]) for e in self.entries.values() if e["state"] == "held"}
        for e in sorted((x for x in self.entries.values() if x["state"] == "waiting"), key=lambda x: x["seq"]):
            for cand in free_boards(devices, e["where"]):
                place = (cand["bench"], cand["tty_name"])
                if place in taken:
                    continue
                if await self._hold(e, cand):
                    taken.add(place)
                    changed = True
                    break
        if changed:
            self._notify()

    async def _hold(self, e: dict, cand: dict) -> bool:
        url = cand["bench_url"]
        body = {"principal": e["principal"], "ttl_s": self.hold_s, "expect_mac": cand.get("mac"), "queue": e["id"]}
        try:
            r = await self.http.request("POST", f"{url}/api/device/{cand['tty_name']}/hold", json=body,
                                        headers=self._headers())
        except Exception as ex:
            self.log(f"hold en {cand['bench']}/{cand['tty_name']}: {ex}")
            return False
        if r.status_code != 200:
            self.log(f"hold en {cand['bench']}/{cand['tty_name']}: {r.status_code} {r.text[:200]}")
            return False
        e.update(state="held", hold={"bench": cand["bench"], "url": url, "tty": cand["tty_name"],
                                     "mac": cand.get("mac"), "board": cand.get("key"),
                                     "until": self.now() + self.hold_s})
        self.log(f"{e['principal']}: {cand['bench']}/{cand['tty_name']} retenida {self.hold_s} s")
        return True


def _claimed_by(principal: str, holder: str) -> bool:
    """¿La reserva la tomó el que esperaba (o su usuario, o un agente de su usuario: lo reclamó él)?"""
    return principal.split("/", 1)[0] == holder.split("/", 1)[0]


def install(app, queue: "Queue", who: Callable) -> None:
    """Las rutas /api/queue. `who(request)` → {user, agent?, role} del login del master o None."""

    def need_user(request: Request) -> dict:
        w = who(request)
        if w is None:
            raise HTTPException(status_code=401, detail={"error": "auth", "message":
                                "la cola necesita tu usuario (Authorization: Bearer <usuario>:<clave>)"})
        return w

    def principal_of(request: Request, w: dict) -> str:
        agent = (request.headers.get("x-espbench-agent") or "").strip()
        return f"{w['user']}/{agent}" if agent else w["user"]

    @app.post("/api/queue")
    async def queue_add(request: Request, body: dict = Body(default={})):
        w = need_user(request)
        if w["role"] not in ("user", "admin"):
            raise HTTPException(status_code=403, detail={"error": "forbidden", "message": f"rol {w['role']}"})
        try:
            e = queue.add(principal_of(request, w), body.get("filter"), body.get("ttl_s"))
        except (ValueError, TypeError) as ex:
            raise HTTPException(status_code=400, detail={"error": "bad_request", "message": str(ex)})
        await queue.tick()                    # si hay una libre ya, la retiene ahora
        return {"ok": True, "entry": queue.view(queue.entries.get(e["id"], e))}

    @app.get("/api/queue")
    async def queue_list():
        return {"entries": queue.listing(), "hold_s": queue.hold_s}

    @app.get("/api/queue/{eid}")
    async def queue_get(eid: str, wait: float = 0):
        e = await queue.wait(eid, wait) if wait else queue.entries.get(eid)
        if e is None:
            raise HTTPException(status_code=404, detail={"error": "not_found", "message": f"no hay entrada {eid}"})
        return {"ok": True, "entry": queue.view(e)}

    @app.delete("/api/queue/{eid}")
    async def queue_cancel(eid: str, request: Request):
        w = need_user(request)
        e = queue.entries.get(eid)
        if e is None:
            return {"ok": True, "message": "no estaba"}
        if w["role"] != "admin" and e["principal"].split("/", 1)[0] != w["user"]:
            raise HTTPException(status_code=403, detail={"error": "forbidden", "message":
                                f"la entrada es de {e['principal']}"})
        await queue.cancel(eid)
        return {"ok": True}
