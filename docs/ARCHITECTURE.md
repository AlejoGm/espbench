# espbench — Arquitectura

Flasheo remoto de ESP32 y monitor serie persistente. El developer compila en su
máquina; los ESP32 están enchufados a una Raspberry Pi que los flashea, los
monitorea y muestra todo en un dashboard web.

```
Máquina del developer                Raspberry Pi
─────────────────────                ─────────────────────────────────────────────
client/deploy.py ──TCP 5000+K──►  remote_esp32.py   (un proceso por device, en tmux)
client/espbench (CLI agentes) ─┘
                                    ├─ DeviceManager → TtyPort + Device (FSM) + DeviceLog
                                    ├─ EspMonitor     (esp_idf_monitor en un PTY)
                                    └─ control_server (protocol.py)
                                            │ escribe
                                            ▼
                                  /opt/esp/devices/<mac>/   log, events.jsonl, jobs, .elf
                                  /opt/esp/run/<tty>.json   estado runtime
                                            │ lee
Browser, espbench ◄──HTTP/WS 8080─  api.py (dashboard, proceso aparte)
```

---

## 1. Procesos

**Un proceso `remote_esp32.py` por device**, cada uno en su sesión tmux
(`esp32_<nombre>`), más **un proceso de dashboard** (`api.py`, systemd).

### Decisión: no consolidar los devices en un servicio único

El refactor de `feat/newArch` (`esp_ctrl`) reemplazó tmux por un servicio que
manejaba todos los devices, y terminó rompiendo todo. tmux por proceso da gratis
cuatro cosas que un servicio único tiene que reconstruir a mano:

1. **Aislamiento de fallas** — si se cuelga el monitor o esptool de un device,
   los demás siguen.
2. **Limpieza de recursos** — si el proceso muere, el sistema operativo cierra
   sus fds, PTYs y subprocesos.
3. **Reset por device** — `devremote --reset <dev>` mata y relanza solo ese.
4. **Attach interactivo** — `devremote <dev>` engancha la terminal de la sesión,
   que es donde funcionan Ctrl-E (erase) y el teclado hacia el monitor.

Consolidar no es imposible, pero requiere su propio diseño de supervisión. No
sale gratis de tener un buen modelo de objetos.

---

## 2. Modelo del device (`remote/server/device.py`)

| Objeto | Qué es | Vida |
|---|---|---|
| `TtyPort` | Puerto físico: path del tty + puerto TCP | Fijo durante toda la vida del proceso |
| `Device` | Identidad lógica, por MAC. FSM + `DeviceLog` | Arranca sin MAC; se *promueve* cuando la conoce |
| `DeviceManager` | Arma los dos, lee la MAC (con reintentos y fallback por serial), vigila que el tty siga existiendo | Uno por proceso |

`TtyPort` y `Device` están separados a propósito: el nombre del tty puede cambiar
(`ttyUSB3` → `esp-slot3`, ver §6) sin que nada del modelo lógico se entere.

### FSM

```mermaid
stateDiagram-v2
    [*] --> DISCOVERING
    DISCOVERING --> MONITORING : MAC leída
    DISCOVERING --> UNKNOWN : esptool no pudo
    UNKNOWN --> MONITORING : MAC tarde (serial)
    MONITORING --> FLASHING
    FLASHING --> MONITORING
    MONITORING --> ERASING
    ERASING --> MONITORING
    UNKNOWN --> FLASHING
    UNKNOWN --> ERASING
    MONITORING --> DISCONNECTED : tty desaparece
    UNKNOWN --> DISCONNECTED
    FLASHING --> DISCONNECTED
    ERASING --> DISCONNECTED
```

- `FLASHING`/`ERASING` vuelven al estado del que salieron. Si en el medio se
  resolvió la MAC, vuelven a `MONITORING`.
- **`UNKNOWN` puede flashear**: los chips con flash encryption no siempre dejan
  leer la MAC con esptool, y tienen que poder usarse igual.
- Las transiciones inválidas levantan `InvalidTransition`. Por ejemplo, un pedido
  de flash durante un erase se rechaza con `device_busy` antes de recibir el
  artefacto. Antes paraba el monitor en medio del erase.
- **Señales**: mientras `device.busy` (FLASHING/ERASING), el proceso ignora
  SIGTERM/SIGINT/SIGHUP, para no dejar un chip a medio escribir. Esto reemplaza
  al viejo `_ignore_signals_flag`. En `DISCOVERING` la señal corta la lectura de la
  MAC (`discover(stop=...)` mira el shutdown entre intentos y durante la espera;
  `read_mac(stop=...)` termina a esptool) y el proceso sale sin monitor ni server:
  antes seguía ~10 s leyendo y quien reiniciaba la sesión lo veía todavía vivo.

Cada transición se loguea y se publica en `run/<tty>.json`.

---

## 3. Estado runtime (`remote/server/runstate.py`)

`/opt/esp/run/<tty>.json` es lo único que cruza de proceso a proceso. Lo escribe
el `Device` en cada transición, con escritura atómica (temp + `os.replace`). Lo
leen el dashboard (`DeviceRegistry`, `LogStreamer`), `esp32_tmux.sh` y
`devremote --status`.

```json
{"tty": "esp-slot3", "tty_path": "/dev/esp-slot3", "tcp_port": 5003,
 "mac": "1C:C3:AB:01:61:D4", "state": "monitoring",
 "log_path": "/opt/esp/devices/1CC3AB0161D4/output.log",
 "pid": 1234, "updated_at": "2026-10-05T16:00:00",
 "health": {"since": "...", "boots": 2, "panics": 1, "boot_loop": false,
            "last_reset": {"ts": "...", "reason": "TG1WDT_SYS_RESET", "abnormal": true},
            "last_panic": {"ts": "...", "kind": "guru", "detail": "LoadProhibited", "line": "..."}},
 "fw": {"project": "app", "version": "v1.2.3", "idf": "v5.3.2"}}
```

`health` y `fw` los arma `SerialWatch` (`serial_watch.py`) leyendo las mismas
líneas que van al log (se las pasa `DeviceLog`, §4): cuenta reinicios y panics,
detecta boot loop (**5 boots en 60 s**; un firmware en loop reinicia cada 1-10 s, y
deja lugar a unos resets a mano) y toma nombre/versión del firmware de lo que
imprime `app_init`. Lo mismo queda como eventos en `events.jsonl` (§4). Cuando cambian, el
`Device` republica sin transición (`publish()`). Los contadores vuelven a cero con los
reinicios a propósito: al empezar un flash o un erase, y con un reset pedido al
monitor (Ctrl-T Ctrl-R / Ctrl-T Ctrl-P: lo que manda `POST /command/reset|bootloader`, o
alguien enganchado con `devremote <dev>`). Las teclas de la sesión tmux pasan por
`DeviceManager.on_keys` (`EspMonitor.input_sink`) antes de llegar al monitor.
`restart-session` arranca otro proceso, con un `SerialWatch` nuevo.

**Es por tty y no por MAC** porque es el estado del *proceso*, y antes de leer la
MAC no hay otra clave posible. Los datos que tienen que seguir a la placa (log,
jobs, `.elf`) sí van por MAC.

Si el `pid` está muerto, el dashboard lo toma como DOWN (un `kill -9` no limpia
el archivo). Si el estado es `disconnected`, `esp32_tmux.sh` recrea la sesión
cuando el tty vuelve.

---

## 4. Logs

### `DeviceLog` — único escritor del log de un device

Recibe el serial crudo (`EspMonitor` → `write_serial`) y las líneas de `taglog`
(flash, esptool, transiciones). Todo queda en un archivo, que es lo que muestra
el dashboard. Una sola tubería de líneas:

```
EspMonitor ─bytes→ DeviceLog.write_serial   decoder UTF-8 incremental, corte en \n
taglog ──────────→ DeviceLog.write_taglog
                     ├ escribe "<prefijo><línea>\n" (archivo binario, offset en bytes propio)
                     └ line_sink(texto, cursor, ts) = SerialWatch.on_line   (solo serial)
```

**Formato de línea**: `YYYY-MM-DD HH:MM:SS.mmm <origen> <cuerpo>`. Origen: `>`
serial, `|` taglog, `↪` continuación de una línea serial. El cuerpo de taglog es
`INFO  | tag            | msg` (en stdout/tmux el formato no cambió). La hora es la
del primer byte de la línea en la Pi. Los `\r` internos y el ANSI quedan como
llegaron (el dashboard y `SerialWatch` se quedan con el último segmento).

```
2026-10-05 16:02:03.123 | INFO  | devicelog      | sesión 20261005_160203_812 tty=esp-slot3
2026-10-05 16:02:03.130 > rst:0x1 (POWERON_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)
2026-10-05 16:02:05.002 | INFO  | device         | esp-slot3 (mac=…): monitoring -> flashing
2026-10-05 16:02:07.410 > esp>
2026-10-05 16:02:09.950 ↪ help
```

- **Línea parcial**: la línea serial en curso se retiene en memoria hasta el `\n`,
  hasta 150 ms sin bytes nuevos (un prompt de `esp_console` no termina en `\n`) o
  hasta 1 s desde su primer byte aunque sigan llegando (`MAX_HOLD`: una línea que
  gotea no queda retenida, y el desorden de horas queda acotado a ~1 s).
  Lo que llegue después de esa línea sale con `↪`. Así una línea de taglog de otro
  hilo nunca queda pegada a una serial. El flush por tiempo lo hace un hilo por
  `DeviceLog` que duerme en una `Condition` hasta el vencimiento (no hay que
  depender de que llegue otro byte ni de un tick externo). Una línea de más de
  4096 caracteres se corta (sigue con `↪`).
- **Sesión** = una ejecución del proceso: `session_id = YYYYMMDD_HHMMSS_<pid>` (el
  pid evita colisiones si el reloj salta). La primera línea del archivo es el
  header de sesión, escrito al abrir el archivo (fuera del buffer pre-MAC).
- **Cursor** = `c:<session_id>:<offset>` (segmento 0) o
  `c:<session_id>:<segmento>:<offset>` (segmento n ≥ 1), offset en bytes dentro del
  segmento, siempre en fin de línea. El cursor de una línea (y de un evento) es el
  **inicio** de esa línea, que es el fin de la anterior: `--since <cursor>` la
  incluye. Un cursor sin segmento (todos los de antes de F3) es del segmento 0.
  Ordenan por (sesión, segmento, offset): `events.parse_cursor` devuelve esa tupla, y
  tiene copias en `EB.parseCursor`/`EB.cursorCmp` y `espbench_lib.parse_cursor`
  (`tests/test_contract_parity.py`).
- **Un archivo por sesión**: `devices/<mac>/output.log` es la sesión actual. Al
  arrancar una nueva, la anterior rota a `output_<session_id>.log` (el id sale de
  su header; un log viejo sin header usa la hora actual).
- **Segmentos** (spec bench-v3 §6.2, D12): una sesión dura lo que vive el proceso,
  y una placa puede pasar semanas sin reiniciarlo. `DeviceLog` la parte **al cambiar
  el día** (medianoche local, reloj inyectable) **o al pasar 50 MB**
  (`segment_bytes`): cierra `output.log`, lo renombra a
  `output_<session_id>_<n>.log` (n = el segmento que se cerró, desde 0) y abre otro
  `output.log` con el header repetido: `sesión <id> tty=<tty> segmento <n+1>`. El
  último segmento de una sesión que termina rota a `output_<session_id>.log`, como
  siempre; su header dice qué segmento es (`events.read_log_id`). No se parte en
  medio de una línea lógica (`>` + sus `↪`) salvo con el doble del tope, ni un
  segmento que solo tiene el header. Si toca partir, se parte **antes** de calcular
  la posición de la próxima línea o evento: un evento nunca apunta al fin del
  segmento viejo. El evento `session` es uno por sesión, no por segmento. En la
  migración `unknown-<tty>` → MAC pasan también los segmentos cerrados de la sesión.
- **Antes de saber la MAC**, las líneas quedan en memoria, con tope de 256 KB (se
  descarta desde el principio). Al adoptar: header, buffer y después el marcador
  `--- adoptado desde … ---`, así los offsets relativos al buffer siguen valiendo.
- **Si la MAC no se lee nunca** (`UNKNOWN`), el log va a
  `devices/unknown-<tty>/output.log`. Si la MAC aparece más tarde, ese contenido
  se copia al **principio** del archivo de la MAC (los offsets no cambian) y el
  provisorio se borra.

Reemplazó a `tmux pipe-pane`, que copiaba a ciegas lo que salía por la terminal,
y al `serial.log` que escribía `EspMonitor` y nadie leía.

### Eventos (`remote/server/events.py`) — `devices/<mac>/events.jsonl`

Una línea JSON por evento, con la hora y el cursor del log donde pasó:

```json
{"ts":"2026-10-05T16:02:03.123","type":"panic","cursor":"c:20261005_155000_812:48213",
 "detail":{"kind":"guru","reason":"LoadProhibited","line":"Guru Meditation Error: ..."},"by":"device"}
```

| type | Lo escribe | detail |
|---|---|---|
| `session` | `DeviceLog`, al abrir el archivo (cursor = offset 0) | tty, tcp_port, pid |
| `boot` | `SerialWatch`, en cada línea `rst:` | reason, abnormal |
| `fw` | `SerialWatch`: el primero de cada sesión y cada vez que cambia (al ver la línea `ESP-IDF:`, o en el siguiente `rst:`) | project, version, idf |
| `panic` | `SerialWatch`, fuera de un boot loop | kind, reason, line |
| `boot_loop` | `SerialWatch` | phase (`start`/`end`), boots; `end`: ts = último boot + ventana, `last_boot` {ts, cursor}, `panics` (los del loop) y `first_panic`/`last_panic` (kind) |
| `state` | `Device` (FSM), en cada transición; evento y línea taglog bajo el lock del `DeviceLog` (`atomic()`) | from, to |
| `flash` | `protocol.py`, con la respuesta final y antes de reanudar el monitor (§5) | job_id, ok, status, error, user |
| `send` | api, en cada `POST /send` exitoso (cursor = antes del envío) | text, enter, user, forced? |
| `command` | api, en cada `POST /command` exitoso | command (reset/bootloader), user, forced? |
| `reserve` / `release` | api (`release` también `devremote --unlock`, forzado) | user, expires (con zona) |
| `note` | api, al cambiar la nota (`PATCH /api/devices/{mac}`) o al barrerla (`notes.sweep`) | text (`""`/null = borrada), user; `until: release` o `expires` al escribirla; al barrerla `user: espbench`, `reason` (`released` = terminó la reserva con la que se escribió, `expired` = venció) y `was` |
| `props` | api, al cambiar las propiedades | changes `{cat: {from, to}}`, user |
| `test` | api, en cada aviso de `espbench test` (`POST /api/device/{tty}/test`; cursor = fin del log al recibirlo) | phase (`start`/`case`/`result`/`end`), run_id; start: total, project, user; case: case {index, number, name}; result: además result, duration_s, message, file, line, stage; end: status (`done`/`aborted`), totales y counts |
| `cleanup` | `cleanup.py --archive` (root), al borrar algo sin respaldo con el disco > 90 % (cursor = fin del `output.log`) | path, kind, bytes, unarchived (`true`), reason (`disk`) |

- **Boot loop**: mientras está activo no se registran los `boot` ni los `panic`
  sueltos (solo `start` con el conteo y `end` con los panics): un firmware que
  crashea al arrancar escribía miles de eventos por hora. El `end` se registra con la primera línea que
  llega después de que el loop venció, con el tick de cada segundo del proceso
  (`DeviceManager.tick` → `SerialWatch.poll`, así una placa muda también lo
  cierra y se republica la salud) o al empezar un flash/erase.
- `panic.kind`: `guru`, `abort`, `brownout`, `task_wdt`, `stack_overflow`, `assert`.
- Después de `close()` (desconexión) los eventos se descartan: no hay línea a la
  que apuntar.
- **Antes de la MAC** los eventos se retienen con su posición en el buffer y se
  recalculan al volcarlo. En la migración `unknown-<tty>` → MAC pasan **solo los
  eventos de la sesión actual** (el provisorio puede tener sesiones de otra placa).
- **Escritura**: `O_APPEND` y un solo `os.write()` por línea (< 4 KB), atómico en
  Linux entre procesos. Sin `flock`, sin ids, sin rotación (sin tope: por eso la
  lectura va de atrás para adelante, ver "Rangos del log"). El archivo se crea con
  modo 666: el proceso del api (sfypi) también va a escribir.
- El proceso del api escribe con `events.record(log_path, type, detail)`: cursor =
  fin de la última línea completa del `output.log` en ese momento.

### `taglog` (`remote/server/taglog.py`)

`taglog.info(TAG, msg)` / `.warn` / `.error` / `.debug`, con un `TAG` estático
por módulo. Es la misma convención que `ESP_LOGI(TAG, ...)` del firmware.

Los sinks son pluggables (`add_sink`). Cada proceso de device tiene dos: stdout
(la sesión tmux, con `\r\n` porque la terminal está en modo raw) y su
`DeviceLog`.

---

## 5. Flash (`remote/server/protocol.py`)

Una conexión TCP = un pedido (`upload_and_flash`, `pull_and_flash` o `unlock`).

```
flash_auth (user/key o token + par) → validate_action → check_flashable (FSM) → LockStore
→ ACK {phase: ready} → receive_artifact (upload|pull + SHA256) → extract_artifact
→ monitor_paused [device.start_flash · mon.stop]
      verificar MAC → run_flash (erase? + write; rc=2 con --encrypt: reintento en plano solo si esptool
      dice que el chip no tiene key de flash encryption; si no, falla: en plano una placa cifrada queda en loop)
      → .elf a devices/<mac>/current.elf, last_user
      → evento flash + result.json → borrar los binarios del job (D8)
  [mon.start · device.finish_flash]
→ {phase: done, ok, status, write_rc, ..., cursor}
```

- **La respuesta final sale después de `monitor_paused`**: con el monitor
  relanzado y la FSM de vuelta en `monitoring` (antes salía adentro, y un `send`
  inmediato del cliente daba 409). Lleva el `cursor` del evento `flash`.
- **El evento `flash` se registra antes de reanudar el monitor**: su cursor queda
  antes de todo lo que imprima el firmware nuevo, así `--since flash --until boot`
  ve el primer `rst:`.

- Cada paso es una función aparte, testeable con fakes (`tests/test_protocol.py`).
  Las herramientas externas (esptool, lectura de MAC) llegan en `FlashTools`.
- El job vive en `devices/<mac>/jobs/<job_id>/`, con su `job.log` adentro. Para
  un device sin MAC, en `jobs/<job_id>_<tty>/`.
- Toda respuesta final después del ACK (éxito, fallo de esptool, `device_changed`,
  SHA256 inválido...) queda también en `jobs/<job_id>/result.json` (`write_result`):
  es lo que muestra el historial del dashboard.
- **Binarios (D8, spec bench-v3 §6.3)**: al terminar el flash (bien o mal, también si
  el artefacto se rechazó) `purge_binaries` deja en el job solo `job.log`,
  `result.json` y `firmware.elf`: los bins, `flasher_args.json`, los subdirectorios y
  el `artifact.zip` se borran (no sirven después del flash y son propiedad intelectual
  en una máquina que puede estar en un cliente). `current.elf` queda aparte, para
  decodificar backtraces en vivo; el `.elf` de cada flash lo archiva el master.
- **El lock queda por tty**, no por MAC, a propósito: `esp32_tmux.sh` lo libera
  al reconectar, y atarlo a la placa cambiaría ese comportamiento.
- **Quién flashea** (`flash_auth`, spec bench-v3 §4.2 y §10): la persona de Tailscale de la IP del socket, si es un
  usuario de `meta/users.json` (con `agent`/`session` opcionales del header), reemplaza al `token` y al par: el lock
  queda a nombre del principal (`alejo/ota`) con el centinela `~auth`, y el evento `flash` lleva `user` (el
  principal) y `auth: "tailscale"`. Rol `user` o `admin`. `user`/`key` en el header (el cliente de antes) se
  rechazan (`unauthorized`, "es por Tailscale"). Sin persona, el camino de siempre (token del flash + par,
  `auth: "pair"`); en `mode: required` ese camino solo vale con el `api_token` (admin heredado).

### Locks y reservas (`remote/server/locks.py`)

`locks/<tty>` = `user:token[:expires[:mac[:sesión[:tipo]]]]`. Con vencimiento (epoch) y sin tipo es una
**reserva** (`POST /api/device/{tty}/reserve`, §8), con la MAC de la placa (12 hex sin `:`, que es el separador del
archivo; vacía si hay sesión o tipo y no MAC). Sin vencimiento, el lock del flash de antes (permanente hasta un unlock
con el mismo par; solo quedan los heredados).

- **Tipo** (spec bench-v3 F2/F4): `flash` = el lock que toma el flash (**D7**: ya no es permanente; sin sesión vence
  a las 4 h y volver a flashear lo renueva; con sesión, vive lo que la sesión, con tope de 24 h). Como el permanente
  de antes, **no bloquea la consola** de los demás (`Lock.reservation` es false). `hold` = lock de espera de la cola
  de bench-master (D11, §12): bloquea como una reserva; lo convierte en reserva el principal que espera (o su
  usuario) con `/reserve`, o un flash suyo. `Lock.kind_name` (`reservation | flash | hold`) va en `/api/devices`
  como `lock_kind`.
- **Sesión** (F2, `sessions.py`, abajo): el lock es de una sesión de agente y **muere con ella**: `locks.read` lo
  ignora si la sesión no existe o venció (`sessions.dead`), y el reaper lo borra. `lock_session` en `/api/devices`.

- **Con usuarios** (§8, "Usuarios"): `user` es el **principal** (`alejo` o `alejo/ota-pr123`; `/` no se escapa) y
  `token` es el centinela `~auth` (`locks.AUTH_TOKEN`): `alejo/ota:~auth:<expires>:<mac>`. Un par nunca puede
  usar `~auth` como token (api y protocol lo rechazan), así que solo lo escribe un pedido autenticado. Los locks
  de antes (`user:token`) se siguen leyendo.
- **Quién puede qué** (`locks.relation(lock, user, token)`, spec bench-v3 §4.3 con D4), sobre una placa tomada por
  `H` y pedida por `P`:

  | Relación | Escribir (send, flash, reset, test) | Liberar / renovar |
  |---|---|---|
  | `SELF` (`P == H`, o el mismo par) | sí | sí |
  | `OWNER` (alejo sobre `alejo/ota`) | sí | sí, sin forzar (el lock sigue siendo del agente al renovar) |
  | `AGENT` (`alejo/ota` sobre una de `alejo`, D4) | sí | sí |
  | `SIBLING` (`alejo/a` vs `alejo/b`) | no: 409 `locked` "la tiene tu agente" | no |
  | `MISMATCH` (mismo `lock_user`, otro `lock_token`) | no | no: 403 `token_mismatch` |
  | `OTHER` (otro usuario; un par contra un lock `~auth` y al revés) | no (423/409) | solo Forzar (admin) |

  `locks.MINE = (SELF, OWNER, AGENT)`. Sin cupo por usuario (D5).

- Reserva y flash usan **el mismo par** `lock_user`/`lock_token`: el flash del
  dueño de la reserva pasa, y `LockStore.acquire` conserva el vencimiento y la MAC
  (no la convierte en un lock permanente).
- **Vencido = inexistente** en todos lados (`LockStore`, `DeviceRegistry`, api):
  `locks.read()` lo ignora y la próxima escritura lo pisa. No se borra al leerlo
  (entre la lectura y el borrado otro proceso podía escribir una reserva nueva).
- **Exclusión**: todo leer-decidir-escribir (`LockStore.acquire`/`unlock`,
  `/reserve`, `/release`, `/unlock`, la limpieza al arrancar) va dentro de
  `locks.exclusive(tty)`: `flock` sobre `locks/<tty>.lck` (666).
- **Reconexión**: `esp32_tmux.sh` borra solo los locks sin vencimiento (los heredados; misma regla que
  `locks.parse`, con sesión y tipo: un lock viejo con `:` en el token es permanente). Una reserva, un lock del flash
  con vencimiento (D7) o un hold sobreviven el replug; al arrancar, `remote_esp32.py` los borra si su MAC no es la de
  la placa que encontró (los `ttyUSB` se renumeraron).
- `user` y `token` pueden tener `:` (había `.flashcfg.json` así): en el archivo van
  escapados (`:` → `%3A`, `%` → `%25`), así `:` sigue siendo solo el separador. Un
  par sin `:` ni `%` se escribe igual que siempre, y un lock viejo con `:` literal en
  el token se lee como permanente. Solo se rechazan vacíos o con saltos de línea.
- La escritura es atómica (temp + `os.replace`) y el archivo queda 666: lo escribe
  root (device) y lo borra sfypi (api); `locks/` es 777.

---

## 6. Nombres y puertos (`remote/infra/espbench-name`)

`ttyUSBN` es el orden en que el kernel enumeró los devices, no el puerto físico:
un replug o un reboot puede cambiarlo. `espbench-name` es **la única fuente** de
la regla de nombre y puerto. El proceso Python recibe el puerto ya resuelto por
`--control-port`.

| Caso | Nombre | Puerto TCP |
|---|---|---|
| Sin `/opt/esp/slots.conf` | `ttyUSBN` | `5000+N` (comportamiento histórico) |
| Puerto físico mapeado en `slots.conf` | `esp-slotK` | `5000+K` |
| Hay `slots.conf` y el device no está mapeado | `ttyUSBN` | `5100+N` (no choca con los slots) |

`slots.conf` tiene una línea por puerto físico del hub: `<K> <ID_PATH>`.
`devremote --slots` muestra el `ID_PATH` de lo que está enchufado. Una regla udev
crea el symlink `/dev/esp-slotK` y la sesión corre sobre él, así que la sesión,
el estado runtime y el lock quedan atados al puerto físico.

---

## 7. Sesiones y hotplug (`remote/infra/`)

```
enchufar ──► udev (99-esp32.rules) ──► systemd espbench-attach@ttyUSBN
                                            └─► devremote --start (como sfypi)
boot ─────► devremote.service ─────────────────► devremote (escanea /dev/ttyUSB*)
                                                      └─► esp32_tmux.sh /dev/ttyUSBN
                                                             └─► tmux esp32_<nombre>: remote_esp32.py
```

- El hotplug pasa por systemd y no por `RUN+=` de udev. Lo que udev lanza corre
  en el tmux server de root y se mata al terminar el evento. La regla anterior
  hacía eso, y en la práctica el hotplug no funcionaba.
- **El tmux server vive en su propio scope** (`esp32_tmux.sh`: si no hay server, el
  `new-session` va con `sudo systemd-run --scope --uid=sfypi`). Si no, nace en el
  cgroup de quien creó la primera sesión, y cuando ese unit termina systemd mata el
  server con todas las placas. Pasó en un update (2026-10-06): `devremote --reset`
  dentro del `systemd-run` de `POST /api/update` dejó sin sesiones al server viejo,
  el nuevo nació en el unit del update y al terminar el update (`ok`) las 3 placas
  recibieron SIGTERM + SIGHUP y quedaron DOWN. Lo mismo con `devremote-reset` del
  api (unit `dashboard.service`) y el siguiente restart del dashboard. Red de
  seguridad: los units del update tienen `KillMode=process`, como `espbench-attach@`.
- `devremote`: `--status`, `--reset [<dev>]`, `--check`, `--unlock <dev>`, `--slots`,
  `--cleanup`, `<dev>` (attach). `<dev>` acepta `N`, `ttyUSBN`, `esp-slotK` o
  `slotK`.
- **Reinicio**: `devremote --reset` mata con `-9` los procesos de la placa *y sus hijos*
  (`espbench-procs`: con `-9` solo al python, esptool y esp_idf_monitor quedaban
  huérfanos con el puerto abierto), espera a que mueran de verdad y recién ahí
  recrea la sesión. Antes era `pkill -f "python3.*remote_esp32[.]py ..."`, que
  matcheaba también el `sudo` y el tmux server (tmux no reescribe su cmdline en
  Linux: es el del `new-session` que lo creó, con el comando entero), y un
  `sleep 1` en vez de esperar.
- `esp32_tmux.sh` no saltea una sesión que existe sin su proceso (`STALE`) o con
  un proceso que está cerrando (`"stopping": true` en `run/<tty>.json`, que
  `remote_esp32.py` publica antes de parar el monitor): la recrea.
- Desconexión: el watcher del proceso ve que el tty desapareció → `DISCONNECTED`
  → el proceso termina. Cuando el tty vuelve, `esp32_tmux.sh` recrea la sesión.

---

## 8. Dashboard (`remote/server/api.py` + `remote/dashboard/`)

| Endpoint | |
|---|---|
| `GET /api/bench/health` | Temperatura, RAM, disco, carga y uptime de la máquina, y en una Pi `power` (undervoltage/throttling de `vcgencmd get_throttled`: ahora y desde que prendió; sin vcgencmd, solo el undervoltage de ahora del hwmon `rpi_volt`; `null` fuera de una Pi) (`benchinfo.health`) |
| `GET /api/activity?hours=24` | Por placa: reinicios, panics, flashes, boot loops y reservas por hora (hasta 168: el dashboard ofrece 24 h y 7 d), y eventos recientes notables con su `cursor` (el master abre el monitor en el evento) (`benchinfo.activity`). Lo de adentro de una corrida de tests va aparte (`test_boot`, `test_panic`; `test`/`test_fail` = casos terminados) y no avisa |
| `GET /api/bench/cleanup?days=N`, `POST /api/bench/cleanup` `{days?}` | Liberar espacio (`cleanup.py`): vista previa (cuántas sesiones de log rotadas y flasheos de más de N días, default 14, y cuánto pesan) y borrarlos (como root, `sudo -n`). Quedan la sesión en curso y el último flasheo de cada placa |
| `GET /api/update`, `POST /api/update` `{ref?, force?}` | Estado del último update y PIN; lanzar `espbench-update` (§13) |
| `GET /api/version` | `{app: "espbench", version, name, id, location, auth, users, features}` (`id` = MAC de la máquina): identidad del bench para bench-master (`name` sale de `/opt/esp/bench_name` o del hostname; `location`, de `geo.location()`: `{label, city, region, country, lat, lon, tz, source: auto\|manual, ts, stale}` o `null`), si hay token de la API o usuarios (`auth`: el dashboard muestra Forzar), `users: {mode, version}` (`null` sin users.json) y `features`: lo que soporta esta API (`api.FEATURES`; la UI del master lo mira en vez de adivinar por 404, §12). Siempre abierto |
| `GET /api/sessions[?user=]`, `POST /api/sessions/{id}/heartbeat`, `POST /api/sessions/{id}/keep`, `DELETE /api/sessions/{id}` | Sesiones de agente (F2, "Sesiones de agente" abajo): las vivas o sin señal con sus placas (`status`, `silent_s`, `stale_in`, `expires_in`); heartbeat (el principal de la sesión); Mantener (su usuario o un admin); terminar (suelta todo) |
| `POST /api/device/{tty}/hold` `{principal, ttl_s ≤ 300, expect_mac, queue}`, `DELETE /api/device/{tty}/hold` | Lock de espera de la cola de bench-master (D11): rol `scheduler` o `admin`; 409 `locked` si la placa tiene cualquier lock; evento `hold`. El DELETE saca solo un hold |
| `GET /api/whoami` | Quién es el pedido: `{principal, user, agent, role, auth: user\|token\|null, mode}`. Sin credencial contesta anónimo (en `required`, 401); con una que no vale, 401 |
| `POST /api/ws-ticket` | `{ticket, expires_in: 30}`: ticket de un solo uso para `ws/device/<tty>?ticket=` (el navegador no manda Authorization en un WebSocket). Rol de lectura |
| `GET /api/users`, `PUT /api/users` | users.json sin hashes (rol `user` o `admin`); reemplazarlo entero (`admin`; solo con `version` mayor: 409 `stale_version`). Bootstrap sin users.json: con el `api_token` si el bench lo tiene; si no, el Bearer tiene que ser un admin del archivo que llega |
| `PATCH /api/bench` `{location}` | Override manual de la ubicación (texto hasta 60 caracteres, sin control ni formato Unicode Cf; `source: "manual"`); `""`/`null` lo borra y vuelve la automática. Devuelve la `location` resultante. Lo usa el header del dashboard |
| `GET /api/devices`, `GET /api/device/{tty}`, `GET /api/device/by-key/{key}` | `DeviceRegistry` |
| `PATCH /api/devices/{mac}` `{device_key?, note?, note_ttl_s?, note_keep?, props?, props_add?, props_remove?, user?}` | Renombrar, nota y propiedades de la placa (`devices.json`, ver "Nota y propiedades") |
| `GET /api/properties` | Categorías de propiedades (fijas) con los valores de este bench |
| `POST /api/properties/{cat}/values` `{id, label?, desc?, warn?, exclude_pick?}`, `DELETE /api/properties/{cat}/values/{valor}` | Agregar un valor a una categoría; borrarlo si ninguna placa lo usa (409 `in_use`) |
| `POST /api/device/{tty}/unlock` `{lock_user, lock_token}` o `{force: true}` | Liberar lock con el par, como `release`; `force: true` (el dashboard, después de confirmar) lo suelta sin el par y **exige** token de la API (sin `/opt/esp/api_token` → 403 `force_disabled`). Evento `release` con el dueño anterior y, si se forzó, `by_user`/`by_host` |
| `POST /api/device/{tty}/reserve` `{lock_user, lock_token, ttl_s, expect_mac}` | Reserva con vencimiento (§5): `ttl_s` default 1800, **máximo 24 h** (más → 400); `expires` con la zona de la Pi; 409 `locked` si la tiene otro; 409 `busy` si la placa todavía no tiene MAC; renueva si es propia |
| `POST /api/device/{tty}/release` `{lock_user, lock_token}` | Suelta el lock con el mismo par (403 si no) |
| `POST /api/device/{tty}/command/{reset\|bootloader}` | Teclas al monitor vía `tmux send-keys`; 409 `busy` si flashea/borra, 502 si tmux falla; evento `command`. Body opcional: `expect_mac`, par del lock, `force`, `require_reservation` |
| `POST /api/device/{tty}/devremote-reset` | `devremote --reset <tty>`; mismas reglas de reserva que `command` (423 `locked`, `force`, `require_reservation`, `expect_mac`); evento `command` con `command: restart-session`. `tmux` y `devremote` corren en un thread (`asyncio.to_thread`): no frenan el event loop |
| `GET /api/device/{tty}/jobs`, `.../jobs/{job_id}/log` | Historial de flasheos (`history.py`, `result.json`) |
| `GET /api/device/{tty}/sessions`, `.../sessions/{name}[?download=1]` | Sesiones de log (actual + rotadas) |
| `POST /api/device/{tty}/send` `{text, enter, expect_mac?, lock_user?, lock_token?, force?}` | Texto al serial vía `tmux send-keys -l`; 409 `busy` si flashea/borra. Devuelve `cursor` (fin del log antes del envío) y registra el evento `send` |
| `POST /api/device/{tty}/test` `{phase, run_id, ...}` | Aviso de `espbench test` (`testrun.py`): start (total, project, user, stale_s), case (el test que empieza), result (cómo terminó), end (status `done`/`aborted`). Actualiza la corrida de la placa y registra el evento `test`. Como `send`: `expect_mac`, 423 si la reservó otro; 404 `not_found` si el run_id no es la corrida actual, 400 si el aviso no corresponde |
| `GET /api/board/{key}/test` | `{run}`: la última corrida con cada caso (cursores de inicio y fin en el log) y `status` (`running`, `done`, `aborted`, `interrupted` = sin avisos por más de `stale_s`), o `null` |
| `WS /ws/device/{tty}` | `LogStreamer`: el log del device en vivo |
| `GET /api/board/{key}/log?since=&until=&around=&before=&after=&max_lines=&grep=&src=&cat=&level=&raw=&echo=` | Rango del log de una placa (`logrange.py`, ver abajo) |
| `POST /api/wifi/config` `{ssid, password?, channel?, user?, lock_user?, lock_token?, force?}` | Configura la red del bench (`benchwifi.configure`): la clave va al helper por stdin y nunca se devuelve (vacía = la que estaba). 400 si no valida; con la red prendida, 423 si una placa está reservada por otro |
| `GET /api/wifi` | WiFi del banco (`benchwifi.py`, `docs/specs/bench-wifi.md`): `{available, configured, present, on, ssid, channel, until, by, since, clients: [{mac, ip, signal_dbm, connected_s, board}], error}`. Sin dongle configurado, `{available: false}`. Nunca la clave |
| `POST /api/wifi` `{action: on\|off, for_s?, user?, lock_user?, lock_token?, force?}` | Prende (vence: default 8 h, máx 12 h) o apaga. Token de la API si hay `api_token`; 423 `locked` si una placa está reservada por otro (salvo `force`); 409 `unsupported` sin WiFi; 502 si falla el helper. Evento `wifi` en cada placa; devuelve el estado y `events: {MAC: cursor}` |
| `GET /api/log-categories` | Catálogo de categorías del log (`logcat.py`): el del bench (`meta/log_categories.json`) o el default, con `banco` y `otros` al final, `levels`, `source` y `error` si el archivo del bench está roto |
| `GET /api/board/{key}/events?type=a,b&since=&limit=&order=&counts=` | Eventos de la placa, ordenados por (sesión, offset): los últimos `limit` (50), o los primeros desde `since` con `order=asc`; `more` si quedaron afuera; `counts=1`: además `{tipo: n}` de todos desde `since` (sin el filtro de tipo) |

- **Usuarios** (`users.py`, `auth.py`; spec bench-v3 §4): ver "Usuarios y autenticación" abajo. Sin
  `meta/users.json`, todo lo de este punto sigue igual.
- **Token (opcional)**: si existe `/opt/esp/api_token` (`auth.py`, se lee en cada
  pedido), las escrituras (POST/PATCH) exigen `Authorization: Bearer <token>` →
  401 `auth`; las lecturas siguen abiertas. Es también el token del flash si la
  sesión no recibe `--token` (A2): con el archivo creado, un `.flashcfg.json` sin
  `token` deja de flashear. El dashboard (`auth.js`) lo pide una vez ante un 401 y
  lo guarda en `localStorage`. **Falla cerrado**: solo un archivo inexistente (o
  vacío) es "sin token"; si existe y no se puede leer (permisos, directorio, no es
  UTF-8) las escrituras dan 500 `auth_config` y el flash `auth_config`. Las
  comparaciones son en tiempo constante (sobre bytes).
- **Las lecturas no piden token**: `/api/board/{key}/log|events`, el WebSocket y los
  `GET` exponen el log entero y el texto de cada `send` (queda en `events.jsonl`)
  a cualquiera en la red. No mandar secretos por la consola serie.
- **Errores** de las escrituras (y de `/api/board`): `{"detail": {"error", "message"}}`.
  `error` es el contrato del CLI (spec §8.3): `bad_request`, `busy` (409),
  `device_changed` (409: `expect_mac` no es la MAC del tty), `locked` (423: placa
  reservada por otro; 409 en `reserve`), `token_mismatch` (403), `not_found`,
  `bad_anchor`, `cursor_expired`, `session_down` (502: tmux no tiene la sesión del device).
- **Reservas (A3)**: una reserva vigente bloquea `send`/`command` de cualquiera que
  no mande el mismo par (423 `locked`). El lock permanente del flash no bloquea.
  `force: true` (solo el booleano) la saltea: el dashboard lo manda después de
  confirmar, el CLI nunca; queda `forced: true` en el evento, con `by_user` (el
  `lock_user` del pedido) y `by_host`. Forzar un `unlock` exige token de la API. `require_reservation:
  true` (el CLI): la escritura sale solo si el par tiene la reserva vigente, chequeado
  en el mismo pedido → 423 `reservation_lost`.
- `send`, `reserve` y `release` (también `unlock`) quedan en `events.jsonl` (`events.record`, cursor =
  fin del log en ese momento; el de `send` es el previo al envío y solo se
  registra si tmux lo mandó).
- **Corridas de tests** (`testrun.py`): el cliente (`unity_runner.Reporter`) avisa cada paso; el api guarda la
  última corrida en `meta/test_runs/<MAC>.json` (en `meta/`: el api, sfypi, no puede crear archivos en
  `devices/<MAC>/`, que es del proceso del device) con las ventanas [inicio, fin] de las recientes (48 h, 50).
  `/api/devices` trae `test` (sin la lista de casos) y `acked` cubre el último panic / reset anormal si cayó en una
  ventana (margen de 1 s: `health` va al segundo) y el boot loop si hay una corrida en curso o que terminó hace
  menos de 90 s. Un multietapa reinicia a propósito y un test puede esperar un panic: la placa no queda en rojo y
  bench-master no lo avisa. La falla se ve en el resultado de la corrida.
- **Lecturas por placa** (`/api/board/{key}`): `key` = `device_key`, SN o MAC (con
  o sin separadores), resuelto con `devices.json` (`DevicesFile.resolve_board`).
  Funcionan con la placa desconectada (los datos viven en `devices/<MAC>/`); la
  sesión "actual" de una placa desconectada es la última. Escrituras por tty, con
  `expect_mac`.

### Sesiones de agente (`remote/server/sessions.py`; spec bench-v3 §5, D6 y D7)

- Una sesión es "este agente está vivo": la crea el cliente (`espbench agent start`, un uuid) y cada bench la
  registra al verla (`X-Espbench-Session` en HTTP con usuario, `session` en el flash TCP; `X-Espbench-Purpose` la
  describe). Archivo `meta/sessions/<id>.json` (`principal`, `purpose`, `host`, `created`, `last_seen`, `lease_s`,
  `kept_by`), con flock y temp + replace. Es de un principal: otro → 409 `session_mismatch`; una muerta no revive
  (409 `session_expired`).
- **Heartbeat**: todo pedido autenticado con la sesión (escrituras en `api._who`; lecturas en el middleware) y
  `POST /api/sessions/{id}/heartbeat` (`agent ping`).
- **Lease (D6)**: 15 min sin señal → `stale` (el master avisa al dueño: notificación y "Mantener" en Reservas, `POST
  /api/sessions/{id}/keep`, el dueño o un admin); 5 min más de gracia → muerta: sus locks dejan de existir
  (`locks.read`) y el **reaper** del api (tarea cada 30 s en el `lifespan`) los borra con un `release` `reason:
  lease_expired` y borra el archivo. `DELETE /api/sessions/{id}` (`agent stop`; la sesión, su usuario o un admin)
  suelta todo con `reason: session_end`.
- **Locks atados**: una reserva hecha con sesión lleva la sesión (vence en su `expires` o con la sesión); el flash
  de un agente con sesión también (D7, arriba). Renovar la de un agente desde su usuario conserva la sesión.
- **Traspaso al liberar** (§5.5): `release {handoff_note}`: texto = la nota de la placa pasa a ser ese (para
  siempre); `null`/`""` = se borra; sin el campo, queda salvo que estuviera atada a esta reserva (se borra, ver
  "Nota y propiedades"). Evento `note` con `handoff: true`. "Dejar la nota" del dashboard manda el texto si estaba
  atada (`EB.handoffKeep`).

### Usuarios y autenticación (`remote/server/users.py`, `auth.py`; spec bench-v3 §4 y §10)

**Las personas se identifican solo por Tailscale** (D15; sin claves desde 2026-12-09, spec §10.6). Usuario + clave
queda solo para las **cuentas de sistema** (`common.SYSTEM_ROLES`: `master`, `archiver`, `scheduler`): bench-master y
sus partes, que corren en nodos con tag que Tailscale no identifica como persona.

- **`meta/users.json`** (`paths.users_file()`): `{version, mode: optional|required, updated, updated_by, users:
  {nombre: {role: user|admin|archiver|scheduler|master, tailscale?: [logins], key_sha256? (solo sistema), name?,
  avatar?: {icon, color}, disabled?}}}`. El formato y los cambios (alta, reset, baja, rol, modo) están en
  `common.py` (los comparte el CLI). Una persona (`user`, `admin`) no tiene clave: un archivo de antes con su
  `key_sha256` se lee igual y `validate_users_doc` lo descarta; sin login de Tailscale queda, pero nadie puede ser
  ella. Una cuenta de sistema tiene una clave de 192 bits (`secrets.token_urlsafe(24)`) que se muestra una vez; se
  guarda el sha256 (D1). `reset` solo para ellas; pasar una a rol de persona le saca la clave. `users.load()` se relee si
  cambia el mtime; roto o ilegible → falla cerrado (`mode` cuenta como `required`, la API da 500 `auth_config`).
  Escrituras con flock (`users.json.lck`) + temp + `os.replace`, 644. Nombres: usuario `[a-z][a-z0-9-]{1,31}`,
  agente `[a-z0-9][a-z0-9._-]{0,47}`.
- **Credenciales**: la persona de Tailscale (abajo) y opcional `X-Espbench-Agent: <agente>` → principal
  `usuario/agente`, dueño `usuario`. `Authorization: Bearer <usuario>:<clave>` solo de una cuenta de sistema; el de
  una persona es 401 `auth` con un mensaje que dice que es por Tailscale (`auth.TAILSCALE_ONLY`), aunque la clave
  haya sido la suya y aunque Tailscale la reconozca. El `api_token` (`Bearer <token>`) vale como **admin heredado**
  (principal `admin-token`). Flash por TCP: la IP del socket y `agent`/`session` en el header (§5); `user`/`key` en
  el header se rechazan (`unauthorized`).
- **Modos**: sin archivo, todo como antes. `optional`: además del usuario, lo de antes (par y `api_token`) sigue
  andando y las lecturas están abiertas. `required` (D3): todo pedido necesita la persona de Tailscale (o una cuenta
  de sistema, o el `api_token`), también leer y el WebSocket. Lo cubre el middleware `_RequireLogin` (deja abiertos `/api/version`, `/api/whoami` y lo
  estático: el dashboard tiene el login); el WebSocket acepta `?ticket=` (`POST /api/ws-ticket`, un uso, 30 s, en
  memoria del api) o el header Authorization.
- **Roles** (`auth.require(source, need)`; `auth.require_http` para un handler o un router, que devuelve
  `{"detail": {"error", "message"}}`): `read` (todos los roles), `write` (send, command, test, reserve, release,
  unlock, devremote-reset, WiFi: `user`/`admin`), `meta` (PATCH devices, alta de valores: `user`/`admin`), `admin`
  (borrar valores, Forzar, update, cleanup, PATCH bench, refresh de ubicación), `users_read`, `users`, `archive`
  (`admin`/`archiver`, para F3). Sin credencial en `optional`: lectura sí; `write`/`meta`/`admin`, como antes
  (solo si el bench no tiene `api_token`); `users`/`archive`, nunca. Un rol que no alcanza → 403 `forbidden`.
- **Forzar** (`unlock {force}` y el `force` de las escrituras): con usuario, rol `admin`; el dueño sobre lo de sus
  agentes no fuerza (es un release común). Sin usuario, como antes (`unlock` forzado exige el `api_token`).
- **Eventos** (§4.10): `detail.user` es el principal (o el `lock_user` del par) y `detail.auth` dice cómo se
  identificó: `user`, `pair` o `token` (sin nada, no va). En `release`, `user` es quien la tenía y `by_user` quien la
  soltó si es otro; en `reserve`, `holder` si se renovó la de otro (el dueño sobre su agente).
- **Administración**: `espbench-admin users add|list|reset|rm|role|mode|disable|enable|tailscale|import` en la Pi
  (`python -m server.users`, root salvo `list`; una persona con `--tailscale <login>`); `espbench users add|list|push`
  desde la máquina de un admin (§11). users.json lo maneja bench-master (abajo).
- **Identidad por Tailscale** (D15, spec §10; `tsid.py`): sin `Authorization`, la persona sale de Tailscale y se busca
  en `tailscale: [logins]` de users.json (`auth.identify_request(headers, peer)`; `Identity.via`: key | tailscale |
  master; `Identity.person`). Del propio nodo (127.0.0.1, ::1 o una IP de Tailscale propia) valen los headers
  `Tailscale-User-Login`/`-Name` de `tailscale serve`; de otra IP de la tailnet, el whois del tailscaled local
  (LocalAPI por su socket o `tailscale whois --json`), cache de 60 s; un nodo con tag no es persona; whois roto →
  sin identidad (la persona queda anónima). `auth.tailscale` (api.py y remote_esp32.py lo prenden con
  `tsid.from_env()`; `ESPBENCH_TAILSCALE_ID=off` lo apaga, como en los tests). El flash TCP usa la IP del socket. Un
  agente con nombre inválido es 400 también por Tailscale (antes la persona quedaba anónima). Rol `master`: lee (como
  `archiver`), `PUT /api/users` (también el bootstrap: un users.json nuevo cuyo `master` firma el pedido con su clave,
  o un admin de ese archivo reconocido por Tailscale) y `X-Espbench-On-Behalf: <usuario>`, que solo se
  acepta de él (la identidad pasa a ser ese usuario, `via: master`). **Adopción** (`auth.adopt_by_master`, spec
  §10.4): un users.json sin ningún usuario de rol `master` acepta el `PUT /api/users` del master si viene de otro
  equipo de la tailnet con `tag:benchmaster` (`tsid.node`: whois de la IP, nunca el propio nodo) y el Bearer es el
  `master` del archivo que llega (`via: adopt`; la versión se mira igual). Es la clave de una cuenta de sistema, que
  sigue valiendo con solo Tailscale. Una sola vez: con un usuario `master` (aunque deshabilitado) solo vale su clave.
  `ESPBENCH_MASTER_TAG` (`off` la apaga). `espbench-admin users import <archivo>`: reemplaza users.json sin mirar la
  versión (el bootstrap a mano, sin el tag o en el bench de la propia sensibox).

### Ubicación del bench (`remote/server/geo.py`)

- **Automática**: geolocalización por la IP pública, a nivel ciudad. `GET https://ipinfo.io/json` (sin token) y,
  si falla (red, 429, IP privada), `https://ipapi.co/json/`; timeout 3 s, un intento por servicio. Se guarda en
  `meta/bench_geo.json` (ciudad, región, país, lat/lon, zona horaria, `source: "auto"`, `ts`). La pide el api al
  arrancar (lifespan → `geo.start_background`, un thread: no frena el arranque ni los pedidos) si lo guardado tiene
  más de 24 h, y después cada 24 h; si falla, queda lo último con `stale: true` y se reintenta en una hora.
- **Manual**: `PATCH /api/bench {location: "texto"}` lo fija (`meta/bench_location`, pisa la automática: p. ej. la
  IP sale por una VPN en otra ciudad); `""` vuelve a la automática. `label` = el texto, o "Ciudad, PAÍS".
- **Privacidad / desactivar**: el bench le manda su IP pública a ipinfo.io (o ipapi.co) una vez por día. Con
  `/opt/esp/geo_disabled` (o `ESPBENCH_GEO=off` en el entorno del api; lo usan los tests) no consulta a nadie y
  la automática guardada no se muestra: solo vale la manual.
- La muestran el header del dashboard del bench (ícono de ubicación automática o de pin manual; click → override),
  bench-master (lista de benches, card, y agrupa por el `label`) y el CLI (§11).

### Nota y propiedades por placa (`remote/server/board_meta.py`)

Por MAC en `devices.json` (`DevicesFile.set_meta`: un leer-modificar-escribir con el flock), expuestos en
`/api/devices` y `/api/device/{tty}` (`note`, `note_by`, `note_at`, `props`). Ninguno es un lock: el server no
bloquea nada por una nota o una propiedad; el CLI y el dashboard los muestran, y `espbench pick` los respeta.

- **Nota**: texto libre ("testeando, no tocar"), hasta 200 caracteres, sin caracteres de control ni de formato
  Unicode (`Cf`: bidi override, espacios de ancho cero); `""`/`null` la borra. `note_by` = `user` del pedido (el CLI
  manda `ESPBENCH_USER`; el dashboard el `lock_user` recordado) o, sin él, `dashboard@<ip>` (`via`) o el host. `note_at`: ISO con la zona de la Pi. Misma nota = sin cambios (ni evento).
- **Cuánto vive la nota** (`remote/server/notes.py`; antes quedaban para siempre y confundían): con una reserva o el
  lock del flash vigente al escribirla (no un hold), queda **atada a ese lock** (`note_lock` = {tty, user, id}; `id` =
  huella de user+token, el token del par no se guarda): se borra cuando el lock deja de estar —liberado, forzado,
  vencido, sesión del agente muerta u otro dueño—; renovar no la toca. `note_ttl_s` (60 s a 30 días): vence a esa hora
  (`note_expires`), haya reserva o no. `note_keep: true`, o una placa libre sin `note_ttl_s`: para siempre. Se aplica
  aunque el texto sea el mismo. La borra `notes.sweep` (el reaper del api cada 30 s, y cada release/unlock/fin de
  sesión/hold sacado) con un evento `note` (`reason`); mientras tanto `/api/devices` ya no la muestra. Se expone
  `note_expires` y `note_on_release`. Feature `note-life`.
- **ACK** (`PATCH /api/devices/{mac} {ack: true}`, evento `ack`): da por vistos los problemas hasta ahora. Guarda
  `ack_at`/`ack_by`; `DeviceRegistry` expone `acked` = {panic, reset}: si el último panic / reset de `health` es de
  antes del ACK (no cuenta como problema; un boot loop en curso sí). `/api/activity` cuenta en `totals` solo lo
  posterior y dice en `acked` cuántas horas quedaron antes. No toca `health` (los contadores de SerialWatch) ni los eventos.
- **Propiedades**: categorías **fijas**, en el código (`board_meta.CATEGORIES`): `estado` (un valor), `uso`
  (varios), `chip` (uno), `conectividad` (varios). Una categoría que se saca del código deja de exponerse en
  `props` (`DeviceRegistry` filtra por `CATEGORY_IDS`) aunque quede en `devices.json`. Los **valores** son de cada bench:
  `/opt/esp/meta/properties.json` (flock + escritura atómica; `meta/` escribible por el api, ver §9), sembrado con
  el set inicial de cada categoría (leer no lo crea; lo escribe el primer alta/baja). Ilegible → se usa el set
  inicial, se loguea y se guarda una copia `.bad` antes de la próxima escritura. Se agregan valores a una categoría existente (nunca categorías); uno se
  borra solo si ninguna placa lo usa (409 `in_use`). En `estado`, un valor puede ser `warn` (estilo de advertencia)
  y `exclude_pick` (`espbench pick` / `ls --free` no eligen la placa): `no-tocar` y `roto` vienen así.
- Por placa: `props = {"chip": "esp32-s3", "conectividad": ["wifi", "lte"]}`. `props` reemplaza la categoría
  (`null`/`""`/`[]` la quita), `props_add`/`props_remove` suman o sacan valores (en una categoría de un solo valor,
  `add` = poner). Solo valores del catálogo (400 con los válidos y el más parecido); quitar vale para cualquiera.
  `props_add` y `props_remove` de la misma categoría van juntos (se aplican set → add → remove).
- **Carreras**: `set_meta` valida contra el catálogo con el flock de `devices.json` tomado, y la baja de un
  valor decide "en uso" con ese mismo lock (orden: `devices.json` → `meta/properties.json.lck`; el alta solo toma
  el segundo): un PATCH y una baja simultáneos no dejan una placa con un valor que ya no existe.
- `devices.json` ilegible en un PATCH → 500 `unexpected` con el motivo, sin escribir encima.
- Escritura: token de la API como las demás; eventos `note` / `props` en el `events.jsonl` de la placa (si su log
  tiene sesión); alta/baja de valores, por taglog.

### Rangos del log (`remote/server/logrange.py`, spec §5 y §7.3)

- **Segmentos**: una sesión se lee como la cadena de sus segmentos contiguos que
  siguen en la Pi (`_Session`/`_Chain`: offsets virtuales desde el primero; los
  cursores de salida se traducen a segmento + offset). `session` es el inicio del
  primer segmento presente; un rango, un `until`, `around`, los anchors de evento y de
  tiempo y `/events?since=` cruzan de un segmento al siguiente. Un cursor a un
  segmento borrado (ya archivado) → `cursor_expired`. Cada archivo se identifica por
  su header, leído en el mismo fd; `output.log` se abre primero (si rota en el
  medio, se ve la sesión como estaba).
- **Anchors** (`since`, `around`): `now`, `session`, un tipo de evento con ordinal
  (`boot`, `panic~1`: en la sesión actual, ordenados por offset, no por orden en
  el archivo), tiempo (`500ms`, `5m`, `16:02`, `2026-10-05T16:02`, zona de la Pi; una hora
  posterior a ahora es de ayer) y cursores `c:<sesión>:<offset>` (a mitad de línea
  → inicio de la línea; sesión que ya no está → `cursor_expired`). `since` default:
  `session`.
- **Tiempo**: búsqueda lineal hacia atrás hasta una línea con hora < T − 2 s (las
  horas del archivo no son monótonas, §4) y hacia adelante hasta la primera ≥ T.
  Las líneas sin prefijo no cuentan.
- **`until`**: el primer X después de `since`, en la misma sesión. Un tipo de
  evento sale de `events.jsonl`, leído **después** de fijar el tamaño del log (un
  evento que no estaba aparece con cursor ≥ `end` en el próximo poll); `boot` y
  `panic` se buscan en las líneas con la detección de `SerialWatch` (`line_kind`),
  porque el evento se escribe un instante después que su línea. Un patrón
  (`re:<regex>` o substring) se evalúa sobre el texto sin prefijo ni ANSI, con el
  `\r` aplicado y sobre la línea lógica (`>` + sus `↪`, aunque haya taglog en el
  medio). `echo=<texto>`: la primera línea lógica que termina con él (el eco de
  `send`) no cuenta. Sin match: `until_found: false`, `end` = fin del log. Con match,
  `match_cursor` = inicio de la línea lógica del match (`--verify` lo compara con el
  cursor de un `boot_loop`).
- **`events.jsonl` sin tope**: se lee **una vez por pedido** (`_Events`, después de
  fijar el tamaño del log) y, para la sesión actual, **de atrás para adelante**
  hasta 64 eventos seguidos fuera del rango (`EVENT_SLACK`: device y api escriben en
  paralelo y el orden del archivo no es exactamente el del log). Las líneas de otra
  sesión o de otro tipo no se parsean (el cursor y el tipo se miran en los bytes). Un
  cursor de una sesión anterior lee el archivo entero (raro). `/events` sin `since`
  (los últimos N) también lee la cola; `counts=1` cuenta todo el archivo de forma
  incremental (solo crece; un inode distinto arranca de cero).
- **Patrones del usuario** (`grep`, `until=re:`; las lecturas no piden token):
  hasta 256 caracteres, se evalúan los primeros 4096 de cada línea, y con el
  módulo `regex` cada búsqueda tiene timeout de 0,1 s y el pedido 2 s en total
  (`bad_request`). Sin `regex` instalado se rechazan los cuantificadores anidados y las alternancias cuantificadas
  (`(a+)+`), que son los que explotan.
- **`around`**: del `rst:` anterior a E (inclusive) al siguiente (exclusive), o
  `before`/`after` líneas. No se combina con `since`/`until`.
- **Salida**: líneas compactas (`HH:MM:SS.mmm <origen> <texto>`, con fecha si no es
  la de `date`), sin ANSI salvo `raw=1`, progreso de esptool colapsado, `src`
  (`serial`/`taglog`/`all`), `grep`, `cat`/`level` (categoría y nivel de `logcat.py`, calculados sobre todas
  las líneas en orden por la herencia; la respuesta trae `filter` si se pidió), y con más de `max_lines` (default 200, tope
  5000) las primeras 50 + las últimas y un marcador. `session_ended`: la sesión del
  rango no es la actual o no hay proceso vivo escribiéndola. `partial` siempre es
  `null`: la línea en curso vive en la memoria del proceso del device (sale al
  archivo a los 150 ms / 1 s).
- Las rutas `/api/device/{tty}/...` de GET tienen que declararse **antes** de
  `/api/device/{tty:path}`, que si no se las come (hay test).
- **Dashboard (fase 4)**: pestaña Eventos en `device.html` (`/api/board/{MAC}/events`,
  chips por tipo, "cargar más" con `limit`/`more`, visor del evento con
  `/log?around=<cursor>`, también de sesiones anteriores), marcas de eventos en el
  log en vivo (panic/boot por contenido de línea, con las regex de `line_kind`
  —`tests/test_linemark_parity.py`—; send/command/flash por hora del evento y el
  eco, porque el WebSocket no lleva offsets) y reservas visibles (`lock_expires`
  con "vence en" que se actualiza solo, contador y `@usuario` en la home, liberar
  con el par o forzar con `unlock {force: true}`). Detalle en `remote/dashboard/CLAUDE.md`.
- `DeviceRegistry` lista un device por puerto físico (`esp-slotK` en vez del
  `ttyUSB` al que apunta). El estado, la MAC y el puerto salen de
  `run/<tty>.json`. Sin estado runtime, cae al esquema anterior (`tmux
  has-session`, `logs/<tty>/mac`).
- **URLs relativas** en todo el frontend (`api/...`, `style.css`, `ws/...` vía `EB.wsUrl`): la misma página funciona servida directo (`/`) o en la app de bench-master, que la sirve con `<base href="/bench/<nombre>/">` (§12).
- `LogStreamer` sigue el `log_path` que publica el device. Cuando el archivo rota
  (cambió el inode: sesión nueva, segmento nuevo o migración), primero manda lo que
  le quedaba al archivo viejo (el fd sigue abierto) y después el nuevo desde el
  principio: al cambiar de segmento no se pierden ni se repiten líneas. El contenido
  inicial al suscribirse es el `output.log` (el segmento en curso).
- `devices.json` (MAC → nombre amigable + modelo de HW) lo comparten todos los
  procesos. La escritura es con `flock`, y el `flush`+`fsync` se hace **antes**
  de soltar el lock: sin eso, dos `register_mac` simultáneos corrompían el
  archivo (pasaba con `devremote --reset`).

---

## 9. Filesystem en la Pi

```
/opt/esp/
├── server/                código (copia de remote/server/)
├── dashboard/             frontend (copia de remote/dashboard/)
├── venv/                  Python + esptool + esp-idf-monitor + fastapi
├── devices.json           MAC → {device_key, hw_model, note?, note_by?, note_at?, note_lock?, note_expires?, props?, ack_at?, ack_by?} (666: se escribe en el lugar)
├── meta/                  777: lo que crea el api (sfypi)
│   ├── properties.json    valores de las propiedades de este bench (las categorías están en el código)
│   ├── bench_geo.json     ubicación automática por IP (geo.py): ciudad, región, país, lat/lon, tz, ts, stale
│   ├── bench_location     (opcional) override manual de la ubicación (lo edita el dashboard)
│   ├── test_runs/<MAC>.json  última corrida de `espbench test` de cada placa y ventanas de las recientes (testrun.py)
│   ├── archive_index.json  archivo para bench-master: seq y sha256 de cada archivo cerrado (archive.py)
│   └── archive_acked.json  acks del master: path → sha256 + cuándo (los lee cleanup.py --archive)
├── slots.conf             (opcional) <K> <ID_PATH>
├── run/<tty>.json         estado runtime de cada sesión
├── devices/<MAC>/
│   ├── output.log         log de la sesión actual (con header de sesión; el segmento en curso)
│   ├── output_<session_id>_<n>.log  segmentos cerrados de una sesión partida (por día o 50 MB)
│   ├── output_<session_id>.log  sesiones anteriores (el último segmento; output_<ts>.log: logs viejos)
│   ├── events.jsonl       eventos de la placa (todas las sesiones)
│   ├── current.elf        para decodificar backtraces
│   ├── last_user
│   └── jobs/<job_id>/     job.log, result.json, firmware.elf (los bins se borran al terminar el flash, D8)
├── devices/unknown-<tty>/ log y eventos de un device sin MAC
├── locks/<tty>            "user:token[:expires[:mac]]" (lock del flash / reserva; con usuario: "principal:~auth:...")
├── meta/users.json        (opcional) usuarios con rol y login de Tailscale; clave solo las cuentas de sistema; 644
├── api_token              (opcional) token de las escrituras del API y del flash; con users.json, admin heredado
└── jobs/, logs/, current_<tty>.elf   esquema anterior / devices sin MAC
```

**Permisos**: `/opt/esp` es root 755 y el api corre como `sfypi`, así que el api no puede crear archivos ahí.
`devices.json` (rename, nota, propiedades) se escribe **en el lugar** (`r+` con flock, sin temporal) y es 666;
`properties.json` necesita temporal + rename y su `.lck`, así que vive en `meta/` (777, como `locks/`), igual que
`bench_geo.json` y `bench_location` (temporal + rename). `/opt/esp/geo_disabled` (opcional, lo crea el admin)
apaga la geolocalización. Un
`/opt/esp/properties.json` de 0.36–0.39 se lee si no está el de `meta/` e `install.sh` lo mueve.

`devremote --cleanup` borra jobs y sesiones de log viejas. La sesión actual
nunca se toca. `events.jsonl` no se limpia: los eventos de una sesión borrada
quedan, y pedir su contexto (`--around <cursor>`) da `cursor_expired` (esperado).

### Archivo para bench-master (`remote/server/archive.py`, spec bench-v3 §6.1–6.5)

El bench no sabe que existe un master: expone lo que se puede respaldar y acepta acks
(pull por el 8080, nunca push). Lo que se ve en vivo y lo que lee un agente sigue
saliendo de la Pi, del archivo que se está escribiendo, que el archivo nunca toca.

```text
GET  /api/archive/manifest?since=<seq>  → {seq, items: [{path, seq, kind, size, mtime, sha256, mac,
                                          session?, segment?, job_id?, acked}], pending, live, meta}
GET  /api/archive/file?path=<path>      → el archivo (headers X-Archive-Sha256 / X-Archive-Seq)
GET  /api/archive/tail?path=&offset=[&session=&segment=&limit=]
                                        → {data (base64, solo líneas completas), offset, next_offset, more,
                                           size, session, segment, rotated: false}
                                          o {rotated: true, closed_path, session, segment}
POST /api/archive/ack {"items": [{"path", "sha256"}]}  → {acked, rejected, cleanup}
```

- **Qué entra** (todo por MAC; `devices/unknown-<tty>/` no): sesiones y segmentos
  cerrados (`kind` `session`/`segment`, con `session` y `segment` del header) y los
  archivos de un job terminado (`kind` `job`: `job.log`, `result.json`,
  `firmware.elf`; un job entra con `result.json` y 10 s sin cambios). `live`:
  `output.log` (con su sesión y segmento) y `events.jsonl` de cada placa, para `tail`.
  `meta`: `devices.json` y `meta/properties.json`, para `file` (snapshot).
- **Índice** (`meta/archive_index.json`): `seq` y sha256 se calculan una vez, cuando el
  archivo aparece; el manifest solo hashea lo nuevo (como mucho 256 MB por pedido:
  `pending` > 0 = pedir de nuevo). Un archivo que cambia después de indexado se
  rehashea con otro `seq`; uno que ya no está sale del índice (y su ack). Lo escribe
  solo el api (temporal + rename y `flock` en `meta/archive.lck`).
- **`file`**: lista blanca por regex (`devices/<MAC>/output_*.log`,
  `devices/<MAC>/jobs/job_*/{job.log,result.json,firmware.elf}`, los dos metadatos),
  sin `..`, sin symlinks en ningún componente, dentro de `ESP_BASE`, y solo lo que está
  en el índice (un archivo recién cerrado se indexa ahí mismo; un job en curso, no).
- **`tail`**: solo `devices/<MAC>/output.log` y `events.jsonl`. El master pasa la
  `session` y el `segment` que le dio el tail anterior: si el segmento en curso ya es
  otro, `rotated: true` y `closed_path` (el cerrado de ese segmento, por header; `null`
  si ya no está): lo baja entero por `file` y sigue `output.log` desde 0.
  `events.jsonl` solo crece: `rotated` si el offset es más grande que el archivo.
- **Ack** (`meta/archive_acked.json`: path → sha256 + cuándo): cuenta solo si el path
  está en el índice con ese sha256 (`rejected`: `unknown`, `sha256_mismatch`,
  `bad_request`). Después lanza la limpieza (abajo) como root, `sudo -n python -m
  server.cleanup --archive --json` (`archive.runner`; benchsim y los tests lo cambian).
  Que la limpieza falle no rompe el ack (`cleanup: {ok: false, error}`).
- **Autorización**: una sola función, `archive._authorize`, en todos los endpoints del archivo (también las
  lecturas): rol `archiver` o `admin` (`auth.allowed(ident, "archive")`; bench-master entra como `benchmaster`) o el
  `api_token` (admin heredado). Con users.json, sin credencial nunca (ni en `optional`); sin users.json, el
  `api_token` como las escrituras de siempre (sin token, abierto).

### Limpieza por ack (`cleanup.py --archive`, D9)

- Con ack y el mismo sha256 (y el archivo con el tamaño y mtime del índice) se borra
  **enseguida**: sesiones y segmentos cerrados, y un job cuando están respaldados
  todos sus archivos (se borra el directorio entero).
- **Nunca**: el archivo que se está escribiendo (`output.log`, `events.jsonl`), el
  **último cerrado de cada placa** (sesión o segmento, por mtime: un agente que acaba
  de reiniciar la sesión todavía lee el boot que falló sin pasar por el master), el
  último job de cada placa y `current.elf`. Esto vale también con el disco lleno.
- **Disco > 90 %**: después de lo respaldado, lo más viejo aunque no esté respaldado
  (sesiones, segmentos y jobs, por mtime) hasta bajar del 90 %; cada uno deja un evento
  `cleanup` en su placa (`detail`: `path`, `kind`, `bytes`, `unarchived: true`,
  `reason: "disk"`; `by: "cleanup"`; cursor = fin del `output.log`).
- Sin ack, lo demás queda como hoy (por días, a mano). La regla del disco corre
  cuando corre `--archive`: con cada ack (o a mano).

---

## 10. Tests

`pytest tests/`, en el host y sin hardware. `tests/conftest.py` aísla `ESP_BASE`,
así que ningún test toca el `/opt/esp` real.

| Qué | Cómo |
|---|---|
| Modelo, FSM, `DeviceLog`, `SerialWatch`, `events`, `runstate`, `taglog`, `paths` | unitarios (eventos: dos procesos escribiendo el mismo archivo) |
| `protocol.py` | pedido completo por `socketpair`, esptool falso (`test_protocol.py`) |
| Entrypoint | `remote_esp32.main()` con fakes solo en esptool/monitor/TCP (`test_remote_esp32.py`) |
| Scripts de infra | los scripts reales con `tmux`/`udevadm`/`pkill` falsos (`test_infra.py`) |
| Dashboard | `DeviceRegistry`, `LogStreamer` (rotación, `log_path` por estado runtime), `history`, endpoints de `api.py` llamados directo (`test_api.py`) |
| Frontend | lógica de `remote/dashboard/espbench.js` con `node --test` (`tests/js/`, lo corre `test_dashboard_js.py`) |
| Contratos duplicados (Python ↔ JS, server ↔ cliente) | prefijo de línea, cursor (con segmento y su orden), nombre de sesión y de segmento (`test_contract_parity.py`) y marcas de panic/boot (`test_linemark_parity.py`) sobre los mismos casos |
| Archivo y limpieza por ack | `archive.py` llamado directo (manifest, lista blanca, `tail` con el `DeviceLog` real partiendo el segmento, ack que lanza `cleanup.py` de verdad) y `cleanup.py --archive` con el disco falso (`test_archive.py`, `test_cleanup.py`) |
| Cliente | `espbench_lib` y el CLI contra `tests/benchsim.py` (API real + `DeviceManager`/`DeviceLog` reales, tmux y esptool falsos) |

**Solo se verifica en la Pi**: la regla udev de slots, el hotplug vía systemd, el
reloj al boot (NTP / sin red) y todo lo que depende de `esp_idf_monitor`/esptool con
hardware real (offsets con sus `\r\n` y backtraces, eco y prompt de `esp_console`,
re-enumeración USB de S3/C3, panics reales, resets por RTS), más la concurrencia y la
carga con varios agentes, y los **permisos** con el api corriendo como `sfypi` (en host los
tests simulan `/opt/esp` en solo lectura: `test_board_meta.py`). La lista priorizada (P0 despliegue → P3 infra), para
correr después de cada update grande: **[docs/PI_CHECKLIST.md](PI_CHECKLIST.md)**.

---

## 11. Cliente (`client/`)

Dos entradas sobre una misma librería:

```
deploy.py (humanos: input(), rich, modo custom) ─┐
espbench.py (CLI de agentes: --json, exit codes) ─┴─► espbench_lib.py ─┬─ HTTP 8080: /api/devices, /api/board/{key}/log|events,
                                                                         │             /api/device/{tty}/send|command|reserve|release
                                                                         └─ TCP 5000+K: flash (collect_artifact + flash_one)
```

- **El contrato es el string `error`** (spec §8.3): cada error de la API, del protocolo del flash o de red se
  traduce a uno, y de ahí sale el exit code. El cliente nunca distingue por status HTTP (hay varios 409 y 423).
- **La espera la lleva el cliente, el `until` lo evalúa el server** (D6): `read_range` hace polls cada 0,3 s
  desde el `end` anterior, manda `echo` hasta recibir `echo_seen`, y resuelve en el cliente `idle:`, `--for` y
  `--timeout`.
- **Crash durante una espera** (panic, boot loop): sale de `/events`, no de los `events` de cada respuesta de
  `/log`. El cursor de un evento es el inicio de su **línea lógica**: un panic que llega como `↪` de un prompt
  `esp> ` queda con el cursor del prompt, anterior al poll que lo trae (y a veces al inicio del rango). Por eso
  cuenta todo crash con cursor en el rango y todo `panic` **nuevo** (no estaba en la foto tomada antes de
  escribir) de la misma sesión. Solo `panic`: un `boot` tiene su propia línea `rst:`, y el boot recién encontrado
  por su línea (evento atrasado) no es un reinicio. También cubre el evento escrito un instante después de su línea.
- **`idle:`** en `send`: el eco no es la respuesta; el silencio cuenta desde la primera línea después del eco.
- **Verify** (`flash`/`reset --verify`): el primer `boot` desde el cursor del flash/command; si la sesión termina
  sin boot (S3/C3: el reset re-enumera el USB y arranca otro proceso), espera la sesión nueva (`/events` →
  `session`) y sigue ahí. Después, una ventana de asentamiento: otro reinicio (por su línea `rst:`: en un boot loop
  no hay eventos `boot`), un `panic` o un `boot_loop` = `crashed`. Un `boot_loop` que **empieza en el boot
  encontrado** (mismo cursor que `match_cursor`: resets que no pasaron por el monitor, como el botón EN) no es un
  crash del firmware nuevo: sale `boot_loop: true`, informativo.
- **Reserva**: el cliente que reservó guarda un registro local por MAC (`~/.cache/espbench/reservations.json`) y desde ahí
  sus escrituras van con `require_reservation` → `reservation_lost` si venció o la soltó otro. `expect_mac` en
  todas las escrituras. `force` nunca.
- **Config**: flags > env > `~/.config/espbench.json` (perfiles) > `.flashcfg.json` > **discovery**.
- **Usuario, solo por Tailscale** (spec bench-v3 §10, D15; sin claves desde 2026-12-09): `ESPBENCH_USER` (o `user`
  en el perfil o `~/.config/espbench.json`) y, un agente, `ESPBENCH_AGENT`. Con usuario (`Config.tailscale_mode`) el
  bench reconoce a la persona por la IP (whois): todo pedido va **sin Authorization**, con `X-Espbench-Agent` y
  `X-Espbench-Session`, también las lecturas y el `/api/devices` del discovery; el flash TCP manda `agent`/`session`.
  El token de la API (`ESPBENCH_TOKEN`) va solo sin usuario. El par `lock_user`/`lock_token` (`ESPBENCH_LOCK_TOKEN`,
  el `remote` de un `.flashcfg.json`) va también si está, para un bench sin users.json, y no apaga el modo
  Tailscale. **No hay clave**: `ESPBENCH_KEY` o una `key` en la config, un perfil o el `.flashcfg.json` se ignoran
  con un aviso por stderr, una vez. `espbench register [usuario] [--wait]` pide acceso en el master con la identidad
  de Tailscale (y deja el usuario en `~/.config/espbench.json` al aprobarse); `whoami` muestra en cada bench el rol y
  `via`, la persona de Tailscale, y avisa si `ESPBENCH_USER` no es el usuario que la reconoce; `espbench users
  add|list|push|rm|role|mode` (`~/.config/espbench-users.json`, 600; una persona con `--tailscale <login>`; `push` va
  al master con `ESPBENCH_MASTER`, `--direct` a cada bench; a un bench sin users.json y con `api_token`, el primer
  push va con el token si la persona da 401).
- **Sesión de agente** (F2): `espbench agent start <nombre> [--purpose]` genera la sesión (uuid) y la anota en
  `ESPBENCH_STATE_DIR/agents.json`; imprime `export ESPBENCH_AGENT=… ESPBENCH_SESSION=… [ESPBENCH_PURPOSE=…]`. Con
  `ESPBENCH_SESSION`, todo pedido lleva `X-Espbench-Session` (y el flash, `session`), y cada bench donde se usó queda
  en `agents.json` (`hosts`). `agent ping` (heartbeat), `agent stop` (suelta todo en esos benches y en los del
  discovery), `agents` (mis sesiones y sus placas), `release --agent <n> | --all` (el dueño suelta lo de sus agentes
  en todos los benches), `pick --wait <D>` (la cola de bench-master, §12).
- **Discovery** (sin host, o `host: "auto"`; `--bench <n>` lo fuerza aunque haya `ESPBENCH_HOST`): los benches de
  `client/benches.py` (§12). `ls` y `events --all` van a todos (cada placa con `bench`; un bench que no contesta va
  en `errors`, no frena al resto); un comando con `<dev>` busca la placa en todos (`benches.resolve`: device_key,
  SN, MAC, tty, `<dev>@<bench>`, `<bench>/<tty>`) y sigue contra ese bench, con `bench` en la respuesta. Ambigua →
  `ambiguous` (exit 7, `matches` con dónde está); no está → `not_found`. Los benches viejos (sin `app: espbench`)
  se ignoran (los espbench anteriores a las propiedades se usan, y `note`/`set`/`props` dan `unsupported`).
  Token de la API: uno solo, o `"tokens": {"<bench>": ...}` en `espbench-benches.json`. **Costo**: el scan sondea `/api/version` de cada peer online de la tailnet (en paralelo, hasta
  `timeout_s` = 2 s por peer que no contesta); la lista de benches se cachea 30 s en
  `$ESPBENCH_STATE_DIR/benches.json` y los devices se piden en cada comando. Si la placa no está en los benches de
  la cache, se escanea de nuevo una vez. `espbench benches` siempre escanea.
- **Ubicación** (`location` de `/api/version`, §8 "Ubicación del bench"): `benches` la muestra (`--json`: el objeto
  entero); sin host, cada placa de `ls` trae `location` = el `label` de su bench (de la cache: un cambio tarda hasta
  30 s). `ls --location <texto>` filtra por bench (el label contiene el texto, sin mayúsculas; `''` = benches sin
  ubicación); con host fijo pregunta `/api/version` de ese bench. Un bench 0.41/0.42 mandaba un texto: cuenta como manual.
- **`ls`/`status`**: `available` = `monitoring` y sin lock, o con lock propio (un lock ajeno, aunque sea el
  permanente de un flash, no deja flashear ni reservar), y sin `estado` excluido (`exclude_pick`: `avoid`).
- **`pick`**: la primera placa `available`, con MAC, sin boot loop y que cumple los `--where` (AND), en todos los
  benches (o el configurado); las que tienen nota van al final. Con `--reserve` la reserva en el mismo comando y, si
  otro la toma entre la lista y la reserva, o ese bench rechaza el token (`locked`, `busy`, `device_changed`,
  `auth`, `network`), prueba la siguiente (`skipped`, con el bench). Las que ya tengo reservadas no (`--include-mine`).
  Ninguna → `not_found`. La nota y las propiedades son avisos: el server no bloquea nada por ellas (§8).
- `fcntl` es opcional (Windows): sin él, el registro local de reservas va sin `flock`.

Tests: contra `tests/benchsim.py`, una Pi simulada con la API real y `DeviceManager`/`DeviceLog` reales (§10).

---

## 12. bench-master (`master/` + `client/benches.py`)

Un *bench* es cualquier host que corre el dashboard (`api.py`, :8080): una Pi u otra máquina. bench-master
centraliza todos, y corre **en la máquina del dev**, no en un bench.

```
client/benches.py ── tailscale status --json (peers online) + ~/.config/espbench-benches.json
      │                 └─ GET :8080/api/version → {app: "espbench", name, location}  ¿es bench? ¿cómo se llama? ¿dónde está?
      ├─ deploy.py      remote sin host / host "auto" → resolve(key) → bench + puerto TCP
      ├─ espbench (CLI) sin host → scan_cached (lista de benches 30 s) → ls de todos / resolve(<dev>) (§11)
      └─ master/app.py  poll cada 5 s → BenchCache
                          ├─ /api/benches, /api/devices, /api/resolve/{key}
                          ├─ /, /benches, /benches/<n>, /benches/<n>/<tty>, /reservas, /alertas, /ajustes
                          │     la app (D14): una sola UI, servida de este clone
                          └─ /bench/<nombre>/... → .js/.css de este clone (D13); api/ y ws/ → proxy al bench
```

- **Identidad**: la MAC de la máquina (`id` en `/api/version`, `benchinfo.host_id`: eth0/end0/wlan0 antes que las
  virtuales). El mismo bench visto por LAN y por Tailscale cuenta una vez, y renombrarlo (`/opt/esp/bench_name`) o
  cambiarle la IP no lo convierte en otro. El nombre es para mostrar y para las URLs `/bench/<nombre>/`: dos
  máquinas con el mismo nombre se distinguen con el final de su MAC (`raspberrypi-0001`). Un bench sin actualizar
  (`/api/version` solo con `version`, o `version` + `auth`) se acepta con el nombre de la fuente.
- **Tailscale**: se prueban todos los peers online (sin patrón de nombre: un bench puede no llamarse `sensipi*`).
  Los offline no se prueban (sería un timeout por cada uno).
- **Resolve**: device_key, SN, MAC, tty, `<dev>@<bench>` o `<bench>/<tty>`. Si la key está en dos benches, error
  con los dos (`ResolveError.kind == "ambiguous"`, `hits`): no se elige uno al azar para flashear.
- **Offline**: el bench queda en la lista con el último snapshot de sus devices (en memoria).
- **La UI la sirve el master (D13)**: los `.js` y `.css` de `remote/dashboard/` (lista blanca: un nombre simple
  con esa extensión que exista en el clone) salen del master aunque el bench tenga otra versión; `/bench/<n>/` y
  `/bench/<n>/device.html?tty=` redirigen a su página de la app (con `?q=`, `?at=`, `?ev=`). Por el proxy pasan solo
  `api/`, `ws/` y lo que no esté en la lista. Actualizar la máquina del master actualiza lo que se ve de todos los
  benches; la Pi sigue haciendo cumplir locks y reservas, y conserva su dashboard en el 8080 como respaldo (los
  mismos archivos, sin el menú lateral).
- **UI nueva contra API vieja**: `/api/version` trae `features` (`props`, `ack`, `location`, `health`, `activity`,
  `update`, `cleanup`, `wifi`, `wifi-degrade`, `test`, `logcat`, `reserve`, `users`, `sessions`, `hold`, `tailscale`
  —D15: acepta al master hablando por una persona—; `api.FEATURES`, solo se agregan). La UI
  decide con `EB.hasFeature` qué pedir y qué mostrar; un bench sin `features` (anterior) da `null` y la UI sigue como
  antes (el 404 de `/api/properties`, `EB.metaSupported`).
- **La app (D14)**: menú lateral (`nav.js`) con Placas (`/`, el dashboard v3: KPIs que filtran, matriz de disponibilidad
  chip × conectividad, vistas Cards / Tabla / Calor y modo TV `?tv=1`; el dashboard de respaldo de la Pi tiene lo
  mismo salvo la matriz y lo multi-bench), Benches (`/benches`; cada uno en
  `/benches/<n>` con pestañas Resumen, Placas, WiFi, Propiedades y Mantenimiento), Reservas (por usuario con sus
  agentes), Alertas y Ajustes. El monitor de una placa abre adentro (`/benches/<n>/<tty>`, el `device.html` de este
  clone) con migas `Benches › <bench> › <placa>`. Las páginas de un bench llevan `<base href="/bench/<n>/">` (lo pone
  el master): su código relativo (`api/...`, el WebSocket, `meta.js`, `bench.js`) va a ese bench sin cambios, y
  `EB.basePath` mapea `/benches/<n>/...` a `/bench/<n>/` (la clave del token de `auth.js` es la misma).
- **Escrituras desde el master**: nota, propiedades, nombre, ACK, liberar/forzar una reserva, WiFi, ubicación,
  catálogo, update y limpieza van al bench por el proxy, por `EBAuth.fetch`, con el catálogo de ese bench
  (`EBMeta.forBench`). Antes de F1, con el token de la API de cada bench (`eb.apiToken:/bench/<n>/`); con usuarios,
  la persona por Tailscale (el master habla por ella con On-Behalf).
- **Seguridad**: el master escucha en 127.0.0.1 y rechaza `Host` ajeno (DNS rebinding) y escrituras/WebSocket con
  `Origin` ajeno (CSRF). El control de acceso a los benches es de Tailscale: ver `docs/security.md`.
- **Usuarios** (spec bench-v3 §7.4): el master tiene su copia de users.json (`--users-file`; `PUT /api/users` la
  escribe, la incluye `espbench users push`; sin copia, el primer PUT tiene que venir de un admin del archivo que
  llega, reconocido por Tailscale). Si su copia está en `required` o **algún bench** lo está (`users.mode` de su `/api/version`), su API
  propia (`/api/devices`, `/api/benches`...) pide un usuario de esa copia: la persona por Tailscale o una cuenta de
  sistema con su clave (`_MasterLogin`; abiertos `/api/version`, que dice `login`, `/api/whoami` y `/api/users`). El
  proxy reenvía `Authorization`, `X-Espbench-Agent` y el `?ticket=` del WebSocket tal cual: cada bench valida solo (y
  rechaza la clave de una persona). El `BenchCache` lee los benches
  con el usuario `benchmaster` (rol `archiver`): `--users-key-file` (la clave, o `usuario:clave`) o
  `ESPBENCH_MASTER_KEY`; en la sensibox, `$ESP_BASE/master.key`. El archiver lee con la misma credencial salvo
  `--archive-auth-file` / `ESPBENCH_ARCHIVE_AUTH`.
- **Perfil** (spec §11; `profile.py`): `GET/PATCH /api/me` (name y avatar → users.json por `People.profile`,
  version+1 y reparto; prefs → `user_prefs.json` del master, por usuario, no a los benches) y
  `PATCH /api/users/{n}/profile` (admin). Sin claves: ni "Generar clave" ni `reset-key`. La página `/perfil` y localStorage como cache de las prefs.
- **Personas y users.json** (D15, spec §10; `people.py`): `People.who` = la persona de Tailscale con usuario, o el
  Bearer de una cuenta de sistema contra la copia del master (`MasterUsers.verify`: nunca el de una persona; el
  `whoami` del master contesta 401 `bad_key` con quién sos por Tailscale) (lo usan `_MasterLogin`, whoami, la cola y el proxy). Pedir acceso:
  `POST /api/access/request` (identidad de Tailscale; `access_requests.json` al lado del users.json),
  `GET /api/access/requests`, `.../approve {role}` / `.../reject` (admin). Administrar (admin): `POST
  /api/users/{n}/role`, `DELETE /api/users/{n}`, `POST /api/users/{n}/tailscale`, `POST /api/users/mode`. La copia del master es la **canónica**: cada cambio
  `version+1` y `push_all` (PUT /api/users a cada bench online con la credencial de rol `master`); cada 10 min
  `reconcile` a los atrasados; si un bench tiene una versión mayor, el master pasa por encima. Un bench con un
  users.json que no conoce al master lo adopta solo porque el push sale del equipo con `tag:benchmaster` (spec
  §10.4); si no, el reparto muestra el error con los pasos (tag o `espbench-admin users import`). `ensure()` al
  arrancar: su usuario `benchmaster` (rol `master`, hash de su clave) y, con `--admin <login>`, un admin por
  Tailscale. **Proxy con On-Behalf**: una persona que el master reconoce por Tailscale y no manda su propio
  `Authorization` llega al bench con la credencial del master + `X-Espbench-On-Behalf` (HTTP y WebSocket); el proxy
  nunca pasa un On-Behalf ni `Tailscale-User-*` que vengan del navegador. `GET /api/users` trae `sync` (versión y
  último push de cada bench).
- **Reservas y sesiones** (F2): la página Reservas junta las sesiones de cada bench (`api/sessions` por el proxy,
  cada 30 s) con las placas: por usuario, sus agentes con su sesión (vivo / sin señal hace N · se suelta en M,
  "Mantener"), "Soltar todo" para el dueño (libera sus placas y las de sus agentes y termina sus sesiones), **Mis
  placas** (lo mío y de mis agentes, con Renovar) y el traspaso de la nota al liberar. Con notificaciones prendidas,
  `EBApp` avisa al dueño cuando un agente suyo queda sin señal y 5 min antes de que venza una reserva suya.

### Cola de espera (`master/queue.py`; spec bench-v3 §7.5, D11)

- En el master, en memoria: `POST /api/queue {filter: "chip:esp32-s3 conectividad:lte", ttl_s}` con el login del
  master (principal = usuario + `X-Espbench-Agent`), `GET /api/queue` (con `position`), `GET /api/queue/{id}?wait=25`
  (long-poll: vuelve apenas deja de esperar), `DELETE /api/queue/{id}` (el dueño o un admin; saca el hold).
- Después de cada scan del `BenchCache`, `Queue.tick()`: a cada entrada que espera (FIFO) le busca una placa libre
  que cumpla con el criterio de `espbench pick` (`espbench_lib.pick_order`) y le pone un **hold** de 5 min en el
  bench (`POST /api/device/{tty}/hold`) con el usuario de rol `scheduler` (`--scheduler-key-file` /
  `ESPBENCH_MASTER_SCHEDULER_KEY`; en la sensibox `$ESP_BASE/master-scheduler.key`). El master no reserva ni guarda
  claves de usuarios (las personas no tienen). Estados: `waiting → held → claimed` (la reservó el que esperaba o su usuario) `| missed` (el
  hold venció sin reclamar: la placa queda para el siguiente); `waiting → expired`.
- El cliente la reclama como él, por Tailscale: `espbench pick --wait <D>` (primero intenta un pick normal; sin placa
  libre, se encola, espera por long-poll y hace `reserve` en ese bench; al vencer, sale de la cola con
  `queue_timeout`). Reservas muestra la cola, con "Tomarla" sobre un hold propio.

### Archivo (`master/archive.py`, spec bench-v3 §6.6, §6.7 y §7.1)

El hilo `Archiver` (arranca con la app, al lado del poll del `BenchCache`) le pide a cada bench lo que expone
`remote/server/archive.py` (§9): pull, nunca push.

- **Una vuelta** cada `poll_s` (60 s), bench por bench del `BenchCache`: `manifest?since=<seq>` → los cerrados nuevos
  a una cola → cada uno por `file`, con el sha256 verificado contra el del manifest, escrito atómico (`.part` +
  rename, con la fecha del original) → ack (el bench los borra, D9). Un sha256 distinto no se guarda ni se ackea: se
  reintenta 3 veces y se deja (si el archivo cambió, el bench lo rehashea con otro seq). Un 404/400 (ya no está) se
  saca de la cola. Hasta 64 MB de cerrados por bench por vuelta; después sigue el bench siguiente.
- **Sesión viva**: `tail` de `output.log` y `events.jsonl` de cada placa del `live` del manifest, por offset, en
  bloques de 1 MB, cada 1 h; **enseguida** si cambia la firma de la placa en `/api/devices` (`health.boots`,
  `panics`, `boot_loop`, `last_flash_ts`: un reset, un panic, un boot loop o un flash), como mucho una vez cada 10 min
  por placa. El tail lleva la `session` y el `segment` anteriores: si el bench contesta `rotated`, se baja el
  `closed_path` entero (si no está ya) y se sigue el nuevo desde 0; si ya no está, la copia parcial queda como
  `sessions/<bench>__output_<sesión>_<n>.partial.log.gz`.
- **Topes**: un solo hilo (un archivo por vez), 1 MB/s por transferencia; un bench con una placa flasheando, borrando
  o corriendo tests (`state` o `test.status == running` en `/api/devices`) queda en pausa esa vuelta. Offline, se
  saltea; un error (red, 401, archivo cortado a la mitad) → backoff 1, 2, 4… min hasta 1 h. Cola, `seq`, offsets y
  último pull viven en `benches/<id>/state.json`: un master reiniciado retoma por offset y por seq.
- **Dónde** (`--archive-dir`, default `/opt/esp/archive`; si no se puede escribir, el master arranca sin archivo):

  ```text
  devices/<MAC>/sessions/<bench>__output_<sesión>[_<n>].log.gz   cerrados (gzip)
  devices/<MAC>/live/<bench>__output.log                         copia incremental del segmento en curso
  devices/<MAC>/events/<bench>.jsonl                             eventos
  devices/<MAC>/jobs/<bench>__<job_id>/                          job.log, result.json, firmware.elf
  devices/<MAC>/meta.json                                        device_key, SN, nota, props; benches por los que pasó
  benches/<id>/state.json, devices.json, properties.json         estado del archiver; snapshots diarios
  .cache/<MAC>/                                                  sesiones descomprimidas para leer (tope 1 GB)
  ```

  `<bench>` es el nombre del bench la primera vez que se lo vio (queda en `state.json`). `<id>`: la MAC del bench.
- **Retención** (`--archive-days`, 180): sesiones y jobs más viejos que eso (por la fecha del original), una vez por
  día. La copia viva y los eventos no se podan.
- **Credencial**: el valor entero del header `Authorization` en `--archive-auth-file` (se relee en cada pedido) o en
  `ESPBENCH_ARCHIVE_AUTH`. Hoy `Bearer <api_token>`; con usuarios (F1), `Bearer benchmaster:<clave>`.
- **`GET /api/archive/status`**: `enabled`, `dir`, `retention_days`, `size_bytes` y por bench `last_pull`,
  `last_error`, `next_try`, `seq`, `pending` (en la cola + lo que el bench todavía no hasheó), `status`
  (`ok`/`pulling`/`paused`/`offline`/`backoff`/`error`) y `paused` (por qué).
- **Bench offline (§7.1)**: si el bench está offline en el cache o el pedido falla, el proxy contesta desde el archivo
  `GET` de `api/board/{key}/events|log` y `api/device/{tty}/sessions[/<nombre>]|jobs[/<id>/log]` con la misma forma
  que el bench, más `X-Espbench-Source: archive` y `X-Espbench-Archived-At` (el último pull). Usa `logrange` y
  `history` del bench sobre el archivo (`ArchiveBoardLog`: un `BoardLog` con la copia viva como `output.log`, los
  eventos del bench y las sesiones comprimidas descomprimidas a `.cache/` cuando un rango las pide). La placa se busca
  en los `meta.json` (anda con el master recién reiniciado, sin cache). `/log` da `session_ended: true`; lo que el
  bench ya borró por el ack, el archivo lo tiene. El monitor muestra "bench offline: historial respaldado hasta las
  HH:MM" (`EB.archiveNotice`). Lo demás (estado, WebSocket, escrituras) sigue yendo al bench.
- **`GET /api/board/{key}/history`**: todo lo que el archivo tiene de una placa, por bench por el que pasó (sesiones,
  jobs, cantidad de eventos, último visto).

---

## 13. Updates del bench (`remote/infra/espbench-update`)

```
espbench-update.timer (boot+3 min, 04:00) ─► espbench-update --auto ─┐
POST /api/update (bench-master ⟳) ─► sudo systemd-run ─► --ref X / --release ─┤
sudo espbench-update / update.sh [ref] ──────────────────────────────────────┘
      └─ /opt/esp/update.conf (REPO_DIR, PIN) → git fetch → checkout --detach <target>
         → install.sh → restart dashboard → devremote --reset → /api/version == VERSION ?
                                                                 └─ no: checkout del commit anterior + install (rollback)
         → devremote --check (sesión viva por placa) ─ no: devremote --reset otra vez ─ no: `warning` (sin rollback)
```

- **Qué sigue un bench**: el último tag `vX.Y.Z` (orden de versión, no de fecha), salvo que tenga **PIN**: una rama,
  tag o commit fijado con `--ref` (para probar algo sin release). `--auto` no toca un bench con PIN; `--release` lo
  saca. Una instalación nueva desde un clone que no está en un release queda con PIN en su rama.
- **Dónde está el clone**: `install.sh` escribe `REPO_DIR` en `update.conf`. Convención: `/opt/espbench`, de root:
  el update corre como root (git incluido) y nadie toca ese clone a mano.
- **Rollback**: el chequeo es que el dashboard conteste `/api/version` con el `VERSION` del commit nuevo en ≤ 60 s.
  Si no, vuelve al commit anterior con el mismo camino. `update_status.json` queda en `rolled_back` (o `failed` si
  el rollback tampoco levanta: hay que entrar al bench).
- **Sesiones**: después del reset, `devremote --check` (tmux + `remote_esp32` vivo por cada `/dev/ttyUSB*`/slot,
  dos veces seguidas, hasta `ESPBENCH_SESSIONS_TIMEOUT` = 30 s). Si falta alguna, otro `devremote --reset`; si
  sigue faltando, el estado queda `ok` con `warning` (y el mensaje lo dice; el dashboard muestra "Update con
  avisos"): el código nuevo anda, lo que falla es una placa. Esto no ve lo que pase *después* de que el update
  termina: por eso el tmux server va en su propio scope y los units del update tienen `KillMode=process` (§7).
- `install.sh` hace `udevadm trigger --action=change --subsystem-match=tty`: aplica la regla de slots sin disparar
  el hotplug (`ACTION=="add"`), que competiría con el `devremote --reset` del update.
- **Ocupado**: `--auto` no actualiza con una placa flasheando/borrando o una reserva vigente (`server/update.py`,
  `busy_reason`); el manual falla salvo `--force`. Un lock de flash (sin vencimiento) no cuenta.
- **Desde la API**: `POST /api/update` (`{ref?, force?}`, con el token si hay `api_token`) lanza el script con
  `sudo systemd-run` en su propio unit: el update reinicia el dashboard, así que no puede ser hijo de él. `GET
  /api/update` = `{version, pin, status}`.
- **Un update a la vez**: lock con `mkdir` (`update.lock` con el pid; uno de un proceso muerto se toma).
- El script corre de una copia temporal: `install.sh` reemplaza `/usr/local/bin/espbench-update` mientras corre.
- **Riesgo**: quien pueda pushear tags al repo controla todos los benches sin PIN. Hoy el repo es de un solo dueño.
