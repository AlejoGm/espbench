# tests/

pytest. Corre en el host (Mac/Linux), sin Pi ni hardware.

```bash
pytest tests/
```

`conftest.py` apunta `ESP_BASE` a un directorio temporal en **todos** los tests, así ninguno toca el `/opt/esp` real (en la Pi leerían el estado y los logs de los devices de verdad).

| Archivo | Qué cubre |
|---|---|
| `test_device.py` | FSM de `Device`, `TtyPort`, `DeviceManager` (reintentos de MAC, MAC por serial, watcher del tty), publicación de estado, eventos `state` y del serial apuntando a su línea |
| `test_serial_watch.py` | `SerialWatch.on_line`: resets, panics, boot loop (umbral 5 en 60 s, panics agregados en el `end`), firmware, `\r`/ANSI, chunks por la tubería real; eventos `boot`/`panic`/`fw`/`boot_loop` |
| `test_device_log.py` | `DeviceLog`: prefijo, chunks y UTF-8 partidos, parcial retenido y `↪`, taglog en medio de una serial, header fuera del buffer, offsets en bytes, rotación por `session_id`, buffer pre-MAC, migración; eventos con cursor exacto (pre-MAC, migración solo de la sesión) |
| `test_events.py` | `events.jsonl`: dos procesos escribiendo a la vez, lectura, truncado, migración de sesión, cursor del fin del log, `record()` del api |
| `test_logrange.py` | Rangos del log: anchors (ordinales, tiempo con horas desordenadas y líneas sin prefijo, cursor a mitad de línea, vencido), `until` (evento, boot/panic en las líneas, patrón en la línea lógica, eco, histórico vs espera), `around`, filtros, truncado, `/events` |
| `test_locks.py` | `locks/<tty>`: formato con y sin vencimiento, vencido se ignora (no se borra al leer), flock, reserva de otra placa |
| `test_runstate.py` | `run/<tty>.json`: escritura atómica, lectura, `pid_alive` |
| `test_protocol.py` | Pedido de flash completo por `socketpair`, esptool falso: auth (también por `api_token`), lock y reservas, SHA256, retry sin `--encrypt`, device cambiado, FSM, evento `flash`; el done llega con el monitor relanzado, la FSM en `monitoring` y el `cursor` del flash |
| `test_remote_esp32.py` | El entrypoint entero con fakes solo en esptool/monitor/TCP: arranque, señal ignorada durante flash, desconexión, MAC por serial |
| `test_erase.py` | Modo Erase Region con un monitor falso que solo tiene la interfaz pública; `EspMonitor` (sink, elf) |
| `test_partition_table.py` | Parseo de la tabla de particiones del bootloader |
| `test_device_registry.py` | Vista del dashboard: estado runtime, slots, último flasheo, `devices.json` sin corrupción concurrente |
| `test_board_meta.py` | Propiedades: categorías iniciales, alta/baja de valores (en uso, inexistente), archivo roto, plan/apply de cambios; nota (validación); `DevicesFile.set_meta` (también desde varios procesos) |
| `test_history.py` | Historial: jobs con/sin `result.json`, sesiones, path traversal |
| `test_api.py` | Endpoints llamando los handlers directo (no hay httpx): historial, `send` (cursor previo, evento, `expect_mac`, 409 ocupado), reservas (`reserve`/`release`, 423 a otros, `force`; `unlock` con `force: true` y evento `release`), `command` con tty validado, token en las escrituras, `/api/board/{key}/log|events` por key/SN/MAC con la placa desconectada, orden de rutas, nota y propiedades (`PATCH /api/devices/{mac}`: validación, eventos `note`/`props`, user por defecto = host, token), ACK (evento, `acked` del registry) y `/api/properties` (alta, baja, en uso) |
| `test_testrun.py` | Corrida de `espbench test` (`testrun.py`): progreso y resultado, `interrupted` sin avisos, ventanas de las anteriores, avisos inválidos; panics/resets/boot loop dentro de una ventana (`acked`, con el margen de 1 s de `health`), actividad aparte (`test_boot`/`test_panic`, sin avisos al master); endpoint (evento `test`, 404 sin start, `expect_mac`, 423); el registry trae `test`; el api escribe fuera de `devices/<MAC>/` (root 755) |
| `test_log_streamer.py` | WebSocket: contenido inicial, stream, rotación, `log_path` desde el estado runtime; no parsea ni lee logs al arrancar |
| `test_logcat.py` | Categoría y nivel de cada línea (`logcat.py`): tag exacto y prefijo, regex de líneas sin tag, panic/reset, herencia, líneas del server; filtro (`parse_filter`, `passes`); catálogo del bench (reemplaza, roto → default con `error`, validación); `GET /api/log-categories` |
| `test_logcat_parity.py` | `EB.logCategorizer` (JS) y `logcat.Classifier` (Python) dan la misma secuencia (categoría, nivel) sobre las mismas líneas, con el catálogo default y uno propio (corre node); se saltea sin node |
| `test_linemark_parity.py` | `EB.lineMark` (JS) y `serial_watch.line_kind` (Python) dan lo mismo sobre los mismos casos (corre node); se saltea sin node |
| `test_contract_parity.py` | Los otros contratos escritos dos veces: prefijo de línea (`logrange` ↔ `EB.splitPrefix`), cursor (`events` ↔ `EB.parseCursor` ↔ `espbench_lib`), nombre de sesión (`make_session_id` ↔ `history.SESSION_RE` ↔ `EB.sessionStart`) |
| `test_dashboard_js.py` | Corre `tests/js/test_*.js` con `node --test` en tres zonas horarias (UTC, Argentina, Tokio) (lógica del frontend en `espbench.js`: prefijo, clases de línea, reservas y "vence en", filas y contexto de eventos, marcas del vivo, corridas de tests: card, barra, estado Testeando, eventos `test`); se saltea sin node |
| `test_geo.py` | Ubicación del bench con HTTP falso (nada sale a la red; `conftest` pone `ESPBENCH_GEO=off` para el resto): ipinfo primero con timeout corto, fallback a ipapi.co (error, JSON roto, rate limit, IP privada), falla → lo último `stale`, override manual, desactivada, archivos en `meta/` con `ESP_BASE` de solo lectura, thread (consulta al arrancar, espera 24 h; tras un fallo, 1 h) |
| `test_benchwifi.py` | WiFi del banco: sin `wifi.conf` no se llama nada (una Pi); `candidates` (solo dongles USB que no son la salida; una Pi con `wlan0` no ofrece nada); sin configurar y `configure` (secretos por stdin, nunca en la respuesta ni en eventos, validación, reservas con la red prendida); `POST /api/wifi/config`; `parse_status`; on/off con el helper falso (estado, placas conectadas por nombre, eventos `wifi`, sin la clave), duración (default, máx, inválida), falla del helper, reserva ajena → `locked` y `force`, el lock del flash no bloquea, vencimiento y arranque (`resume`), `/api/wifi`; el helper real con `nmcli`/`iw`/`ip` falsos (setup: conf sin clave y keyfile 600, se niega al uplink, validaciones, aviso de SSID en el aire; up/down/status; root) |
| `test_benchinfo.py` | Salud de la máquina con `/proc` y `/sys` falsos (y sin ellos; Pi, PC Intel y AMD: temperatura de la CPU y no de acpitz, modelo del DMI con placeholders; alimentación de la Pi: bits de `vcgencmd get_throttled`, fallback al hwmon `rpi_volt`, salida de vcgencmd rota o ausente), actividad por hora (ventana, boot loop solo el inicio, recientes, totales desde el ACK), `last_log_epoch`, endpoints |
| `test_cleanup.py` | Liberar espacio: sesiones rotadas y jobs viejos (por el archivo más nuevo del job), último job de cada placa y `output.log`/`events.jsonl`/`current.elf` quedan, jobs del esquema viejo por tty, symlinks no se siguen, nada fuera de `ESP_BASE`; CLI (`--dry-run`, `--json`, `--base`); endpoints (vista previa, `sudo -n`, token, días inválidos, falla) |
| `test_update.py` | `espbench-update` con git real (origin bare con tags y ramas) e install/systemctl/curl falsos: último release por versión, PIN (ref, seguir la rama, `--release`), ocupado (`--auto` saltea, manual `--force`), rollback, up_to_date, lock |
| `test_infra.py` | Scripts bash reales (`espbench-name`, `esp32_tmux.sh`, `devremote`, `pip-deps.sh`) con `tmux`/`udevadm`/`pkill`/`pip` falsos; `devremote.service` espera a `time-sync.target`; `devremote --unlock` con el server de verdad (flock + evento); `regex` opcional en el install; `espbench-admin` llama a cada herramienta con los argumentos de siempre y rechaza usos inválidos |
| `test_wifi_provision.py` | `rpi/wifi-provision.sh` con `nmcli`/`wifi-connect` falsos: conectado o un corte corto no levantan el AP, sin red el tiempo de gracia entero sí (una vez), la cuenta se reinicia al reconectar y después del portal, sin WiFi guardada el AP sale enseguida (el perfil propio `SfyBench` no cuenta) |
| `test_master_on_bench.py` | bench-master en un bench: `allowed_hosts` y el guard con el nombre del bench (otro Host, como la IP de la red local, y Origin ajeno: 403); `espbench-master` con `tailscale`/`systemctl`/`python3` falsos (sin activar no corre nada, enable/run/disable, espera la IP de Tailscale); el unit solo arranca activado; `espbench-update` le hace `try-restart` |
| `test_master.py` | bench-master (venv con `master/requirements.txt` + pytest): cache, API, proxy HTTP/WS, guard, punta a punta; nota y propiedades pasan al master y el catálogo de cada bench se lee por el proxy |
| `test_espbench_lib.py` | `client/espbench_lib.py` contra `benchsim`: config, resolve, esperas (idle, `--for`, patrón, eco en el 2º poll, línea lógica partida, timeout), panic → `crashed` (también como `↪` del prompt y con el evento tarde), `--expect-panic`, `session_ended`, errores del contrato (busy, locked, reservation_lost, token_mismatch, device_changed, auth, auth_config, not_found, bad_anchor, cursor_expired, network), flash + verify (sesión nueva, panic/reboot en la ventana, until), reset; uno con uvicorn |
| `test_espbench_cli.py` | El CLI con `--json` (`main(argv)` en el proceso; por `subprocess` el contrato, `python -m` e `install.sh`): un objeto por comando, exit codes, ciclo reserve → send → logs/events → release, flash `--verify`, argumentos validados antes de escribir, salida humana; discovery sin host (benchsim + benches falsos por HTTP, viejo ignorado, ambiguo, cache); nota, `set`, `props`, `ls --where/--free`, `pick` (`--reserve`, carrera); `ack`, `open` (`ESPBENCH_MASTER`, sin navegador con `--json`), `mine [--agents]`, `logs -f`, `--help` por flujo |
| `test_deploy.py` | `deploy.py` importa el flash de la lib y su salida no cambió; `flash_one` contra el protocolo real |
| `benchsim.py` | No es un test (`--wifi`: con WiFi del banco de mentira): la Pi simulada (API real por un adaptador `http.server` o uvicorn, `SimBoard` con `DeviceManager`/`DeviceLog` reales con el hold de la línea parcial en 30 ms, tmux y esptool falsos; la limpieza de `POST /api/bench/cleanup` corre de verdad, sin `sudo`). También se corre a mano: `ESP_BASE=$(mktemp -d) python -m tests.benchsim` |

| `test_flash.py`, `test_common.py`, `test_artifact.py`, `test_paths.py`, `test_taglog.py` | Utilidades |

## Criterio

- Cada bug que se arregla viene con un test que **falla con el código anterior**. Hay que comprobarlo: un test que pasa en los dos casos no prueba nada.
- Los fakes van solo en los bordes (esptool, PTY, socket, tmux). El modelo se usa real.
- `benchsim` pisa `api.subprocess` con un namespace propio, nunca `subprocess.run` global (`api.subprocess` **es** el módulo `subprocess`: pisar su `.run` rompe todo subprocess del proceso).
- Lo que no se puede probar acá (udev, systemd, esptool/monitor contra hardware) está en `docs/ARCHITECTURE.md` §10.
