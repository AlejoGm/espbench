"""bench-master (master/app.py): cache de benches, API propia y proxy HTTP/WS.

Necesita httpx y websockets (master/requirements.txt); sin ellos se saltea.
Correr con el venv del master:  master/.venv/bin/python -m pytest tests/test_master.py
"""
import asyncio
import pathlib
import socket
import sys
import threading
import time

import pytest

httpx = pytest.importorskip("httpx")
pytest.importorskip("websockets")

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

import uvicorn  # noqa: E402
from fastapi import Body, FastAPI, Request, WebSocket  # noqa: E402
from fastapi.responses import PlainTextResponse, RedirectResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from client.benches import Bench  # noqa: E402
from master.app import BenchCache, create_app  # noqa: E402

DEV_A = {"tty_name": "esp-slot1", "port_tcp": 5001, "mac": "1C:C3:AB:01:61:D4", "sn": "SN1",
         "device_key": "medidor-a", "status": "RUNNING"}
DEV_B = {"tty_name": "ttyUSB0", "port_tcp": 5000, "mac": "AA:BB:CC:DD:EE:FF", "sn": "SN2",
         "device_key": "medidor-b", "status": "RUNNING"}


def bench(name, *devices, ok=True, url=None, error=None, id=None, location=None):
    return Bench(name=name, url=url or f"http://{name}:8080", address=name, port=8080, source="tailscale",
                 version="0.14.0", ok=ok, error=error, devices=list(devices), id=id, location=location)


class Clock:
    def __init__(self):
        self.t = "2026-10-06T10:00:00"

    def __call__(self):
        return self.t


def run(coro):
    return asyncio.run(coro)


# ---------- BenchCache ----------

def test_cache_exposes_the_bench_location_in_benches_and_devices():
    cache = BenchCache(scan=None, now=Clock())
    ba = {"label": "Buenos Aires, AR", "city": "Buenos Aires", "country": "AR", "source": "auto"}
    cache.update([bench("pi1", DEV_A, location=ba), bench("pi2", DEV_B)])
    s = {st.bench.name: st.summary() for st in cache.states()}
    assert (s["pi1"]["location"], s["pi2"]["location"]) == (ba, None)
    assert [(d["bench"], d["bench_location"]) for d in cache.devices()] == [("pi1", "Buenos Aires, AR"),
                                                                            ("pi2", None)]
    cache.update([bench("pi1", DEV_A, location={"label": "Lab Chile", "source": "manual"})])   # override en el bench
    assert cache.get("pi1").summary()["location"]["label"] == "Lab Chile"


def test_cache_keeps_offline_bench_with_last_snapshot():
    clock = Clock()
    cache = BenchCache(scan=None, now=clock)
    cache.update([bench("pi1", DEV_A), bench("pi2", DEV_B)])
    clock.t = "2026-10-06T10:05:00"
    cache.update([bench("pi1", DEV_A)])          # pi2 dejó de contestar

    s = {st.bench.name: st.summary() for st in cache.states()}
    assert s["pi1"]["online"] and s["pi1"]["last_seen"] == "2026-10-06T10:05:00"
    assert not s["pi2"]["online"] and s["pi2"]["last_seen"] == "2026-10-06T10:00:00"
    assert s["pi2"]["error"] == "no responde" and s["pi2"]["device_count"] == 1
    assert [st.bench.name for st in cache.states()] == ["pi1", "pi2"]   # online primero

    devs = cache.devices()
    assert [(d["device_key"], d["bench"], d["bench_online"]) for d in devs] == \
        [("medidor-a", "pi1", True), ("medidor-b", "pi2", False)]
    assert devs[0]["bench_url"] == "http://pi1:8080"

    cache.update([bench("pi1", DEV_A), bench("pi2", DEV_B)])   # vuelve
    assert cache.get("pi2").online and cache.get("pi2").error is None


def test_cache_bench_renamed_replaces_old_name():
    """sensipi03 pasa a llamarse dev (bench_name): misma URL, otro nombre. No tiene
    que quedar sensipi03 caído con sus placas viejas duplicadas."""
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("sensipi03", DEV_A, url="http://100.1.1.3:8080"), bench("pi2", DEV_B)])
    cache.update([bench("dev", DEV_A, url="http://100.1.1.3:8080"), bench("pi2", DEV_B)])
    assert [st.bench.name for st in cache.states()] == ["dev", "pi2"]
    assert [d["bench"] for d in cache.devices()] == ["dev", "pi2"]


def test_cache_same_host_renamed_and_seen_by_another_address():
    """Por MAC del host: renombrado y visto por otra URL (LAN → Tailscale) es el mismo bench."""
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("sensipi03", DEV_A, url="http://192.168.1.20:8080", id="dc:a6:32:00:00:01")])
    cache.update([bench("dev", DEV_A, url="http://100.1.1.3:8080", id="dc:a6:32:00:00:01")])
    assert [(st.bench.name, st.online) for st in cache.states()] == [("dev", True)]
    assert cache.get("dev") is not None and cache.get("sensipi03") is None


def test_cache_legacy_bench_upgraded_to_id():
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("sensipi03", DEV_A, url="http://100.1.1.3:8080")])                      # sin id
    cache.update([bench("sensipi03", DEV_A, url="http://100.1.1.3:8080", id="dc:a6:32:00:00:01")])
    assert len(cache.states()) == 1 and cache.states()[0].bench.id == "dc:a6:32:00:00:01"


def test_cache_two_hosts_same_name_get_distinct_names():
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("raspberrypi", DEV_A, url="http://10.0.0.1:8080", id="aa:00:00:00:00:01"),
                  bench("raspberrypi", DEV_B, url="http://10.0.0.2:8080", id="aa:00:00:00:00:02")])
    names = sorted(st.bench.name for st in cache.states())
    assert names == ["raspberrypi-0001", "raspberrypi-0002"]
    assert cache.get("raspberrypi-0002").bench.devices == [DEV_B]


def test_cache_devices_failure_keeps_previous_snapshot():
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("pi1", DEV_A)])
    cache.update([bench("pi1", ok=False, error="/api/devices: timeout")])
    st = cache.get("pi1")
    assert not st.online and st.error == "/api/devices: timeout" and st.bench.devices == [DEV_A]


def test_cache_first_seen_broken():
    cache = BenchCache(scan=None, now=Clock())
    cache.update([bench("pi1", ok=False, error="x")])
    assert cache.get("pi1").last_seen is None and not cache.get("pi1").online


def test_refresh_runs_scan():
    cache = BenchCache(scan=lambda: [bench("pi1", DEV_A)], now=Clock())
    run(cache.refresh())
    assert cache.get("pi1").online and cache.last_scan == "2026-10-06T10:00:00"


# ---------- API propia ----------

def master_client(cache, **kw):
    app = create_app(cache=cache, poll_s=0, **kw)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8090")


def _cache(*found):
    c = BenchCache(scan=lambda: list(found), now=Clock())
    c.update(list(found))
    return c


def test_api_benches_devices_version():
    async def go():
        async with master_client(_cache(bench("pi1", DEV_A), bench("pi2", DEV_B))) as c:
            bs = (await c.get("/api/benches")).json()
            ds = (await c.get("/api/devices")).json()
            v = (await c.get("/api/version")).json()
            rs = (await c.post("/api/rescan")).json()
        return bs, ds, v, rs
    bs, ds, v, rs = run(go())
    assert [b["name"] for b in bs["benches"]] == ["pi1", "pi2"] and bs["last_scan"]
    assert {d["bench"] for d in ds} == {"pi1", "pi2"}
    assert v["app"] == "bench-master"
    assert rs == {"ok": True, "last_scan": "2026-10-06T10:00:00", "benches": 2}


def test_api_resolve():
    cache = _cache(bench("pi1", DEV_A), bench("pi2", DEV_B))

    async def go():
        async with master_client(cache) as c:
            return [await c.get(u) for u in ("/api/resolve/medidor-b", "/api/resolve/aabbccddeeff",
                                             "/api/resolve/pi1/esp-slot1", "/api/resolve/nada")]
    ok, mac, slash, missing = run(go())
    assert ok.status_code == 200
    assert ok.json() == {"bench": "pi2", "url": "http://pi2:8080", "address": "pi2", "port_tcp": 5000,
                         "tty_name": "ttyUSB0", "device": DEV_B}
    assert mac.json()["bench"] == "pi2" and slash.json()["tty_name"] == "esp-slot1"
    assert missing.status_code == 404


def test_api_resolve_ambiguous_and_offline():
    cache = _cache(bench("pi1", DEV_A), bench("pi2", DEV_A))

    async def go():
        async with master_client(cache) as c:
            amb = await c.get("/api/resolve/medidor-a")
            cache.update([bench("pi1", DEV_A)])    # pi2 offline: ya no compite
            one = await c.get("/api/resolve/medidor-a")
            cache.update([])
            none = await c.get("/api/resolve/medidor-a")
            return amb, one, none
    amb, one, none = run(go())
    assert amb.status_code == 409 and amb.json()["detail"]["matches"] == ["pi1/esp-slot1", "pi2/esp-slot1"]
    assert one.json()["bench"] == "pi1"
    assert none.status_code == 404


def test_frontend_served_with_shared_assets():
    async def go():
        async with master_client(_cache()) as c:
            return (await c.get("/"), await c.get("/shared/espbench.js"), await c.get("/shared/style.css"),
                    await c.get("/shared/ui.js"))
    index, js, css, ui = run(go())
    assert ui.status_code == 200 and "EBUi" in ui.text and 'src="/shared/ui.js"' in index.text
    assert index.status_code == 200 and "bench-master" in index.text
    assert js.status_code == 200 and "summarize" in js.text and css.status_code == 200
    assert index.headers["cache-control"] == "no-cache"


# ---------- proxy HTTP (bench falso por ASGI) ----------

def fake_bench_app():
    app = FastAPI()

    @app.get("/api/version")
    async def version():
        return {"app": "espbench", "version": "0.14.0", "name": "pi1"}

    @app.post("/api/device/{tty}/send")
    async def send(tty: str, request: Request, body: dict = Body(...)):
        return {"tty": tty, "body": body, "q": request.url.query, "host": request.headers.get("host"),
                "x": request.headers.get("x-test")}

    @app.get("/api/device/{tty}/sessions/{name}")
    async def session(tty: str, name: str):
        return PlainTextResponse("log\n", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/old")
    async def old():
        return RedirectResponse("/new")

    @app.get("/boom")
    async def boom():
        return PlainTextResponse("nope", status_code=409)

    return app


def test_proxy_forwards_method_body_query_headers():
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_bench_app()))

    async def go():
        async with master_client(_cache(bench("pi1", DEV_A)), http=http) as c:
            send = await c.post("/bench/pi1/api/device/esp-slot1/send?x=1", json={"text": "help"},
                                headers={"X-Test": "ok"})
            dl = await c.get("/bench/pi1/api/device/esp-slot1/sessions/output.log")
            redir = await c.get("/bench/pi1/old")
            err = await c.get("/bench/pi1/boom")
            root = await c.get("/bench/pi1")
            unknown = await c.get("/bench/nope/api/version")
            return send, dl, redir, err, root, unknown
    send, dl, redir, err, root, unknown = run(go())
    assert send.status_code == 200
    assert send.json() == {"tty": "esp-slot1", "body": {"text": "help"}, "q": "x=1", "host": "pi1:8080", "x": "ok"}
    assert dl.text == "log\n" and "output.log" in dl.headers["content-disposition"]
    assert redir.status_code == 307 and redir.headers["location"] == "/bench/pi1/new"
    assert err.status_code == 409 and err.text == "nope"
    assert root.status_code == 307 and root.headers["location"] == "/bench/pi1/"
    assert unknown.status_code == 404


def test_proxy_bench_down_is_502():
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)
    http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    async def go():
        async with master_client(_cache(bench("pi1")), http=http) as c:
            return await c.get("/bench/pi1/api/devices")
    r = run(go())
    assert r.status_code == 502 and "pi1" in r.json()["detail"]


def test_proxy_serves_real_bench_frontend_with_relative_urls():
    """El dashboard de un bench usa URLs relativas: en la Pi van a su raíz y en la app del master, con el
    <base href="/bench/<n>/"> que pone el master, a la API de ese bench por el proxy (D13)."""
    from server import api as bench_api
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))

    async def go():
        async with master_client(_cache(bench("pi1")), http=http) as c:
            return (await http.get("http://pi1:8080/"), await c.get("/benches/pi1/esp-slot1"),
                    await c.get("/bench/pi1/espbench.js"), await c.get("/bench/pi1/api/version"))
    index, device, js, version = run(go())
    assert index.status_code == 200 and "getJson('api/devices')" in index.text and 'src="bench.js"' in index.text
    assert 'href="/' not in index.text
    assert '<base href="/bench/pi1/">' in device.text and device.text.count('href="/') == 1   # solo el <base>
    assert "EB.wsUrl(location, 'ws/device/'" in device.text
    assert js.status_code == 200
    assert version.json()["app"] == "espbench" and "props" in version.json()["features"]


def test_note_and_props_reach_the_master_and_the_bench_catalog_through_the_proxy():
    """Las placas llegan con note/props (el master no las filtra), el catálogo de cada bench
    se lee por el proxy (bench/<n>/api/properties) y el frontend del master los dibuja."""
    from server import api as bench_api
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))
    dev = {**DEV_A, "note": "dev ana", "note_by": "ana", "note_at": "2026-10-06T10:00:00-03:00",
           "props": {"chip": "esp32-s3", "estado": "no-tocar"}}

    async def go():
        async with master_client(_cache(bench("pi1", dev)), http=http) as c:
            return ((await c.get("/api/devices")).json(), (await c.get("/bench/pi1/api/properties")).json(),
                    (await c.get("/")).text, (await c.get("/app.js")).text)
    devices, props, master_index, app_js = run(go())
    assert devices[0]["note"] == "dev ana" and devices[0]["props"] == {"chip": "esp32-s3", "estado": "no-tocar"}
    assert [c["id"] for c in props["categories"]][:3] == ["estado", "uso", "chip"]
    # los chips los dibuja EB.boardCardHtml (espbench.js): agrupar con la unión de los catálogos, cada card con el
    # de su bench, y nota/propiedades se editan en su bench (EBMeta.forBench, por el proxy)
    assert 'src="/app.js"' in master_index and "EBApp.boardsView" in master_index
    assert "EB.mergeCatalogs" in app_js and "'api/properties'" in app_js and "catalog: ex.catalog" in app_js
    assert "EBMeta.forBench(benchUrl(name)" in app_js


def test_rejects_dns_rebinding_and_cross_site_writes():
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_bench_app()))

    async def go():
        async with master_client(_cache(bench("pi1")), http=http) as c:
            send = "/bench/pi1/api/device/esp-slot1/send"
            return {
                "rebind": await c.get("/api/devices", headers={"Host": "evil.example:8090"}),
                "csrf": await c.post(send, json={"text": "x"}, headers={"Origin": "https://evil.example"}),
                "same": await c.post(send, json={"text": "x"}, headers={"Origin": "http://localhost:8090"}),
                "no_origin": await c.post(send, json={"text": "x"}),
                "xs_get": await c.get("/api/version", headers={"Origin": "https://evil.example"}),
                "ipv6": await c.get("/api/version", headers={"Host": "[::1]:8090"}),
            }
    r = run(go())
    assert r["rebind"].status_code == 403 and r["csrf"].status_code == 403
    assert r["same"].status_code == 200 and r["no_origin"].status_code == 200
    assert r["xs_get"].status_code == 200 and r["ipv6"].status_code == 200


def test_allowed_hosts_none_skips_host_check():
    app = create_app(cache=_cache(), poll_s=0, allowed_hosts=None)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mi-mac.lan:8090") as c:
            return await c.get("/api/version"), await c.post("/api/rescan", headers={"Origin": "https://evil.example"})
    ok, csrf = run(go())
    assert ok.status_code == 200 and csrf.status_code == 403


# ---------- proxy WebSocket ----------

TC_HOST = {"testserver"}   # el TestClient de WebSocket siempre manda Host: testserver


class FakeUpstream:
    """Lado bench del WebSocket: manda `initial` y hace eco de lo que recibe."""

    def __init__(self, initial):
        self.initial = initial
        self.sent = []
        self.url = None

    async def __aenter__(self):
        self.q = asyncio.Queue()
        for m in self.initial:
            self.q.put_nowait(m)
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        m = await self.q.get()
        if m is None:
            raise StopAsyncIteration
        return m

    async def send(self, m):
        self.sent.append(m)
        await self.q.put("eco:" + m)


def test_ws_proxy_both_directions():
    up = FakeUpstream(["hola\n", b"\x00bin"])

    def connect(url, **kw):
        up.url = url
        up.kw = kw
        return up

    app = create_app(cache=_cache(bench("pi1", url="http://100.1.2.3:8080")), poll_s=0, ws_connect=connect, allowed_hosts=TC_HOST)
    with TestClient(app).websocket_connect("/bench/pi1/ws/device/esp-slot1") as ws:
        assert ws.receive_text() == "hola\n"
        assert ws.receive_bytes() == b"\x00bin"
        ws.send_text("ping")
        assert ws.receive_text() == "eco:ping"
    assert up.url == "ws://100.1.2.3:8080/ws/device/esp-slot1"
    assert up.sent == ["ping"]


def test_ws_proxy_rejects_cross_site_origin():
    up = FakeUpstream(["x"])
    app = create_app(cache=_cache(bench("pi1")), poll_s=0, ws_connect=lambda url, **kw: up, allowed_hosts=TC_HOST)
    with pytest.raises(Exception):
        with TestClient(app).websocket_connect(
                "/bench/pi1/ws/device/x", headers={"Origin": "https://evil.example"}) as ws:
            ws.receive_text()
    assert up.url is None


def test_ws_proxy_unknown_bench_closes():
    app = create_app(cache=_cache(), poll_s=0, allowed_hosts=TC_HOST)
    with pytest.raises(Exception):
        with TestClient(app).websocket_connect("/bench/nope/ws/device/x") as ws:
            ws.receive_text()


def test_ws_proxy_upstream_down_closes():
    def connect(url, **kw):
        raise OSError("refused")
    app = create_app(cache=_cache(bench("pi1")), poll_s=0, ws_connect=connect, allowed_hosts=TC_HOST)
    with TestClient(app).websocket_connect("/bench/pi1/ws/device/x") as ws:
        with pytest.raises(Exception):
            ws.receive_text()


# ---------- la UI la sirve el master (D13) y la app (D14) ----------

OLD_UI = "/* la UI vieja del bench */"


def stale_ui_bench_app():
    """Un bench con otra versión de la UI: si algo de esto llega al navegador, la UI salió del bench."""
    app = fake_bench_app()

    @app.get("/{name}.js")
    async def js(name: str):
        return PlainTextResponse(OLD_UI, media_type="application/javascript")

    @app.get("/{name}.css")
    async def css(name: str):
        return PlainTextResponse(OLD_UI, media_type="text/css")

    @app.get("/{name}.html")
    async def html(name: str):
        return PlainTextResponse(OLD_UI, media_type="text/html")

    @app.get("/favicon.ico")
    async def favicon():
        return PlainTextResponse("ico del bench")

    return app


def test_ui_files_come_from_the_master_even_if_the_bench_has_others():
    from master.app import SHARED_DIR
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=stale_ui_bench_app()))

    async def go():
        async with master_client(_cache(bench("pi1", DEV_A)), http=http) as c:
            return {f: await c.get(f"/bench/pi1/{f}") for f in ("espbench.js", "meta.js", "nav.js", "bench.js", "style.css")} | {
                "head": await c.head("/bench/pi1/espbench.js"),
                "monitor": await c.get("/benches/pi1/esp-slot1"),
                "bench": await c.get("/benches/pi1"),
            }
    r = run(go())
    for f in ("espbench.js", "meta.js", "nav.js", "bench.js", "style.css"):
        assert r[f].status_code == 200 and r[f].text == (SHARED_DIR / f).read_text(), f
        assert r[f].headers["cache-control"] == "no-cache"
    assert r["head"].status_code == 200
    assert r["monitor"].status_code == 200 and OLD_UI not in r["monitor"].text
    assert r["monitor"].text.startswith((SHARED_DIR / "device.html").read_text()[:15])
    assert '<base href="/bench/pi1/">' in r["monitor"].text and 'src="nav.js"' in r["monitor"].text
    assert '<base href="/bench/pi1/">' in r["bench"].text and "EBBench.mount" in r["bench"].text


def test_bench_home_and_monitor_by_the_old_url_go_to_the_app():
    """/bench/<n>/ y /bench/<n>/device.html (links viejos, `espbench open`, el Link del visor) llevan a la app,
    con la búsqueda y el evento."""
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=stale_ui_bench_app()))

    async def go():
        async with master_client(_cache(bench("pi1", DEV_A), bench("lab ba")), http=http) as c:
            return [await c.get(u) for u in (
                "/bench/pi1/", "/bench/pi1/?q=chip%3Aesp32&group=chip", "/bench/pi1/index.html",
                "/bench/pi1/device.html?tty=esp-slot1&at=s%3A12&ev=panic", "/bench/pi1/device.html",
                "/bench/lab%20ba/device.html?tty=tty%20x")]
    loc = [(x.status_code, x.headers.get("location")) for x in run(go())]
    assert loc == [(307, "/benches/pi1"), (307, "/benches/pi1?q=chip%3Aesp32&group=chip"), (307, "/benches/pi1"),
                   (307, "/benches/pi1/esp-slot1?at=s%3A12&ev=panic"), (307, "/benches/pi1?tab=placas"),
                   (307, "/benches/lab%20ba/tty%20x")]


def test_api_ws_and_files_off_the_list_still_go_to_the_bench():
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=stale_ui_bench_app()))

    async def go():
        async with master_client(_cache(bench("pi1", DEV_A)), http=http) as c:
            return {
                "api": await c.get("/bench/pi1/api/version"),
                "send": await c.post("/bench/pi1/api/device/esp-slot1/send", json={"text": "x"}),
                "ico": await c.get("/bench/pi1/favicon.ico"),
                "not_ours": await c.get("/bench/pi1/otra.js"),         # .js, pero no está en remote/dashboard/
                "dots": await c.get("/bench/pi1/a.b.js"),             # fuera del patrón de la lista
                "theme": await c.get("/bench/pi1/theme.js"),
            }
    r = run(go())
    assert r["api"].json()["name"] == "pi1"
    assert r["send"].json()["tty"] == "esp-slot1"
    assert r["ico"].text == "ico del bench"
    assert r["not_ours"].text == OLD_UI and r["dots"].text == OLD_UI
    assert r["theme"].text != OLD_UI

    # el WebSocket del vivo sigue yendo al bench
    up = FakeUpstream(["log\n"])
    connect = lambda url, **kw: setattr(up, "url", url) or up      # noqa: E731
    app = create_app(cache=_cache(bench("pi1", url="http://100.1.2.3:8080")), poll_s=0, ws_connect=connect, allowed_hosts=TC_HOST)
    with TestClient(app).websocket_connect("/bench/pi1/ws/device/esp-slot1") as ws:
        assert ws.receive_text() == "log\n"
    assert up.url == "ws://100.1.2.3:8080/ws/device/esp-slot1"


def test_app_pages_respond_and_their_assets_exist():
    """Las páginas de la app (D14) y todo lo que cargan: un <script>/<link> roto da 404 acá. Las de un bench
    resuelven lo relativo contra su <base>. Un bench que el master no conoce también tiene página (lo dice ella)."""
    import re
    from urllib.parse import urljoin
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=fake_bench_app()))
    pages = ["/", "/benches", "/benches/", "/benches/pi1", "/benches/pi1/", "/benches/pi1/esp-slot1", "/reservas",
             "/alertas", "/ajustes", "/perfil", "/benches/nadie", "/benches/lab%20ba/ttyUSB0"]

    async def go():
        async with master_client(_cache(bench("pi1", DEV_A)), http=http) as c:
            out = {}
            for p in pages:
                r = await c.get(p)
                base = re.search(r'<base href="([^"]+)">', r.text)
                assets = re.findall(r'<(?:script|link)[^>]+(?:src|href)="([^"]+)"', r.text)
                local = [urljoin(base.group(1) if base else p, a) for a in assets if not a.startswith("http")]
                out[p] = (r, base and base.group(1), {a: (await c.get(a)).status_code for a in local})
            return out
    out = run(go())
    for p, (r, base, assets) in out.items():
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", p
        assert "/shared/nav.js" in assets or "/bench/pi1/nav.js" in assets or base, p
        assert assets and all(code == 200 for code in assets.values()), (p, assets)
    assert out["/benches/pi1"][1] == "/bench/pi1/" and out["/benches/lab%20ba/ttyUSB0"][1] == "/bench/lab%20ba/"
    assert out["/reservas"][1] is None and "EB.reservationsByUser" in out["/reservas"][0].text
    assert "EBApp.alerts" in out["/alertas"][0].text and "Usuarios" in out["/ajustes"][0].text
    assert "EBApp.profileEditor" in out["/perfil"][0].text


def test_app_pages_keep_the_guard():
    async def go():
        async with master_client(_cache(bench("pi1"))) as c:
            return await c.get("/benches/pi1", headers={"Host": "evil.example:8090"}), \
                await c.get("/bench/pi1/espbench.js", headers={"Host": "evil.example:8090"})
    a, b = run(go())
    assert a.status_code == 403 and b.status_code == 403


# ---------- de punta a punta: bench y master reales en uvicorn ----------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "uvicorn no arrancó"
        time.sleep(0.05)
    return server


def test_end_to_end_real_servers():
    """Bench falso y master reales (uvicorn), discovery real (client.benches.scan por
    config), proxy HTTP con httpx y WS con websockets de verdad."""
    import websockets.sync.client as wsc
    from client import benches

    bench_app = fake_bench_app()

    @bench_app.get("/api/devices")
    async def devices():
        return [DEV_A]

    @bench_app.websocket("/ws/device/{tty}")
    async def log(ws: WebSocket, tty: str):
        await ws.accept()
        await ws.send_text(f"log de {tty}\n")
        await ws.send_text("eco:" + await ws.receive_text())
        await ws.close()

    bport, mport = _free_port(), _free_port()
    cfg = {"hosts": [f"127.0.0.1:{bport}"], "tailscale": False, "timeout_s": 2}
    bsrv = _serve(bench_app, bport)
    msrv = _serve(create_app(cache=BenchCache(scan=lambda: benches.scan(cfg)), poll_s=0.2), mport)
    try:
        base = f"http://127.0.0.1:{mport}"
        deadline = time.time() + 10
        while not httpx.get(base + "/api/benches").json()["benches"]:
            assert time.time() < deadline, "el master no encontró el bench"
            time.sleep(0.1)
        assert httpx.get(base + "/api/devices").json()[0]["bench"] == "pi1"
        assert httpx.get(base + "/api/resolve/medidor-a").json()["port_tcp"] == 5001
        assert httpx.get(base + "/bench/pi1/api/version").json()["name"] == "pi1"
        with wsc.connect(f"ws://127.0.0.1:{mport}/bench/pi1/ws/device/esp-slot1", open_timeout=5) as ws:
            assert ws.recv(timeout=5) == "log de esp-slot1\n"
            ws.send("hola")
            assert ws.recv(timeout=5) == "eco:hola"
    finally:
        msrv.should_exit = True
        bsrv.should_exit = True


# ---------- usuarios (spec bench-v3 §4.5 y §7.4) ----------

def _users_doc(mode="optional", **roles):
    """Las personas con su login de Tailscale (<nombre>@sensify.com) y las cuentas de sistema con clave. Devuelve
    (doc, {nombre: Bearer de la cuenta de sistema, o los headers de `tailscale serve` de la persona})."""
    from tests.tailnet import Tailnet, login_of
    u = Tailnet().users_doc(mode, **roles)
    who = {n: {"Authorization": b} for n, b in u.bearers.items()}
    who.update({n: _ts_serve(login_of(n)) for n in roles if n not in u.bearers})
    return u.doc, who


def _ts_serve(login):
    """Lo que agrega `tailscale serve` (el master lo cree solo del propio nodo: el cliente de ASGI es 127.0.0.1)."""
    return {"Tailscale-User-Login": login, "Tailscale-User-Name": login.split("@")[0]}


def _ts():
    """Tailscale del master en los tests: sin whois (nadie desde otra IP); los headers de serve desde 127.0.0.1."""
    from server import tsid
    return tsid.TailscaleIdentity(whois=lambda ip: None, self_ips=lambda: set())


def test_proxy_carries_the_user_to_the_real_bench(tmp_path):
    """Lo que el navegador manda llega al server.api real por el proxy: en mode required, sin nada el bench contesta
    401; una cuenta de sistema (su Bearer) lee y saca el ticket del WebSocket; una clave de persona no pasa, y el bench
    dice que es por Tailscale (por una persona habla el master, con On-Behalf: tests/test_master_people.py)."""
    from server import api as bench_api, paths, runstate
    doc, b = _users_doc("required", alejo="user", bm="archiver")
    paths.users_file().parent.mkdir(parents=True, exist_ok=True)
    paths.users_file().write_text(__import__("json").dumps(doc))
    runstate.write("ttyUSB0", {"mac": "AA:BB:CC:DD:EE:FF", "state": "monitoring"})
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=bench_api.app))

    async def go():
        async with master_client(_cache(bench("pi1")), http=http) as c:
            anon = await c.get("/bench/pi1/api/devices")
            ok = await c.get("/bench/pi1/api/devices", headers=b["bm"])
            person = await c.get("/bench/pi1/api/devices", headers={"Authorization": "Bearer alejo:la-de-antes"})
            ticket = await c.post("/bench/pi1/api/ws-ticket", headers=b["bm"])
            return anon, ok, person, ticket
    anon, ok, person, ticket = run(go())
    assert anon.status_code == 401 and ok.status_code == 200
    assert person.status_code == 401 and "Tailscale" in person.json()["detail"]["message"]
    assert ticket.json()["ticket"]


def test_ws_proxy_passes_ticket_and_authorization():
    up = FakeUpstream([])

    def connect(url, **kw):
        up.url, up.kw = url, kw
        return up

    app = create_app(cache=_cache(bench("pi1", url="http://100.1.2.3:8080")), poll_s=0, ws_connect=connect,
                     allowed_hosts=TC_HOST)
    with TestClient(app).websocket_connect("/bench/pi1/ws/device/esp-slot1?ticket=abc",
                                           headers={"Authorization": "Bearer alejo:k"}) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "eco:ping"
    assert up.url == "ws://100.1.2.3:8080/ws/device/esp-slot1?ticket=abc"
    assert up.kw["additional_headers"] == {"Authorization": "Bearer alejo:k"}


def test_master_login_when_a_bench_is_required(tmp_path):
    """Si algún bench está en required, la API propia del master pide un usuario de su users.json (la persona por
    Tailscale, o una cuenta de sistema con su clave); sin users.json en el master, nadie entra (falla cerrado).
    /api/version sigue abierto y lo dice."""
    doc, b = _users_doc(alejo="admin", bm="archiver")
    req = bench("pi1", DEV_A)
    req.users = {"mode": "required", "version": 3}
    users_file = tmp_path / "master-users.json"

    async def go():
        async with master_client(_cache(req), users_file=users_file, tailscale=_ts()) as c:
            v = (await c.get("/api/version")).json()
            no_file = await c.get("/api/devices", headers=b["alejo"])
            boot = await c.put("/api/users", json=doc, headers=b["alejo"])
            anon = await c.get("/api/devices")
            ok = await c.get("/api/devices", headers=b["bm"])
            bad = await c.get("/api/benches", headers={"Authorization": "Bearer alejo:mal"})
            who = (await c.get("/api/whoami", headers=b["alejo"])).json()
            stale = await c.put("/api/users", json=doc, headers=b["alejo"])
            return v, no_file, boot, anon, ok, bad, who, stale
    v, no_file, boot, anon, ok, bad, who, stale = run(go())
    assert v["login"] is True and v["users"] is None
    assert no_file.status_code == 401 and "users.json" in no_file.json()["detail"]["message"]
    assert boot.status_code == 200 and users_file.exists()
    assert anon.status_code == 401 and ok.status_code == 200 and bad.status_code == 401
    assert (who["principal"], who["role"], who["via"]) == ("alejo", "admin", "tailscale")
    assert stale.status_code == 409


def test_master_open_while_no_bench_requires_login(tmp_path):
    async def go():
        async with master_client(_cache(bench("pi1", DEV_A)), users_file=tmp_path / "u.json") as c:
            return await c.get("/api/devices"), (await c.get("/api/version")).json()
    devs, v = run(go())
    assert devs.status_code == 200 and v["login"] is False


def test_master_put_users_needs_admin(tmp_path):
    doc, b = _users_doc(alejo="admin", facu="user")
    users_file = tmp_path / "u.json"
    users_file.write_text(__import__("json").dumps(doc))
    import common
    newer, _ = common.users_change(doc, "add", "nuevo", tailscale=["nuevo@sensify.com"])

    async def go():
        async with master_client(_cache(), users_file=users_file, tailscale=_ts()) as c:
            return (await c.put("/api/users", json=newer, headers=b["facu"]),
                    await c.put("/api/users", json=newer, headers=b["alejo"]),
                    await c.get("/api/users", headers=b["facu"]))
    no, yes, listed = run(go())
    assert no.status_code == 403 and yes.status_code == 200
    assert set(listed.json()["users"]) == {"alejo", "facu", "nuevo"} and "key_sha256" not in listed.text


def test_bench_cache_reads_benches_as_benchmaster(tmp_path, monkeypatch):
    """El BenchCache por defecto (benches.scan con la config del discovery) manda el Bearer de benchmaster
    (rol archiver) a cada bench: uno en required no da /api/devices sin él."""
    import json as _json
    import client.benches as cb
    from master.__main__ import bench_authorization
    cfg = tmp_path / "benches.json"
    cfg.write_text(_json.dumps({"hosts": ["pi1:8080"], "tailscale": False}))
    monkeypatch.setenv("ESPBENCH_BENCHES_CONFIG", str(cfg))
    seen = []

    def get_json(url, timeout, headers=None):
        seen.append((url, (headers or {}).get("Authorization")))
        if url.endswith("/api/version"):
            return {"app": "espbench", "version": "1", "name": "pi1", "users": {"mode": "required", "version": 1}}
        return [DEV_A]
    monkeypatch.setattr(cb, "http_get_json", get_json)
    cache = BenchCache(authorization=bench_authorization(env={"ESPBENCH_MASTER_KEY": "k3y"}), now=Clock())
    run(cache.refresh())
    assert ("http://pi1:8080/api/devices", "Bearer benchmaster:k3y") in seen
    assert cache.get("pi1").bench.users == {"mode": "required", "version": 1}
    assert bench_authorization(env={}) is None
    assert bench_authorization(env={"ESPBENCH_MASTER_KEY": "otro:k"}) == "Bearer otro:k"
    key_file = tmp_path / "master.key"
    key_file.write_text("k3y\n")
    assert bench_authorization(key_file, env={}) == "Bearer benchmaster:k3y"


def test_pages_ui_files_and_redirects_open_with_login_required(tmp_path):
    """Con un bench en required, la app (páginas, .js/.css de la UI y las redirecciones de las URLs viejas) sigue
    abierta: el login está en esas páginas (auth.js). Solo la API propia pide usuario."""
    req = bench("pi1", DEV_A)
    req.users = {"mode": "required", "version": 1}
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=stale_ui_bench_app()))

    async def go():
        async with master_client(_cache(req), http=http, users_file=tmp_path / "u.json") as c:
            return {u: await c.get(u) for u in ("/", "/benches/pi1", "/benches/pi1/esp-slot1", "/ajustes",
                                                 "/bench/pi1/espbench.js", "/bench/pi1/auth.js", "/shared/auth.js",
                                                 "/bench/pi1/", "/api/devices", "/api/version")}
    r = run(go())
    for u in ("/", "/benches/pi1", "/benches/pi1/esp-slot1", "/ajustes", "/bench/pi1/espbench.js",
              "/bench/pi1/auth.js", "/shared/auth.js"):
        assert r[u].status_code == 200, u
    assert r["/bench/pi1/"].status_code == 307
    assert r["/api/devices"].status_code == 401 and r["/api/version"].json()["login"] is True
    assert "data-eb-user" in r["/shared/auth.js"].text
