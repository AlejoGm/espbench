# remote/server/

Código Python que corre en la Pi. Hay dos tipos de proceso: **uno por device** (`remote_esp32.py`, en tmux) y **uno de dashboard** (`api.py`, systemd). Se comunican solo por disco (`run/<tty>.json`, `devices.json`, logs). Arquitectura: [../../docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md).

## Archivos

| Archivo | Proceso | Qué hace |
|---|---|---|
| `remote_esp32.py` | device | Entrypoint: arma `DeviceManager`, identifica por MAC, levanta monitor + control server + fallback de MAC por serial + watcher del tty |
| `device.py` | device | `TtyPort` / `Device` (FSM) / `DeviceManager` (`on_keys`: un Ctrl-T Ctrl-R/P al monitor pone en cero los contadores de `SerialWatch`) |
| `serial_watch.py` | device | `SerialWatch.on_line`: detecta resets, panics, boot loop (5 boots en 60 s; en el loop los panics van en el `end`) y versión de firmware en las líneas que le pasa `DeviceLog` → `health`/`fw` en `run/<tty>.json` y eventos |
| `device_log.py` | device | `DeviceLog`: único escritor del log del device (`devices/<mac>/output.log`): líneas con prefijo de hora y origen, sesión, cursores en bytes, eventos con el cursor exacto. Parte la sesión en segmentos por día o 50 MB (`segment_bytes`): el cerrado queda `output_<sesión>_<n>.log`, header repetido con `segmento <n>` |
| `events.py` | ambos | `events.jsonl` por placa (append atómico entre procesos, lectura, migración de sesión), cursores `c:<sesión>:<offset>` / `c:<sesión>:<segmento>:<offset>` (`parse_cursor` → `(sesión, segmento, offset)`), header de un archivo de log (`read_log_id` → `(sesión, segmento)`), `record()` para el api |
| `monitor.py` | device | `EspMonitor`: `esp_idf_monitor` en un PTY; serial → stdout + `DeviceLog`; teclado → `input_sink` (`DeviceManager.on_keys`) → monitor; Ctrl-C / Ctrl-E |
| `protocol.py` | device | Servidor TCP de flasheo, partido en fases (`flash_auth`: `user`/`key`/`agent` del header o token + par; `LockStore`, `receive_artifact`, `run_flash`...). Al terminar, `purge_binaries`: del job quedan `job.log`, `result.json` y `firmware.elf` (D8) |
| `erase.py` | device | Modo Erase Region (Ctrl-E) |
| `partition_table.py` | device | Parseo de la tabla de particiones que imprime el bootloader |
| `flash.py` | device | esptool: buscarlo, armar comandos, correrlos (`run_cmd`), leer MAC |
| `logrange.py` | dashboard | Rangos del log de una placa para `/api/board/{key}/log` y `/events`: anchors, `until`, `around`, filtros, truncado. Una sesión es la cadena de sus segmentos presentes (`_Session`/`_Chain`, offsets virtuales; cursores de salida con su segmento). Solo lee disco; `events.jsonl` una vez por pedido y de atrás para adelante |
| `api.py` | dashboard | FastAPI: REST + WebSocket + estáticos. Antes `dashboard.py` |
| `device_registry.py` | dashboard (+ device) | `DeviceRegistry` (vista de lectura de los devices), `DevicesFile` (`devices.json`, con `flock`; `set_meta`: nota y propiedades) |
| `board_meta.py` | dashboard | Nota y propiedades por placa: categorías fijas (`CATEGORIES`, editar acá), valores por bench (`meta/properties.json`: `meta/` es escribible por el api, `/opt/esp` no), validación con el más parecido |
| `history.py` | dashboard | Historial por device: jobs (`result.json`, `job.log`) y sesiones de log rotadas (con `session` y `segment` del header, agrupadas); valida nombres que llegan por URL; un `output_<sesión>_<n>.log` que todavía es el último se encuentra por el header |
| `log_streamer.py` | dashboard | Tail del log de cada device → WebSocket (solo transmite: el firmware lo publica `SerialWatch`). Al rotar (sesión o segmento) vacía el fd viejo antes de pasar al nuevo |
| `archive.py` | dashboard | Archivo para bench-master (`/api/archive/{manifest,file,tail,ack}`, un `APIRouter` que `api.py` incluye): índice con seq y sha256 calculados una vez (`meta/archive_index.json`), lista blanca de paths, tail por offset con `rotated`, acks (`meta/archive_acked.json`) que lanzan `cleanup.py --archive` como root (`runner`). Autorización en `_authorize` (hoy `api_token`; con F1, rol `archiver`). Autorización (`_authorize`): rol `archiver` o `admin` (`auth.allowed(..., "archive")`), el `api_token` como admin heredado; sin users.json, el `api_token` como siempre (sin token, abierto) |
| `auth.py` | ambos | Quién es cada pedido y qué puede (spec bench-v3 §4): `identify` (Bearer `usuario:clave` + `X-Espbench-Agent` → principal `usuario/agente`; el `api_token` = admin heredado), `require(source, need)` / `require_http` (rol y `mode` por `need`: read, write, meta, admin, users_read, users, archive — el helper para cualquier router), `WsTickets` (tickets de un uso del WebSocket). Token opcional `/opt/esp/api_token`: token del flash si no hay `--token` |
| `users.py` | ambos | `meta/users.json`: carga validada (se relee si cambia; roto = falla cerrado), `verify` en tiempo constante, `replace` (solo `version` mayor), `change` (alta/reset/baja/rol/modo, con flock); `python -m server.users ...` (lo llama `espbench-admin users`). El formato vive en `common.py` (lo comparte el CLI) |
| `locks.py` | ambos | `locks/<tty>`: `user:token[:expires[:mac]]` (lock del flash / reserva; `:` y `%` del par escapados; con usuario, `principal:~auth`); `relation()` = reglas de dueño (SELF/OWNER/AGENT pueden, SIBLING no, `MINE`); vencido = inexistente: **se ignora, no se borra al leerlo**; `python3 -m server.locks unlock <tty>` (lo usa `devremote --unlock`) |
| `runstate.py` | ambos | `run/<tty>.json`: escritura atómica, lectura, `pid_alive` |
| `logcat.py` | dashboard | Categoría (celular, controlador, nube, wifi-ble, sistema, ota, memoria + `banco` y `otros`) y nivel (E/W/I/D/V) de cada línea del log: por tag de ESP-IDF, regex para las líneas sin tag, panic = E, `rst:` = W, y herencia de la anterior. Catálogo default en código (tags del firmware de Sensify) o `meta/log_categories.json` del bench (lo reemplaza; roto → default + `error`). Lo usan `logrange` (`cat`/`level`) y `GET /api/log-categories`; copia en `EB.logCategorizer` (test de paridad) |
| `benchwifi.py` | dashboard | WiFi del banco (`docs/specs/bench-wifi.md`): un hotspot en un dongle USB que se prende por comando (`GET/POST /api/wifi`). Sin `wifi.conf`: con un dongle USB que no es la salida del bench (`candidates`, leyendo `/sys` y `/proc`, sin sudo) `configured: false` y se configura desde el dashboard (`configure`: la clave al helper por stdin, nunca vuelve); sin dongle (una Pi) `available: false` y no se llama a nada. Llama al helper `espbench-wifi` con `sudo -n` (`runner`: lo único que ejecuta algo; los tests lo cambian). Estado pedido en `meta/wifi_state.json`; prendida vence (8 h, máx 12 h: timer + `resume` al arrancar el api). Una reserva ajena en cualquier placa del bench → 423 `locked` (salvo `force`). Cada cambio: evento `wifi` en cada placa. Placas conectadas por MAC (la de la estación del ESP32 es la MAC base) |
| `benchinfo.py` | dashboard | Salud de la máquina (temperatura, RAM, disco, carga, uptime; de `/proc` y `/sys`; en una PC x86 la temperatura es la de la CPU, no `thermal_zone0`, y el modelo sale del DMI; en una Pi, `power`: undervoltage/throttling de `vcgencmd get_throttled` o, sin él, del hwmon `rpi_volt`; los bits se borran al reiniciar), actividad por hora de cada placa (de `events.jsonl`, de atrás para adelante) |
| `geo.py` | dashboard | Ubicación del bench: automática por IP pública (ipinfo.io, fallback ipapi.co; thread al arrancar el api y cada 24 h; `stale` si falla) en `meta/bench_geo.json`, override manual en `meta/bench_location` (`PATCH /api/bench`); `geo_disabled` / `ESPBENCH_GEO=off` la apagan |
| `testrun.py` | dashboard | Corrida de `espbench test` por placa (`meta/test_runs/<MAC>.json`: la última, con cada caso, y las ventanas de las recientes): avisos del cliente (`POST /api/device/{tty}/test`), vista para `/api/devices` (`test`), ventanas que cubren reinicios y panics (`acked` del registry, actividad) |
| `cleanup.py` | dashboard (+ root) | Liberar espacio: borra `output_<sesión>.log` rotados y dirs de jobs (`devices/<MAC>/jobs/`, `jobs/` viejo) sin tocar en N días (default 14). Nunca `output.log`, `events.jsonl`, `current.elf`; de cada placa queda el último job. `plan()` lo usa el api (`GET /api/bench/cleanup`, solo lee); borrar va como root (`POST` → `sudo -n python -m server.cleanup --json`). A mano: `cd /opt/esp && sudo venv/bin/python -m server.cleanup --dry-run`. `--archive` (D9, lo lanza `POST /api/archive/ack`): borra lo respaldado con el mismo sha256 salvo el último cerrado de cada placa y el último job; con el disco > 90 %, lo más viejo sin respaldo + evento `cleanup` (`unarchived: true`) |
| `update.py` | dashboard (+ `espbench-update`) | `busy_reason` (placa flasheando o reservada), PIN y estado del último update, comando para lanzarlo |
| `paths.py` | ambos | Todas las rutas bajo `ESP_BASE` (default `/opt/esp`) |
| `taglog.py` | ambos | Logging `taglog.info(TAG, msg)`, sinks pluggables |

## Reglas

- **Rutas**: siempre `paths.*()`, nunca `"/opt/esp"` a mano. `ESP_BASE` se lee en cada llamada, así los tests la pisan con `monkeypatch.setenv`.
- **Logs**: `taglog` con un `TAG = "<modulo>"` por archivo. Nada de `print`.
- **Imports**: `from server import X` / `from server.X import Y`. Nunca `from monitor import ...` suelto: Python lo carga como un módulo distinto de `server.monitor`, y `taglog` (que tiene estado: la lista de sinks) quedaría duplicado.
- **Estado del device**: solo a través de la FSM (`start_flash`, `promote`...). Si una transición no se permite, `InvalidTransition`. Nada de flags sueltos.
- **Puertos**: no derivarlos. `remote_esp32.py` los recibe por `--control-port` (los decide `infra/espbench-name`). `TtyPort.from_tty_path` y `DeviceRegistry._parse_tty_number` existen solo como fallback y para tests.
- **Datos por device**: si `device.mac` está, en `devices/<mac>/` (jobs, `current.elf`, `last_user`). Si no, en las rutas por tty. El lock va siempre por tty (a propósito, ver ARCHITECTURE §5).
- **Escrituras compartidas entre procesos**: atómicas (`runstate.write`) o con `flock` + `flush` + `fsync` **antes** de soltar el lock (`DevicesFile._update`). Sin eso, `devices.json` ya se corrompió una vez.
- **Log del device**: todo lo que va a `output.log` pasa por `DeviceLog` (`write_serial` / `write_taglog`), que pone el prefijo `YYYY-MM-DD HH:MM:SS.mmm <origen> `. Nada escribe el archivo por otro lado: los cursores son offsets en bytes y dependen de eso. Formato y eventos: ARCHITECTURE §4.
- **Locks entre `DeviceLog` y el resto**: `DeviceLog` nunca llama hacia afuera con su lock tomado (`line_sink` se llama después de soltarlo). Si no, `SerialWatch` → `Device.publish` y `Device._set_state` → taglog → `DeviceLog` se bloquean entre sí.
- Python 3.9 en la Pi: nada de `X | None` en firmas de función ni en anotaciones a nivel módulo (`Optional[X]`).
- **Auth en un endpoint nuevo**: `ident = _who(authorization, request, need)` en `api.py` (o `auth.require_http(request, need)` en otro router); el holder del lock con `_holder(ident, body)` (principal + `~auth`, o el par) y las reglas de dueño con `locks.relation(...) in locks.MINE`, nunca `lock.owned_by` ni comparar `lock.user` a mano. En los eventos, `**_who_detail(ident, body)` (`user` + `auth`). Las lecturas en `mode: required` las cubre el middleware `_RequireLogin`.

## Tests

Cada módulo tiene su `tests/test_<modulo>.py`. Los que importan:

- `test_protocol.py`: pedido completo por `socketpair` con esptool falso.
- `test_remote_esp32.py`: el entrypoint entero con fakes solo en los bordes.
