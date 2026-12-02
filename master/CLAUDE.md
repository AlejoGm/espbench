# master/ — bench-master

Todos los benches de espbench en un solo lugar. Corre **local, en la máquina del dev** (no en un bench).
Un bench es cualquier host con el dashboard de espbench (`remote/server/api.py`, :8080): una Pi u otra máquina.

```bash
master/bench-master --open        # arma master/.venv la primera vez; http://localhost:8090
```

| Archivo | |
|---|---|
| `app.py` | FastAPI: `BenchCache` (estado de los benches, en memoria), API propia, proxy HTTP + WS, guard de Host/Origin |
| `__main__.py` | `python -m master`: `--host` (default 127.0.0.1), `--port` (8090), `--poll` (5 s), `--open`, `--users-file` (copia de users.json; default `~/.config/espbench-master-users.json` o `ESPBENCH_MASTER_USERS`), `--users-key-file` (clave de `benchmaster`, o `ESPBENCH_MASTER_KEY`) |
| `bench-master` | Launcher: crea/actualiza `.venv` desde `requirements.txt` y corre `python -m master` |
| `dashboard/index.html` | Una **fila por bench** (nombre, ubicación, placas, versión, salud en chips, WiFi y PIN; link al dashboard del bench y `⋯` Mantenimiento → Actualizar con un modal que dice qué placas en uso se reinician), **alertas** (cada una es un link al monitor de la placa en ese evento, `EB.eventHref`; "Ver todas (N)") con notificaciones del sistema, y la grilla de placas de todos los benches con el rango 24 h / 7 d. En el celular, las placas van primero. Reusa `espbench.js`, `ui.js`, `theme.js` y `style.css` de `remote/dashboard/` (montados en `/shared`). Cada card (`EB.boardCardHtml`) con la etiqueta de su bench y su ubicación aparte (no mezclada con el modelo y el tty), la nota y las propiedades (chips; click filtra `cat:valor`, la búsqueda también mira la nota y la ubicación). **Agrupar** (selector junto a las pestañas: sin agrupar, bench, ubicación, chip, conectividad, uso, estado; `EB.groupBoards`, se recuerda en `localStorage` `eb.group.master` y va en `?group=`; agrupando por bench la card no repite el bench). La búsqueda va en `?q=` (se lee al cargar y se escribe con `replaceState`): el monitor de un bench abierto por el proxy vuelve acá con la agrupación y la búsqueda (`EB.monitorNav`, por `document.referrer`), y sus chips llegan con `?q=cat:valor`; los chips se colorean con la unión de los catálogos de los benches (`EB.mergeCatalogs`). **Solo lectura a propósito**: nota y propiedades se editan en el dashboard de cada bench (también a través del proxy, `/bench/<n>/`), que tiene su token y su catálogo; el master solo las muestra, filtra y separa en la pestaña "No tocar / rotas" (estado `avoid`) |

## Corriendo en un bench

`sudo espbench-master enable` en un bench (la sensibox) lo deja como servicio para el equipo: `--host <IP de Tailscale>` y `--allow-host <nombre>,<nombre MagicDNS>` (`allowed_hosts` en `__main__.py`: localhost + el host + esos nombres; el guard sigue rechazando cualquier otro Host —p. ej. la IP de la red local— y los Origin ajenos). El propio bench se agrega por su IP de Tailscale (`meta/master-benches.json` + `ESPBENCH_BENCHES_CONFIG`: Tailscale no se lista a sí mismo); los demás aparecen por Tailscale si tienen `tag:bench`. Necesita la excepción de la ACL de `docs/security.md`. Ver `remote/infra/espbench-master`.

## Cómo funciona

- **Discovery**: `client/benches.py` (Tailscale + `~/.config/espbench-benches.json`), cada `--poll` segundos en un thread.
- **`BenchCache`**: por identidad del bench (MAC del host, `Bench.key`), no por nombre: renombrado o con otra IP sigue siendo el mismo. Un bench viejo sin `id` va por nombre, y si aparece con `id` en la misma URL lo reemplaza. Nombres repetidos entre máquinas distintas llevan el final de la MAC. Un bench que deja de contestar queda `online: false` con el **último snapshot** de sus devices y `last_seen`. Nada en disco: al reiniciar el master se pierde.
- **API**: `GET /api/benches` (con la `location` de cada bench: el objeto de `/api/version`), `GET /api/devices` (cada device con `bench`, `bench_url`, `bench_online`, `bench_location` = el `label`), `GET /api/resolve/{key}` (solo benches online; 404 / 409 si es ambiguo), `POST /api/rescan`, `GET /api/version`.
- **Proxy**: `/bench/<nombre>/<path>` → `http://<bench>:8080/<path>` (todos los métodos), `/bench/<nombre>/ws/<path>` → WebSocket del bench. Así el `device.html` del bench (log en vivo, consola, historial) anda a través del master. Requiere benches con el frontend de URLs relativas (≥ 0.13.0); los viejos se abren con el link directo `↗`.
- **Datos de cada bench**: el master solo pollea `/api/devices`; la página pide por el proxy, cada 30 s, `/api/bench/health`, `/api/activity`, `/api/update`, `/api/wifi` y `/api/properties` (catálogo; un bench viejo no lo tiene) de cada bench online. El WiFi del banco se **muestra** como un chip más en la fila del bench (`EB.wifiView`; sin dongle o bench viejo, nada) y se prende/apaga en el dashboard del bench.
- **Alertas**: panics, boot loops y flashes de las últimas 24 h (`recent` de `/api/activity`; los de una corrida de tests no están), corridas de `espbench test` con fallas (de `d.test`, 24 h), placas sin log y benches que no responden. Con el interruptor, notificación del sistema (Notification API, `localStorage` `eb.notify`) de lo que aparece **después** de abrir la página; nunca de un flash.
- **Update de un bench**: `⋯` de su fila → **Actualizar** (modal) → `POST /bench/<n>/api/update` por el proxy (ref vacía = último release). Muestra el PIN (📌) y el resultado del último update (`GET /bench/<n>/api/update`). El token del bench se guarda con la misma clave que usa `auth.js` del bench (`eb.apiToken:/bench/<n>/`).
- **Usuarios** (spec bench-v3 §7.4): `MasterUsers` (la copia de users.json, `PUT /api/users` con admin de esa copia —o del archivo que llega, si no hay— y solo `version` mayor; `GET /api/users` sin hashes; `GET /api/whoami`). `_MasterLogin`: si la copia está en `required` o algún bench lo está (`Bench.users` del `/api/version` de cada bench), la API propia pide un usuario de la copia (abiertos `/api/version` —con `login`—, `/api/whoami`, `/api/users`); sin copia, nadie entra. El proxy reenvía `Authorization`/`X-Espbench-Agent` y el `?ticket=` (y el Authorization) del WebSocket: cada bench valida solo. `BenchCache(authorization=...)` lee los benches como `benchmaster` (rol `archiver`). La página carga `shared/auth.js` (login, Bearer en cada `fetch`).
- **Guard** (`_OnlyFromThisPage`): el proxy da consola serie y resets de todos los benches sin auth. Se rechaza (403) un `Host` que no sea localhost (DNS rebinding) y cualquier escritura o WebSocket con `Origin` ajeno (CSRF). Con `--host 0.0.0.0` no hay chequeo de Host: cualquiera en la red llega a las consolas.

## Tests

`tests/test_master.py` necesita httpx y websockets; sin ellos se saltea. Con el venv del master:

```bash
master/.venv/bin/python -m pytest tests/
```

Cubre la cache (offline con snapshot), la API, el proxy contra un bench falso por ASGI y contra el `server.api` real (frontend con URLs relativas), el guard, y un punta a punta con bench y master reales en uvicorn.
