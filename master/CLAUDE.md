# master/ — bench-master

Todos los benches de espbench en un solo lugar. Corre **local, en la máquina del dev** (no en un bench).
Un bench es cualquier host con el dashboard de espbench (`remote/server/api.py`, :8080): una Pi u otra máquina.

```bash
master/bench-master --open        # arma master/.venv la primera vez; http://localhost:8090
```

| Archivo | |
|---|---|
| `app.py` | FastAPI: `BenchCache` (estado de los benches, en memoria), API propia, las páginas de la app (D14) y los .js/.css de la UI de los benches (D13), proxy HTTP + WS (solo datos), guard de Host/Origin |
| `__main__.py` | `python -m master`: `--host` (default 127.0.0.1), `--port` (8090), `--poll` (5 s), `--open`, `--archive-dir` (`/opt/esp/archive`; si no se puede escribir, sin archivo), `--archive-days` (180), `--archive-auth-file` (o `ESPBENCH_ARCHIVE_AUTH`), `--no-archive` |
| `archive.py` | El archivo (spec bench-v3 §6.6, §6.7, §7.1): hilo `Archiver` (pull de manifest/file/tail de cada bench, sha256, ack, cuándo pide, pausa, backoff, retención, `state.json`), `ArchiveReader` (historial de un bench offline con la forma del bench, `ArchiveBoardLog` sobre `logrange`), `install()` (`GET /api/archive/status`, `GET /api/board/{key}/history`, `app.state.archive_read` para el proxy) |
| `bench-master` | Launcher: crea/actualiza `.venv` desde `requirements.txt` y corre `python -m master` |
| `dashboard/index.html` | **Placas** (`/`, inicio; dashboard v3 de spec bench-v3 §7.2): `EBApp.boardsView` con la franja de **KPIs** que filtran (en línea / total, libres, reservadas, con problemas, no tocar, benches caídos; `?kpi=`), la **matriz de disponibilidad** chip × conectividad (libres/total por celda, verde / ámbar / rojo; una placa multi cuenta en cada celda; click filtra, `?cell=chip\|conectividad`, con un chip para sacarlo), la búsqueda y las vistas **Cards / Tabla / Calor** (`?view=`, `eb.view`; ver `remote/dashboard/CLAUDE.md`). Una tira con la última alerta → Alertas. **Modo TV** (`/?tv=1`, botón TV): KPIs + mapa de calor en grande, sin menú ni interacción |
| `dashboard/benches.html` | **Benches** (`/benches`): una fila por bench (ubicación, placas, versión, salud en chips, WiFi y PIN); click → su página; links a sus placas, a Mantenimiento y al dashboard de respaldo de la Pi (`↗`) |
| `dashboard/bench.html` | **Un bench** (`/benches/<n>`, con `<base href="/bench/<n>/">`): la cabecera de `bench.js` (la misma de la Pi: ubicación, salud, WiFi, Mantenimiento) y pestañas (`?tab=`) **Resumen** (estado, versión, update, dirección, token, `features`; cuántas placas en línea / libres / reservadas / con problemas), **Placas** (la grilla solo de este bench), **WiFi** (el menú del WiFi del banco como panel), **Propiedades** (el catálogo: agregar valores, borrar los que no se usan) y **Mantenimiento** (actualizar y liberar espacio con los modales de `bench.js`). Un bench que no responde o que el master no conoce: un aviso arriba |
| `dashboard/reservas.html` | **Reservas** (`/reservas`): reservas y locks del flash de todos los benches por usuario, con su muñequito y sus agentes anidados (`EB.reservationsByUser`); Liberar (con el par recordado o un modal que lo pide) y Forzar (si el bench tiene token). Las sesiones con lease las suma F2 |
| `dashboard/alertas.html` | **Alertas** (`/alertas`): todas (`EB.masterAlerts`), filtrables por tipo (`?type=`), cada una con link al monitor en el evento; el interruptor de notificaciones |
| `dashboard/ajustes.html` | **Ajustes** (`/ajustes`): notificaciones, tema (claro, oscuro, sistema), lo guardado en el navegador para escribir (par de reserva, token de cada bench; "Olvidar"). Usuarios: lugar reservado para F1 |
| `dashboard/app.js` | `EBApp`: datos (`/api/benches` y `/api/devices` cada 5 s; de cada bench online por el proxy cada 30 s: `api/version` —`features`—, salud, actividad, update, WiFi, catálogo, sin pedir lo que el bench no soporta), la grilla de placas con edición (`boardsView`), alertas y notificaciones, escrituras a un bench (`benchFetch`/`benchSend`, `metaFor`), el badge de alertas del menú |
| `dashboard/app.css` | Piezas propias de las páginas del master (filas, pestañas del bench, catálogo, reservas, ajustes). Lo común está en `/shared/style.css` |

## Corriendo en un bench

`sudo espbench-master enable` en un bench (la sensibox) lo deja como servicio para el equipo: `--host <IP de Tailscale>` y `--allow-host <nombre>,<nombre MagicDNS>` (`allowed_hosts` en `__main__.py`: localhost + el host + esos nombres; el guard sigue rechazando cualquier otro Host —p. ej. la IP de la red local— y los Origin ajenos). El propio bench se agrega por su IP de Tailscale (`meta/master-benches.json` + `ESPBENCH_BENCHES_CONFIG`: Tailscale no se lista a sí mismo); los demás aparecen por Tailscale si tienen `tag:bench`. Necesita la excepción de la ACL de `docs/security.md`. Ver `remote/infra/espbench-master`.

## Cómo funciona

- **Discovery**: `client/benches.py` (Tailscale + `~/.config/espbench-benches.json`), cada `--poll` segundos en un thread.
- **`BenchCache`**: por identidad del bench (MAC del host, `Bench.key`), no por nombre: renombrado o con otra IP sigue siendo el mismo. Un bench viejo sin `id` va por nombre, y si aparece con `id` en la misma URL lo reemplaza. Nombres repetidos entre máquinas distintas llevan el final de la MAC. Un bench que deja de contestar queda `online: false` con el **último snapshot** de sus devices y `last_seen`. Nada en disco: al reiniciar el master se pierde.
- **API**: `GET /api/benches` (con la `location` de cada bench: el objeto de `/api/version`), `GET /api/devices` (cada device con `bench`, `bench_url`, `bench_online`, `bench_location` = el `label`), `GET /api/resolve/{key}` (solo benches online; 404 / 409 si es ambiguo), `POST /api/rescan`, `GET /api/version`.
- **La app (D14)**: el master es una sola app con menú lateral (`remote/dashboard/nav.js`: Placas, Benches, Reservas, Alertas, Ajustes; en el celular, una barra abajo). Rutas: `/`, `/benches`, `/benches/<n>`, `/benches/<n>/<tty>` (el monitor, el `device.html` de `remote/dashboard/` con migas `Benches › <bench> › <placa>` y "Volver" a la página de la que se vino), `/reservas`, `/alertas`, `/ajustes`. Las páginas del master referencian todo con rutas absolutas (`/shared/...`, `/app.js`, `/api/...`); las de un bench (`/benches/<n>` y el monitor) llevan `<base href="/bench/<n>/">` (lo agrega `app._page`), así lo relativo va al bench. Sin build: HTML + JS.
- **La UI la sirve el master (D13)**: `/bench/<n>/<archivo>.js|.css` sale de `remote/dashboard/` de este clone (lista blanca `_UI_FILE`, solo si el archivo existe), aunque el bench tenga otra versión. `/bench/<n>/`, `index.html` y `device.html?tty=` redirigen a la app (con la búsqueda y el evento: `espbench open` y los links viejos siguen andando). El resto va al proxy.
- **Proxy**: `/bench/<nombre>/<path>` → `http://<bench>:8080/<path>` (todos los métodos), `/bench/<nombre>/ws/<path>` → WebSocket del bench. Solo datos: `api/`, `ws/` y lo que no esté en la lista blanca.
- **Features**: `/api/version` de cada bench trae `features`; la UI pide y muestra solo lo que el bench soporta (`EB.hasFeature`). Un bench sin `features` (anterior) se trata como antes: se pide y lo que da error queda sin dato.
- **Datos de cada bench**: el master solo pollea `/api/devices`; las páginas piden por el proxy, cada 30 s, `api/version`, `/api/bench/health`, `/api/activity`, `/api/update`, `/api/wifi` y `/api/properties` (catálogo) de cada bench online.
- **Escrituras**: nota, propiedades, nombre y ACK desde las cards (Placas y la pestaña Placas de un bench), con el catálogo del bench de esa placa (`EBMeta.forBench('/bench/<n>/')`); reservar, liberar y forzar desde el monitor y Reservas; WiFi, ubicación, catálogo, update y limpieza desde la página del bench. Todo por `EBAuth.fetch` por el proxy. Antes de F1, con el token de la API de cada bench (`eb.apiToken:/bench/<n>/`, la clave de `auth.js`; en una página que no es de un bench, `EBApp.benchFetch` lo manda y, si `auth.js` pidió uno con la clave de la página, lo pasa a la del bench). Con F1, `EBAuth.fetch` manda el usuario y esto se enchufa solo. Después de editar, las placas de ese bench se releen por el proxy (no se espera al poll del master).
- **Alertas**: panics, boot loops y flashes del rango (`recent` de `/api/activity`; los de una corrida de tests no están), corridas de `espbench test` con fallas (de `d.test`, 24 h), placas sin log y benches que no responden (`EB.masterAlerts`). El número de alertas (sin flashes) va en el menú. Con el interruptor (Alertas o Ajustes), notificación del sistema (Notification API, `localStorage` `eb.notify`) de lo que aparece **después** de abrir una página del master (desde que llegó la actividad de los benches); nunca de un flash.
- **Archivo** (`archive.py`, ARCHITECTURE §12): `create_app(archiver=, archive_dir=)`. El `Archiver` arranca con la app; `archive.install()` agrega sus rutas antes de los estáticos, y el proxy, con el bench offline en el cache o si el pedido falla, contesta las lecturas de historial desde el archivo (`X-Espbench-Source: archive`). Todo lo del archivo está en `archive.py`: en `app.py` hay cuatro enganches cortos.
- **Guard** (`_OnlyFromThisPage`): el proxy da consola serie y resets de todos los benches sin auth. Se rechaza (403) un `Host` que no sea localhost (DNS rebinding) y cualquier escritura o WebSocket con `Origin` ajeno (CSRF). Con `--host 0.0.0.0` no hay chequeo de Host: cualquiera en la red llega a las consolas.

## Tests

`tests/test_master.py` necesita httpx y websockets; sin ellos se saltea. Con el venv del master:

```bash
master/.venv/bin/python -m pytest tests/
```

Cubre la cache (offline con snapshot), la API, el proxy contra un bench falso por ASGI y contra el `server.api` real (frontend con URLs relativas), la UI servida por el master (D13: los .js/.css salen del master aunque el bench tenga otros, los HTML viejos redirigen a la app, `api/`/`ws/` y lo que no está en la lista siguen al bench), las páginas de la app y que todo lo que cargan exista, el guard, y un punta a punta con bench y master reales en uvicorn. El archivo: `tests/test_master_archive.py` (contra benchsim por uvicorn). La lógica sin DOM de la app: `tests/js/test_nav.js` (`nav.js`) y `tests/js/test_app.js` (`espbench.js`).
