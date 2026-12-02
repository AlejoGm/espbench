"""
Log streamer: tail async del log de un dispositivo con broadcast a WebSockets.
Solo transmite: la info de firmware la publica el proceso del device
(SerialWatch → run/<tty>.json), que ve todo el serial y no solo lo que pasó con
una página abierta. Antes acá se parseaban CHIPID y app_init, y al arrancar el
api se leía el output.log entero de cada device (scan_all).

Qué archivo leer lo dice el proceso del device en run/<tty>.json (log_path):
el DeviceLog vive en devices/<mac>/ y cambia de archivo en cada sesión. Sin
estado runtime (o en tests con logs_base explícito) cae al esquema anterior,
logs/<tty>/output.log.
"""

import asyncio
import codecs
import os
import pathlib
import sys
from typing import Optional

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from server import paths, runstate


class LogStreamer:
    """
    Mantiene una tarea de tail por ttyUSBX y hace broadcast a todos los
    WebSocket suscritos a ese tty.
    """

    def __init__(self, logs_base: Optional[str] = None):
        self._explicit_base = logs_base is not None
        self._logs_base = pathlib.Path(logs_base) if logs_base else paths.logs_dir()
        # tty_name → set of websockets
        self._subscribers: dict[str, set] = {}
        # tty_name → asyncio.Task (tail loop)
        self._tasks: dict[str, asyncio.Task] = {}
        # tty_name → asyncio.Lock
        self._locks: dict[str, asyncio.Lock] = {}

    def _log_path(self, tty_name: str) -> pathlib.Path:
        if not self._explicit_base:
            state = runstate.read(tty_name)
            if state and state.get("log_path"):
                return pathlib.Path(state["log_path"])
        return self._logs_base / tty_name / "output.log"

    def _ensure_lock(self, tty_name: str) -> asyncio.Lock:
        if tty_name not in self._locks:
            self._locks[tty_name] = asyncio.Lock()
        return self._locks[tty_name]

    async def subscribe(self, tty_name: str, websocket) -> None:
        """
        Conecta un WebSocket al stream del tty dado.
        1. Envía el contenido actual del log.
        2. Arranca la tarea de tail si no existe.
        3. Queda registrado hasta que el WebSocket se desconecte.
        """
        await websocket.accept()

        lock = self._ensure_lock(tty_name)
        async with lock:
            if tty_name not in self._subscribers:
                self._subscribers[tty_name] = set()
            self._subscribers[tty_name].add(websocket)

        # Enviar contenido existente del log
        log_path = self._log_path(tty_name)
        if log_path.exists():
            with open(log_path, "r", errors="replace", newline='') as f:
                content = f.read()
            if content:
                try:
                    await websocket.send_text(content)
                except Exception:
                    pass

        # Arrancar la tarea de tail si no está corriendo
        if tty_name not in self._tasks or self._tasks[tty_name].done():
            task = asyncio.get_event_loop().create_task(
                self._tail_loop(tty_name)
            )
            self._tasks[tty_name] = task

        # Esperar hasta que el websocket se desconecte.
        # Usar receive() con timeout para detectar cierres silenciosos (zombie WS).
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(websocket.receive(), timeout=30.0)
                    if msg.get("type") == "websocket.disconnect":
                        break
                except asyncio.TimeoutError:
                    pass  # sigue vivo — continuar
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            await self.unsubscribe(tty_name, websocket)

    async def unsubscribe(self, tty_name: str, websocket) -> None:
        lock = self._ensure_lock(tty_name)
        async with lock:
            subs = self._subscribers.get(tty_name)
            if subs is not None:
                subs.discard(websocket)
                if not subs:
                    del self._subscribers[tty_name]
                    task = self._tasks.pop(tty_name, None)
                    if task is not None and not task.done():
                        task.cancel()

    async def _tail_loop(self, tty_name: str) -> None:
        """
        Tarea de background: lee el log file desde el final y hace broadcast
        de los nuevos bytes a todos los suscriptores del tty.

        El archivo cambia con cada sesión del device, con cada segmento de una
        sesión larga (DeviceLog lo cierra, lo renombra a output_<sesión>_<n>.log
        y abre otro output.log) y cuando una MAC resuelta tarde migra el log del
        provisorio al de la MAC. El fd del archivo que se venía leyendo queda
        abierto: al ver otro inode en la ruta, primero se manda lo que le quedaba
        (escrito entre el último poll y el cierre) y después el nuevo desde el
        principio. Así no se pierden ni se repiten líneas al cambiar de segmento.
        """
        f, position = _open_at_end(self._log_path(tty_name))
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        try:
            while True:
                try:
                    await asyncio.sleep(0.2)
                    log_path = self._log_path(tty_name)
                    inode = _inode(log_path)
                    if f is None:
                        if inode is None:
                            continue
                        # Archivo nuevo: leerlo desde el principio. Antes se salteaba
                        # hasta el final y se perdía el arranque de la sesión.
                        f, position = open(log_path, "rb"), 0
                        decoder.reset()
                    elif inode is not None and inode != os.fstat(f.fileno()).st_ino:
                        new_f = open(log_path, "rb")
                        f.seek(position)
                        rest = decoder.decode(f.read(), final=True)
                        f.close()
                        f, position = new_f, 0
                        decoder.reset()
                        if rest:
                            await self._broadcast(tty_name, rest)

                    size = os.fstat(f.fileno()).st_size
                    if size < position:                  # truncado: desde el principio
                        position = 0
                        decoder.reset()
                    if size == position:
                        continue

                    # Binario + posición por bytes leídos: si el archivo crece entre el
                    # stat() y el read(), lo leído de más no se vuelve a mandar.
                    f.seek(position)
                    data = f.read()
                    position += len(data)
                    new_content = decoder.decode(data)
                    if new_content:
                        await self._broadcast(tty_name, new_content)

                except asyncio.CancelledError:
                    return
                except Exception:
                    # No romper el loop por errores de lectura
                    await asyncio.sleep(0.5)
        finally:
            if f is not None:
                f.close()

    async def _broadcast(self, tty_name: str, text: str) -> None:
        lock = self._ensure_lock(tty_name)
        async with lock:
            subs = set(self._subscribers.get(tty_name, set()))

        dead = set()
        for ws in subs:
            try:
                await ws.send_text(text)
            except Exception:
                dead.add(ws)

        if dead:
            async with lock:
                existing = self._subscribers.get(tty_name, set())
                existing -= dead


def _inode(path: pathlib.Path):
    try:
        return path.stat().st_ino
    except OSError:
        return None


def _open_at_end(path: pathlib.Path):
    """(fd, tamaño) del log al arrancar el tail, o (None, 0) si todavía no existe."""
    try:
        f = open(path, "rb")
    except OSError:
        return None, 0
    return f, f.seek(0, os.SEEK_END)
