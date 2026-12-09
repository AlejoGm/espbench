---
name: espbench
description: Flashear y observar placas ESP32 reales en la Pi de espbench con el CLI `espbench`. Usala para conseguir una placa del banco por sus propiedades (chip, conectividad, estado, uso), flashear un build en una placa remota, verificar que arranca, mandar comandos por la consola serie y esperar la respuesta, leer el log serie o los eventos (boot, panic, flash) de una placa, o reservar una placa.
---

# espbench

`espbench` maneja placas ESP32 enchufadas a una Raspberry Pi (el banco): flash, consola serie, log con hora por línea y eventos por placa. Corre en esta máquina. Sin host configurado (`ESPBENCH_HOST` / `~/.config/espbench.json` / `remote.host` del `.flashcfg.json`) encuentra solo los benches de la tailnet: `espbench benches --json` los lista (con su `location`: `label` "Santiago, CL", ciudad, país; sale de la IP del bench o la fijaron a mano), `ls` muestra las placas de todos (campos `bench` y `location`, el label; `--location <texto>` filtra por dónde está el bench) y cada comando busca la placa en todos. `espbench <cmd> --help` tiene todas las opciones.

## Configuración (una vez, antes de reservar)

Usás el **usuario y la clave de la persona que te lanzó** (`ESPBENCH_USER` + `ESPBENCH_KEY`, o `user`/`key` en `~/.config/espbench.json`) y te nombrás con **`ESPBENCH_AGENT`**: un nombre corto por tarea (`ota-pr123`; a-z, 0-9, `.`, `_`, `-`). Todo lo que hagas queda a nombre de `usuario/agente` (`alejo/ota-pr123`): tus reservas, tus flashes y los eventos. No inventes un par ni pidas otra clave. `espbench whoami --json` dice cómo te ve cada bench (`principal`, `role`; un bench con `error: auth` no acepta la clave).

- **Un `ESPBENCH_AGENT` distinto por agente.** Dos agentes del mismo usuario son hermanos: no pueden tocar la placa del otro (`locked`, "la tiene tu agente ..."). Lo que reservó tu usuario sí lo podés usar (y liberar), y tu usuario puede usar y soltar lo tuyo.
- Si el entorno no tiene `ESPBENCH_KEY` (bench o usuario sin claves todavía), sigue andando el par de antes: `ESPBENCH_USER` + `ESPBENCH_LOCK_TOKEN`, **uno por agente** (`<usuario>-<tarea>` con un token propio). Si un bench contesta `auth` pidiendo usuario (`mode: required`), avisale a la persona: necesitás su clave.
- **Por Tailscale** (D15): si la persona tiene usuario con su login de Tailscale y no hay `ESPBENCH_KEY`, alcanza con `ESPBENCH_USER` + `ESPBENCH_AGENT`: el bench te reconoce por la máquina (whois) y queda igual a nombre de `usuario/agente` (`espbench whoami --json` trae `tailscale` y `via: tailscale`). La clave, si la hay, la lee el CLI del almacén del sistema (`espbench login <usuario>`, lo corre la persona, no vos). Si `whoami` dice que la persona no tiene usuario, avisale: lo pide ella con `espbench register` (un admin lo aprueba); vos no pidas acceso ni guardes claves.
- `espbench who <dev> --json` muestra quién tiene la placa (`mine: true` = vos). `espbench mine --agents --json`: lo tuyo y lo de los agentes de tu usuario.

### Sesión de agente (al empezar y al terminar)

Con usuario y clave, **abrí una sesión al empezar** y **cerrala al terminar**: lo que reserves o flashees queda atado a
ella, y si te morís sin cerrarla el banco lo suelta solo (15 min sin señal + 5 de gracia; antes le avisa a tu dueño).

```bash
eval "$(espbench agent start ota-pr123 --purpose 'OTA del PR 123')"   # exporta ESPBENCH_AGENT, ESPBENCH_SESSION, ESPBENCH_PURPOSE
# ... reserve / flash / send / logs: cada comando ya es señal de vida
espbench agent ping --json      # si vas a estar más de 10 min sin hablarle al banco (un build largo)
espbench agent stop --json      # al terminar: suelta todo lo de la sesión en todos los benches
```

- `espbench agents --json`: tus sesiones (y las de los otros agentes de tu usuario) con sus placas.
- Error `session_expired` (exit 6): tu sesión venció y el banco ya soltó sus placas. Abrí otra (`agent start`) y
  volvé a reservar; no reintentes con la vieja.
- Sin placa libre: `espbench pick --where chip=esp32-s3 --wait 30m --json` se pone en la cola de bench-master
  (`ESPBENCH_MASTER`) y te reserva la primera que se libere (o `queue_timeout`, exit 4).

## Reglas

- **Siempre `--json`.** Cada comando imprime un solo objeto JSON. Decidí por el **exit code** y el string `error`, nunca parseando texto.
- Los valores de propiedades son de cada bench: `espbench props --json` muestra la unión y en qué bench está cada valor; `props add` con varios benches pide `--bench`.
- La placa se nombra por `device_key`, SN o MAC (`espbench ls` las lista). El tty puede cambiar entre comandos. Si está en dos benches (`ambiguous`, exit 7, `matches` dice dónde): `<dev>@<bench>` o `--bench <bench>`.
- El build lo hacés vos (`idf.py build`); `espbench flash` sube lo que hay en `--build-dir` (default `build`).
- El texto de cada `send` queda en el log de eventos de la Pi y cualquiera en la red lo lee: mandá comandos, nunca secretos.

## Elegir placa: propiedades y nota

Cada placa tiene **propiedades** (`props`, categorías fijas: `estado`, `uso`, `chip`, `conectividad`; `espbench props --json` lista los valores) y puede tener una **nota** (`note`, `note_by`, `note_at`: texto libre de una persona o un agente).

- **Forma recomendada**: `espbench pick --where chip=esp32-s3 --where conectividad=lte --reserve --ttl 30m --json` → la primera placa que cumple todo, libre, sana y sin `estado` excluido, en cualquier bench, ya reservada (si otro la toma en el medio, o ese bench rechaza el token, prueba la siguiente: `skipped`). No te devuelve una que ya tenés reservada (`--include-mine` si la querés). Exit 7 `not_found` si no hay ninguna: no la busques a mano entre las ocupadas, avisale al usuario.
- **`estado=no-tocar` o `estado=roto`** (`avoid: true`, `available: false`): no la uses nunca sin preguntarle al usuario, aunque te la nombren. `pick` y `ls --free` ya las saltean.
- **Leé la `note`** antes de usar una placa (también la que te devuelve `pick`, que prefiere las que no tienen nota). Si dice algo como "no tocar", "testeando", "es de X", elegí otra o preguntale al usuario. Es un aviso, no un lock: el banco no te frena.
- Podés dejar una nota de lo que estás haciendo (`espbench note <dev> "agente: probando OTA del PR 123" --json`). Escrita con la placa reservada, se borra sola al liberarla (o al vencer la reserva): `note_on_release: true`. Sin reserva queda para siempre: usá `--ttl 2h` o borrala al terminar (`espbench note <dev> --clear --json`). `--keep` la deja aunque liberes. No cambies `props` ni notas de otros sin que el usuario lo pida.

## Ciclo

1. `espbench pick --where <cat>=<valor> --reserve --ttl 30m --json` (o `espbench ls --free --json` y elegir una con **`available: true`**: en `monitoring`, con `lock_user: null` o tu usuario, y sin `estado` excluido). Una placa con `lock_user` de otro no te sirve aunque no tenga `lock_expires`: es el lock que dejó su último flash, y te va a dar `locked` al reservar o flashear (ver Errores). Mirá su `note`.
2. Si no usaste `pick --reserve`: `espbench reserve <dev> --ttl 30m --json` → nadie más le escribe mientras trabajás. Desde acá tus escrituras exigen que la reserva siga siendo tuya.
3. `idf.py build`, después `espbench flash <dev> --verify --json` → flash + espera el primer boot + 10 s de asentamiento sin reboot ni panic. Exit 0 = el firmware nuevo arrancó y se quedó arriba.
4. `espbench send <dev> "<comando>" --until "<texto esperado>" --json` → `match` trae la línea que lo cumplió; `lines`, lo que salió desde el envío.
5. Si algo crasheó: `espbench events <dev> --type panic --json`, después `espbench logs <dev> --around panic --json` (del boot anterior al siguiente).
6. Iterá 3–5. Al terminar: si hubo panics tuyos, `espbench ack <dev> --note "<qué pasó>" --json` (ver [Panics](#panics-dejá-dicho-qué-pasó)); después `espbench release <dev> --json` (y `note --clear` si dejaste una nota).

Otros útiles: `espbench mine --agents --json` (lo que tenés tomado vos y tus agentes, en todos los benches), `espbench ack <dev> --note "<qué pasó>" --json` (ver abajo), `espbench open <dev> --print --json` (la URL del monitor para pasarle al usuario). `logs -f` es para humanos (stream, sin `--json`).

## Panics: dejá dicho qué pasó

Un panic pone la placa en rojo para todo el equipo (dashboard del bench, bench-master y sus avisos) hasta que alguien
hace ACK. Si los panics los provocaste vos o salieron de tu firmware, no los dejes sin explicar:

- Antes de soltar la placa, si hubo panics desde que la tomaste: `espbench ack <dev> --note "<qué pasó>" --json`.
  El ACK los da por vistos (los contadores siguen) y la nota queda en la card y en el evento `ack`.
- La nota, una línea de hasta 200 caracteres que diga si era **esperado**, si es un **bug** (de qué rama, en qué
  tarea, quién lo sigue) o si ya está **atendido** (link al fix):
  - `esperado: probando el handler de panic con send panic`
  - `bug en feat/mqtt-retry: LoadProhibited en mqtt_task, lo sigue alejo`
  - `atendido: fix en <link al PR>`
- `espbench status <dev> --json` trae el último ACK (`ack_by`, `ack_at`, `ack_note`) y los eventos `ack` llevan su
  `detail.note`: mirá ahí antes de preguntar por un panic que otro ya explicó.
- Un panic que no entendés no se tapa con un ACK: contáselo al usuario con el `cursor` del evento y la URL de
  `espbench open <dev> --print`.
- No hagas ACK de panics de antes de tu reserva ni de una placa de otro, salvo que el usuario te lo pida.
- `--expect-panic` solo cambia el exit de la espera: la placa igual queda en rojo. Las corridas de `espbench test`
  ya cubren sus panics: ahí no hace falta ACK.

## Esperas

`--until X` busca hacia adelante y corta en el primero; si no aparece, espera (`--timeout`, default 30 s).

| `--until` | Corta cuando |
|---|---|
| `boot`, `panic`, `flash`, `send`, `fw`, `state` | aparece ese evento |
| `"re:<regex>"` | una línea matchea la regex |
| `"<texto>"` | una línea contiene el texto |
| `idle:500ms` | pasa ese tiempo sin líneas nuevas (en `send`, contado desde la primera línea de respuesta) |

- `--for 5s`: ventana fija, para firmware que loguea seguido y nunca queda idle.
- En `send` el eco del comando nunca cuenta para el match: `--until status` sobre `send status` espera la respuesta.
- Un panic o boot loop durante la espera la corta con exit 3. Si el panic es lo que estás probando: `--expect-panic` (exit 0, `reason: "panic"`).
- `--verify=D` cambia la ventana de asentamiento; `flash`/`reset` con `--until X` además esperan X después del boot.
- `verify.boot_loop: true` con exit 0: el boot que encontró es el que la Pi marcó como inicio de un boot loop (varios resets seguidos que no pasaron por `espbench reset`, p. ej. el botón EN). Es informativo: si el firmware de verdad reinicia en loop, la ventana lo ve y da exit 3.
- `idle:D` en `send` cuenta desde la primera línea **después del eco**: elegí D mayor que la pausa más larga entre líneas de la respuesta.

## Anchors (`--since`, `--around`)

`now`, `session` (default), un evento con ordinal (`boot` = el último de la sesión, `boot~1` = el anterior, `panic`, `flash`, `send`), tiempo (`500ms`, `30s`, `5m`, `16:02`, `2026-10-05T16:02`, hora de la Pi) o un cursor `c:<sesión>:<offset>` de una respuesta anterior (`start`, `end`, `cursor`, `boot_cursor`, `match_cursor` = inicio de la línea del `match`). Un rango no cruza sesiones.

Durante un boot loop los panics no quedan como eventos sueltos: mirá el `boot_loop` (`detail.panics`, `first_panic`, `last_panic`) y `logs --around <su cursor>`.

Los anchors de evento (`panic`, `boot~1`) buscan **solo en la sesión actual**. Después de un cambio de sesión (replug, `restart-session`, S3/C3 tras el flash) `--around panic` da `bad_anchor` aunque el panic exista: tomá su cursor de `events`, que cruza sesiones.

```
$ espbench events mi-board --type panic --limit 1 --json
{"ok": true, "events": [{"type": "panic", "cursor": "c:20261006_015217_10574001:760", ...}], ...}
$ espbench logs mi-board --around c:20261006_015217_10574001:760 --max-lines 80 --json
```

## Cuidar el contexto

Los logs se comen tokens. Pedí lo justo:

- **`logs` siempre con `--since`** (`boot`, `flash`, `5m`, o el `end`/`cursor` de la respuesta anterior). Sin `--since` lee la sesión entera: en una placa que corre hace días es todo el log desde que arrancó el proceso.
- `--max-lines N` (default 200; con más, cabeza + cola y la línea `… N líneas omitidas …`).
- `--grep '<regex>'` para ver solo lo que importa (no afecta el `until`).
- `--cat <categorías>` y `--level <niveles>` (separados por coma, tampoco afectan el `until`): `--cat controlador --level E` son solo los errores de Modbus. Categorías: `celular`, `controlador`, `nube`, `wifi-ble`, `sistema` (boot, ROM, panics), `ota`, `memoria`, `banco` (líneas del server) y `otros`; las de cada bench en `GET /api/log-categories` (una que no existe da `bad_request` con la lista). Niveles: `E`, `W`, `I` (incluye D y V). En un bench viejo da `unsupported`.
- `--src serial` saca las líneas del server (flash, transiciones).
- `events` antes que `logs`: un panic es un evento con `detail.reason`, sin bajar el log.

## WiFi del banco

Si el bench tiene dongle (`espbench wifi` no da `unsupported`), la red WiFi de las placas se prende por comando:

- `espbench wifi --json`: estado (`on`, `ssid`, `until`, `by`) y `clients` (cada placa conectada por nombre, IP, señal).
- `espbench wifi on [--for 1h] --json` (vence sola: default 8 h, máx 12 h) y `espbench wifi off --json`. Devuelve `events`: el cursor del cambio en cada placa, para `logs --since <cursor>` (p. ej. esperar `--until "re:Got IPv4"`).
- Es de todo el bench: prenderla hace que las placas en modo dual pasen del celular al WiFi. Si una placa está reservada por otro, `locked` (exit 6): no fuerces, avisale al usuario. Apagala al terminar.

## Errores

| exit | `error` | Qué hacer |
|---|---|---|
| 0 | — | ok |
| 1 | `bad_request`, `unexpected`, `in_use`, `unsupported` | corregí el pedido (regex, anchor de tiempo, opción); `unexpected`: reportalo. `in_use`: el valor de propiedad que querés borrar lo usa alguna placa (`message` dice cuáles): no lo saques de las placas sin preguntar. `unsupported`: ese bench es anterior a notas/propiedades: avisale al usuario que lo actualice |
| 2 | `flash_failed` | leé `error_hint` y `log_tail`; rc 2 suele ser placa que no entra en download mode: `espbench reset <dev> --bootloader` y reintentá una vez |
| 3 | `crashed` | el firmware crasheó: mirá `crash` y `lines`, después `logs --around panic`. Es un bug del firmware, no del banco |
| 4 | `timeout`, `queue_timeout` | no apareció el `until`: mirá `lines` (¿salió otra cosa?) antes de subir el `--timeout`. `queue_timeout`: `pick --wait` no consiguió placa a tiempo; avisá |
| 5 | `busy` | la placa está flasheando o sin MAC todavía: reintentá en unos segundos |
| 6 | `locked`, `reservation_lost`, `token_mismatch`, `session_expired`, `session_mismatch` | `locked`: otra persona tiene la placa. `espbench who <dev> --json`: con `reservation: true` es una reserva (vence sola: elegí otra placa o esperá); con `reservation: false` es el **lock permanente de su último flash** (no vence): elegí otra placa con `available: true`, o pedile al usuario que el dueño la suelte (`espbench release` del dueño, `python client/deploy.py --unlock` con su `.flashcfg.json`, o `espbench-admin unlock <tty>` en la Pi). "la tiene tu agente X": es de otro agente de tu mismo usuario; no la pises, elegí otra o pedile a la persona que la suelte. Nunca reintentes en loop. `reservation_lost`: tu reserva venció o la soltaron; `message` dice cuál. Si venció y nadie la tomó, `espbench reserve <dev> --json` y reintentá la escritura una vez; si la tiene otro, pará y avisá |
| 7 | `not_found`, `ambiguous`, `device_changed`, `session_down` | la placa no está o en su puerto hay otra: `espbench ls --json` y resolvé de nuevo. `ambiguous`: el mismo nombre en dos benches, elegí con `<dev>@<bench>`. `session_down`: el proceso de la placa en la Pi no corre: `espbench restart-session <dev> --json` y reintentá una vez |
| 8 | `bad_anchor`, `cursor_expired` | el anchor no existe en esta sesión (`panic` sin panics) o el cursor es de una sesión borrada: usá `session` o `5m` |
| 9 | `session_ended` | la placa se desconectó o su proceso se relanzó: `espbench ls --json`; si volvió, seguí desde `--since session` |
| 10 | `network`, `auth`, `bad_key`, `auth_config`, `forbidden` | sin conexión con la Pi, o la clave (`bad_key`: bench-master dice que la clave no vale) (`ESPBENCH_USER`/`ESPBENCH_KEY`) o el token de la API (`ESPBENCH_TOKEN`) faltan o no valen, o el rol del usuario no alcanza (`forbidden`: p. ej. forzar es de admin): avisale al usuario |
| 11 | `tests_failed` | `espbench test` corrió y fallaron tests: mirá `tests[]` (`result`, `message`, `file:line`, `log`). No es un error del banco |

Salvo el `reserve` de una reserva vencida, con exit 6 o 10 no reintentes en loop: lo resuelve una persona. Si un error llega **después** de escribir, el JSON trae lo que ya salió (`sent`, `cursor`, `job_id`): no repitas la escritura a ciegas, leé desde ese `cursor`.

## Tests en placa: `espbench test`

Corre un *test app* de Unity de ESP-IDF (`unity_run_menu()`) y devuelve el resultado **por test**:

```
espbench test <dev> --build-dir build-novus-bg95 --tags "[eventstorage]" --timeout-test 300s --junit r.xml --json
espbench test <dev> --build-dir build-novus-bg95 --list --json     # qué tests hay, sin correrlos
espbench test <dev> --no-flash --json                               # la placa ya tiene el test app
```

- Flashea el test app (cifrado como `flash`), espera el menú y corre los tests **de a uno**, con un tope por test: uno
  colgado sale `timeout`, la placa se resetea y la corrida sigue. No mandes `[tag]` al menú a mano para correr una
  tanda: un multietapa adentro la frena pidiendo la etapa.
- Los multietapa (`TEST_CASE_MULTIPLE_STAGES`) se siguen solos a través de los reinicios. Un panic se le atribuye al
  test (`result: panic`, `crash`), y la corrida sigue.
- `tests[]`: `number`, `name`, `tags`, `result` (`pass`, `fail`, `timeout`, `panic`, `ignored`, `skipped`),
  `duration_s`; las fallas traen `message`, `file`, `line` y `log` (la cola). `summary` cuenta por resultado.
- Exit 0 si pasó todo, **11 `tests_failed`** si falló alguno. Los demás códigos son del banco, como en `flash`.
- Una lectura a la Pi que no contesta se reintenta (3 veces) desde el mismo cursor. Si la Pi sigue sin contestar, la corrida
  se corta pero sale igual con lo que ya corrió: `aborted: true`, `tests[]` parcial, el JUnit de esos, y el exit del error (10 `network`).
- Al terminar la placa queda con el test app: flasheá el firmware que tenía.
- El dashboard la sigue en vivo (card "Testeando" con la barra, pestaña Tests del monitor, cada test marcado en el
  log): pasale el link a quien quiera mirarla. Los reinicios y panics de la corrida no la marcan como rota.

## Ejemplos (salidas reales, recortadas)

```
$ espbench send sim-board status --until idle:300ms --json
{"ok": true, "sent": "status", "cursor": "c:20261006_015217_10574001:607", "reason": "idle",
 "lines": ["01:52:40.533 ↪ status", "01:52:40.594 > OK uptime=12s heap=210000", "01:52:40.594 > esp> "], ...}

$ espbench send sim-board panic --until OK --timeout 5s --json        # exit 3
{"ok": false, "error": "crashed", "reason": "crash",
 "lines": ["01:52:41.356 ↪ panic", "01:52:41.408 > Guru Meditation Error: Core  1 panic'ed (LoadProhibited). ...", ...],
 "crash": {"type": "panic", "cursor": "c:...:760", "detail": {"kind": "guru", "reason": "LoadProhibited", ...}}}

$ espbench flash sim-board --verify=2s --json
{"ok": true, "status": "exitoso", "cursor": "c:...:1553",
 "verify": {"ok": true, "boot": "01:52:52.332 > rst:0xc (SW_CPU_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)",
            "boot_cursor": "c:...:1714", "window_s": 2.0, "end": "c:...:2065", "reason": "for"}}
```

Formato de línea: `HH:MM:SS.mmm <origen> <texto>`; origen `>` serial, `↪` continuación de la línea serial anterior (un prompt sin `\n`, el eco), `|` línea del server. `date` trae la fecha.
