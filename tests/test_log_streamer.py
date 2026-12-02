"""
Tests para LogStreamer: tail async y broadcast WebSocket.
"""

import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "remote"))

from server.log_streamer import LogStreamer


# ---------------------------------------------------------------------------
# Mock WebSocket
# ---------------------------------------------------------------------------

class MockWebSocket:
    """Simula la interfaz mínima de un WebSocket de FastAPI."""

    def __init__(self):
        self.sent: list[str] = []
        self.accepted = False
        self._closed = False

    async def accept(self):
        self.accepted = True

    async def send_text(self, text: str):
        if self._closed:
            raise RuntimeError("WebSocket closed")
        self.sent.append(text)

    async def receive(self):
        """Simula un cliente real: bloquea sin mandar nada hasta que el test cancela la tarea."""
        await asyncio.Future()

    def close_ws(self):
        self._closed = True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_log_path(tmp_path: pathlib.Path, tty_name: str = "ttyUSB0") -> pathlib.Path:
    """Crea el directorio del dispositivo y devuelve la ruta del log."""
    dev_dir = tmp_path / tty_name
    dev_dir.mkdir(parents=True, exist_ok=True)
    return dev_dir / "output.log"


async def subscribe_and_cancel(streamer, tty, ws, cancel_after=0.05):
    """Suscribe el websocket y cancela después de cancel_after segundos."""
    task = asyncio.get_event_loop().create_task(streamer.subscribe(tty, ws))
    await asyncio.sleep(cancel_after)
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_subscribe_sends_existing_content(tmp_path):
    """Al suscribir, el cliente recibe el contenido completo del log existente."""
    log_path = make_log_path(tmp_path)
    log_path.write_text("boot log line 1\nboot log line 2\n")

    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    asyncio.run(subscribe_and_cancel(streamer, "ttyUSB0", ws, cancel_after=0.05))

    full_sent = "".join(ws.sent)
    assert "boot log line 1" in full_sent
    assert "boot log line 2" in full_sent


def test_subscribe_empty_file_sends_nothing(tmp_path):
    """Si el archivo existe pero está vacío, no se envía nada inicial."""
    log_path = make_log_path(tmp_path)
    log_path.write_text("")

    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    asyncio.run(subscribe_and_cancel(streamer, "ttyUSB0", ws, cancel_after=0.05))

    # No debe haber enviado nada (o solo strings vacíos)
    assert all(s == "" for s in ws.sent) or ws.sent == []


def test_subscribe_no_file_sends_nothing(tmp_path):
    """Si el archivo no existe al suscribir, no se envía nada inicial."""
    # No creamos el log file
    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    asyncio.run(subscribe_and_cancel(streamer, "ttyUSB0", ws, cancel_after=0.05))

    assert ws.sent == []


def test_streamer_only_streams_and_reads_no_log_at_startup(tmp_path):
    """El firmware lo publica el device (SerialWatch → run/<tty>.json): el
    streamer ya no parsea CHIPID/app_init ni lee el output.log entero de cada
    device al arrancar el api (scan_all). Solo transmite."""
    import inspect
    from server import api
    assert "registry" not in inspect.signature(LogStreamer).parameters
    assert not hasattr(LogStreamer, "scan_all") and not hasattr(LogStreamer, "_check_chipid")
    assert not [h for h in api.app.router.on_startup if "scan" in getattr(h, "__name__", "") or
                "streamer" in inspect.getsource(h)]
    log_path = make_log_path(tmp_path)
    log_path.write_text("CHIPID = 99887766\nI (313) app_init: Project name:     SFY1-56_1\n")
    ws = MockWebSocket()
    asyncio.run(subscribe_and_cancel(LogStreamer(logs_base=str(tmp_path)), "ttyUSB0", ws, cancel_after=0.05))
    assert "".join(ws.sent) == log_path.read_text()


def test_new_lines_streamed(tmp_path):
    """Líneas escritas al archivo después de suscribir llegan al WebSocket."""
    log_path = make_log_path(tmp_path)
    log_path.write_text("")  # archivo vacío al inicio

    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    async def run():
        task = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws))
        # Esperar a que la tarea arranque y lea la posición inicial
        await asyncio.sleep(0.1)
        # Escribir nueva línea
        with open(log_path, "a") as f:
            f.write("nueva linea de log\n")
        # Esperar a que el tail la detecte (polling cada 0.2s)
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())

    full_sent = "".join(ws.sent)
    assert "nueva linea de log" in full_sent


def test_disconnect_does_not_affect_other_subscriber(tmp_path):
    """La desconexión de un cliente no rompe a los otros suscriptores."""
    log_path = make_log_path(tmp_path)
    log_path.write_text("")

    ws1 = MockWebSocket()
    ws2 = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    async def run():
        task1 = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws1))
        task2 = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws2))

        await asyncio.sleep(0.15)

        # Cerrar ws1 (simula desconexión en el broadcast)
        ws1.close_ws()

        # Escribir algo: ws1 fallará silenciosamente, ws2 debe recibirlo
        with open(log_path, "a") as f:
            f.write("contenido para ws2\n")

        await asyncio.sleep(0.5)

        task1.cancel()
        task2.cancel()
        for t in [task1, task2]:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    asyncio.run(run())

    full_sent_ws2 = "".join(ws2.sent)
    assert "contenido para ws2" in full_sent_ws2


def test_follows_log_path_from_runstate(tmp_path, monkeypatch):
    """Sin logs_base explícito, el archivo lo dice run/<tty>.json (DeviceLog)."""
    monkeypatch.setenv("ESP_BASE", str(tmp_path))
    from server import runstate
    log = tmp_path / "devices" / "AABBCCDDEEFF" / "output.log"
    log.parent.mkdir(parents=True)
    log.write_text("boot del device\n")
    runstate.write("ttyUSB0", {"log_path": str(log)})

    ws = MockWebSocket()
    asyncio.run(subscribe_and_cancel(LogStreamer(), "ttyUSB0", ws, cancel_after=0.05))
    assert "boot del device" in "".join(ws.sent)


def test_rotation_streams_new_session_from_start(tmp_path):
    """Sesión nueva (archivo rotado): se manda desde el principio. Antes se
    salteaba hasta el final y se perdía el arranque."""
    log_path = make_log_path(tmp_path)
    log_path.write_text("sesion vieja con bastante texto\n" * 5)
    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    async def run():
        task = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws))
        await asyncio.sleep(0.1)
        log_path.rename(log_path.with_name("output_20261005_120000.log"))
        log_path.write_text("ARRANQUE sesion nueva\n")
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())
    assert "ARRANQUE sesion nueva" in "".join(ws.sent)


def test_no_duplicate_when_file_grows_during_read(tmp_path):
    log_path = make_log_path(tmp_path)
    log_path.write_text("")
    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    async def run():
        task = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws))
        await asyncio.sleep(0.1)
        for i in range(20):
            with open(log_path, "a") as f:
                f.write(f"linea {i:02d}\n")
            await asyncio.sleep(0.03)
        await asyncio.sleep(0.4)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    asyncio.run(run())
    text = "".join(ws.sent)
    for i in range(20):
        assert text.count(f"linea {i:02d}") == 1


def test_segment_rotation_neither_loses_nor_duplicates_lines(tmp_path):
    """DeviceLog parte la sesión (spec bench-v3 §6.2): escribe las últimas líneas del segmento, lo cierra, lo renombra
    y abre otro output.log, todo entre dos polls del tail. Lo que quedaba del viejo sale una vez, antes del nuevo.
    (Un segmento vive minutos u horas: acá cada uno dura más que un poll.)"""
    log_path = make_log_path(tmp_path)
    log_path.write_text("header seg 0\n")
    ws = MockWebSocket()
    streamer = LogStreamer(logs_base=str(tmp_path))

    async def run():
        task = asyncio.get_event_loop().create_task(streamer.subscribe("ttyUSB0", ws))
        await asyncio.sleep(0.1)
        n = 0
        for seg in range(1, 4):
            for _ in range(5):
                with open(log_path, "a") as f:
                    f.write(f"linea {n:03d}\n")
                n += 1
                await asyncio.sleep(0.08)                        # el tail (cada 0,2 s) ve cada segmento
            with open(log_path, "a") as f:                       # justo antes de cerrar, sin poll en el medio
                f.write(f"linea {n:03d}\n")
            n += 1
            log_path.rename(log_path.with_name(f"output_20261005_120000_1_{seg - 1}.log"))
            log_path.write_text(f"header seg {seg}\n")
        await asyncio.sleep(0.5)
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        return n

    n = asyncio.run(run())
    lines = "".join(ws.sent).splitlines()
    assert [l for l in lines if l.startswith("linea")] == [f"linea {i:03d}" for i in range(n)]
    assert [l for l in lines if l.startswith("header")] == [f"header seg {i}" for i in range(4)]
    # cada header antes de las líneas de su segmento
    assert lines.index("header seg 1") == lines.index("linea 005") + 1
