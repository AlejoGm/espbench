# Spec — espbench v3: usuarios, agentes, master central y dashboard

Estado: **propuesta, decisiones tomadas** · sin implementar · 2026-12-02

Sale de una charla con Alejo (2026-12-01) y de una revisión de UX del código (dashboard del bench, monitor, bench-master,
CLI e infra). Las decisiones (D1–D12) se tomaron con Alejo el 2026-12-02: la lista está en §8 y cada una se cita donde
aplica. D13 y D14 se sumaron el 2026-12-02, en la misma charla. D15 (identidad por Tailscale) el 2026-12-03 y D16 (solo
Tailscale: las personas sin claves) el 2026-12-09.

> **Vigente desde D16 (§10.6):** las personas se identifican solo por Tailscale. Lo que §4 dice de claves de usuario
> (`Bearer <usuario>:<clave>`, `user`/`key` en el flash, `ESPBENCH_KEY`, el login del dashboard) y §10.5 (keyring) es
> histórico: la clave quedó solo para las cuentas de sistema de bench-master.

Base: `main` en 0.58.0, con bench-master corriendo como servicio en la sensibox
([#21 — "feat(master): run bench-master on a bench for the whole team"](https://github.com/AlejoGm/espbench/pull/21)).

---

## 1. Objetivo

1. **Saber quién es quién.** Hoy la identidad es un par `lock_user`/`lock_token` que cada uno inventa. Pasa a haber
   usuarios fijos con clave y roles, y los agentes cuelgan del usuario que los lanza (`alejo/ota-pr123`).
2. **Que las placas no queden tomadas por nadie.** Un agente que muere hoy deja la reserva hasta que vence (hasta
   24 h), y el lock del flash no vence nunca. Con sesiones con lease, lo que tiene un agente muerto se suelta en
   minutos.
3. **Benches como nodos, master como centro.** El bench sigue siendo la fuente del estado en vivo; el master (en la
   sensibox) junta la vista, **respalda logs, eventos y jobs**, libera el disco de las Pis y sirve el historial de un
   bench que está offline.
4. **Un dashboard que escala a 30+ placas** y que contesta rápido lo que se pregunta siempre: ¿hay una placa libre de
   tal tipo?, ¿qué está fallando?, ¿qué tengo yo?
5. **Ordenar las herramientas**: acciones agrupadas por riesgo, el mismo nombre para lo mismo en la UI, el CLI y la Pi.

### No objetivos

- Seguridad contra un atacante dentro de la tailnet. La amenaza que se cubre es **el error**: pisar la placa de otro,
  un agente que se olvida una reserva, una escritura anónima. El perímetro sigue siendo Tailscale + ACL
  ([docs/security.md](../security.md)).
- Un servicio único en el bench: sigue la decisión de [ARCHITECTURE §1](../ARCHITECTURE.md).
- Base de datos. Todo sigue en archivos con escritura atómica y `flock`, como hoy.

---

## 2. Estado actual (resumen)

| Tema | Hoy | Problema |
|---|---|---|
| Identidad | `lock_user`/`lock_token` libres, por cliente (`locks.py`, `protocol.LockStore`) | Cualquiera se llama `alejo`; `alejo` y `alejo-ota` no tienen relación |
| Auth de escrituras | Un `api_token` por bench, compartido (`auth.py`) | No dice quién escribió; el master reenvía escrituras anónimas a todos los benches |
| Reserva | Archivo `locks/<tty>` con TTL ≤ 24 h | Un agente muerto la deja hasta que vence |
| Lock del flash | Permanente hasta `unlock` o relanzar la sesión | Placas "tomadas" sin dueño activo |
| Agentes | Convención `<usuario>-<tarea>` (`client/agent/SKILL.md`) | No hay "mis agentes" ni "soltar todo lo de mis agentes" |
| Datos | `devices/<MAC>/` en cada Pi; `cleanup.py` y `devremote --cleanup` borran por antigüedad | Se pierde historial; si el bench se apaga, no hay nada |
| Master | Servicio en la sensibox, solo lectura de `/api/devices` + proxy | No guarda nada; si un bench cae, solo queda el último snapshot en memoria |
| Dashboard | Card de ~250 px por placa; hero de un bench en el master | No escala; la disponibilidad se cuenta a mano |

---

## 3. Fase 0 — UX y orden de herramientas

Sin dependencias: se puede hacer ya, sin tocar el modelo de usuarios. Casi todo es frontend.

### 3.1 Acciones del bench

- **Actualizar** y **Liberar espacio** dejan la fila principal y pasan a un menú `⋯ Mantenimiento` en la cabecera del
  bench (y en la del master). Hoy "Actualizar" es el único botón `accent` de la home
  (`remote/dashboard/index.html`) y es la acción más rara y la que más interrumpe.
- Reemplazar `prompt()`/`confirm()`/`alert()` de Actualizar y Liberar espacio por un **modal propio** (anda en
  celular y a través del proxy):
  - Actualizar: a qué ref va (vacía = último release, con el número), PIN actual, y **qué placas están ocupadas**
    (reservadas, flasheando, con tests corriendo) antes de confirmar.
  - Liberar espacio: la vista previa que ya existe (`GET api/bench/cleanup`), en el modal.

### 3.2 Card de placa (`EB.boardCardHtml`, bench y master)

- **Último flash** junto al firmware: `1.0.0 · alejo · hace 2 h ✓` (de `last_flash_ts/user/ok`, que
  `/api/devices` ya trae). Contesta "¿la puedo pisar?" sin abrir el monitor.
- "Reinicios N" y "Panics N" **solo si son > 0**; libera la línea para el flash.
- **Muñequito por usuario** (pedido de Alejo, 2026-12-02): un ícono y un color fijos que salen del nombre del dueño,
  para reconocer de un vistazo de quién es cada placa. Va en el lock de la card, el último flash, el badge de la
  reserva del monitor y el panel de reservas del master. Un agente (`alejo/ota`, o `alejo-ota` con la convención de
  hoy) lleva el muñequito de su dueño con un robot encima. En F1, `users.json` puede fijar `avatar` (ícono y color)
  por usuario para evitar choques.
- **Copiar** pasa a menú: nombre de la placa (`<dev>@<bench>`), `espbench flash <dev>@<bench> --verify`, y la config
  de `deploy.py` (hoy es lo único que copia, con `token` vacío).

### 3.3 Monitor (`device.html`)

- Acciones del header en tres grupos: **Reserva** (reservar · renovar · liberar · forzar) · **Placa** (reset ·
  bootloader) · **`⋯` Avanzado** (reiniciar sesión). Hoy "Sesión" (reinicia el proceso) está pegado a Reset.
- **Reset y bootloader piden confirmación si hay una corrida de tests en curso** (`d.test`).
- El toggle de tema sale del grupo de acciones de la placa.
- **Reservar y renovar desde la UI** (`POST /reserve` ya existe y renueva): 30 min / 1 h / 4 h. En F0 usa el par
  `eb.lockUser`/`eb.lockToken` que ya se recuerda; F1 lo pasa al usuario logueado.
- **Link permanente a un evento**: `device.html?tty=<tty>&at=<cursor>` abre el visor con ese contexto (el cursor y
  `/log?around=` ya existen). Botón "copiar link" y **"copiar contexto como texto"** (para pegar en un issue o en
  Slack) en el visor del evento.

### 3.4 Master (`master/dashboard/index.html`)

- La card protagonista de un bench (hero con el gráfico de reinicios de 24 h) se reemplaza por **una fila compacta por
  bench**: nombre, ubicación, online, salud en chips, versión, `⋯ Mantenimiento`. La grilla de placas sube al primer
  pantallazo. (La franja de KPIs y el resto del rediseño van en F4.)
- **Alertas clickeables**: cada una abre el monitor de la placa en ese evento (`?at=<cursor>`); "ver todas (N)" en
  vez del corte en 4.
- Sacar el rail lateral de 76 px (solo tiene logo y tema) o darle destinos reales.
- Celular: la grilla de placas antes que benches y alertas.
- Nota/propiedades/ACK: el master sigue en solo lectura (a propósito, ver `master/CLAUDE.md`), pero la card muestra
  **"editar en el bench"** como link al dashboard del bench por el proxy.

### 3.5 Detalles del bench

- La leyenda de colores de las barras no se oculta en celular: pasa a un `ⓘ` con la leyenda.
- **Selector 24 h / 7 d** para las barras (`/api/activity` acepta hasta 168 h y la UI siempre pide 24).

### 3.6 Vocabulario único

La misma acción tiene un nombre por lugar. Se fija uno y se usa en la UI, la ayuda del CLI, la Pi y los mensajes:

| Acción | UI hoy | CLI | Pi | API | **Nombre único** |
|---|---|---|---|---|---|
| Relanzar el proceso de la placa | Sesión | `restart-session` | `devremote --reset` | `/devremote-reset` | **Reiniciar sesión** |
| Entrar al bootloader | Boot | `reset --bootloader` | — | `/command/bootloader` | **Bootloader** |
| Soltar lo propio | Liberar | `release` | — | `/release` | **Liberar** |
| Soltar lo de otro | Forzar | — | `devremote --unlock` | `/unlock {force}` | **Forzar** |
| Borrar logs/jobs viejos | Liberar espacio | — | `devremote --cleanup` | `/bench/cleanup` | **Liberar espacio** |

Los endpoints y flags viejos quedan como alias; no se rompe nada.

### 3.7 CLI (`client/espbench.py`)

- `--help` agrupado por flujo: **buscar** (`benches`, `ls`, `pick`, `status`) · **usar** (`reserve`, `flash`,
  `send`, `reset`, `test`, `release`) · **mirar** (`events`, `logs`) · **etiquetar** (`note`, `props`) · **reparar**
  (`restart-session`, `ack`).
- `who` queda como alias de `status --lock`; `set` y `props` se unifican en `props` (`props <dev>` muestra,
  `props <dev> chip=esp32-s3` cambia), con `set` como alias.
- Nuevos:
  - `espbench logs <dev> --follow` (stream, como `tail -f`).
  - `espbench open <dev>`: abre el monitor de la placa en el navegador (por el master si está configurado).
  - `espbench ack <dev>`: hoy el ACK solo existe en el dashboard; un agente que provoca panics a propósito deja la
    placa en rojo para todos.
  - `espbench mine`: mis reservas y locks en todos los benches (en F1/F2 se apoya en el usuario).

### 3.8 Infra de la Pi

Hoy: `devremote` usa flags como verbos, `espbench-master` usa subcomandos, `espbench-update` flags de modo; `update.sh`
sin argumentos va a la rama del clone y `espbench-update` sin argumentos va al PIN/release. Y hay dos limpiezas
(`devremote --cleanup` y `server/cleanup.py`) con reglas distintas.

**Decidido (D2)**: un comando de administración con subcomandos, `espbench-admin`:

```text
espbench-admin status                 # = devremote --status
espbench-admin restart <tty|all>      # = devremote --reset
espbench-admin unlock <tty>           # = devremote --unlock
espbench-admin cleanup [--days N]     # una sola limpieza: la de server/cleanup.py
espbench-admin update [ref]           # = espbench-update (PIN/release); update.sh queda para desarrollo
espbench-admin master enable|disable|status
espbench-admin users add|list|reset|rm|role      # F1
```

Los scripts actuales quedan como alias y los units de systemd no cambian en esta fase.

---

## 4. Fase 1 — Usuarios fijos y autenticación

Cada bench valida solo (no le pregunta al master): si el master se cae, los benches siguen andando.

### 4.1 Archivo de usuarios

`/opt/esp/meta/users.json` (`paths.users_file()`; lo escribe el api, sfypi, como el resto de `meta/`):

```json
{
  "version": 7,
  "mode": "optional",
  "updated": "2026-12-01T10:00:00-03:00",
  "updated_by": "alejo",
  "users": {
    "alejo": {"key_sha256": "9f2c…", "role": "admin", "name": "Alejo", "avatar": {"icon": "cat", "color": 2}, "disabled": false},
    "facu":  {"key_sha256": "41ab…", "role": "user",  "name": "Facu"},
    "benchmaster": {"key_sha256": "c3d0…", "role": "archiver", "name": "bench-master (sensibox)"}
  }
}
```

- **Claves**: las genera la herramienta (`secrets.token_urlsafe(24)`, 192 bits) y se muestran **una sola vez**. Se
  guarda el sha256 (D1). Con claves aleatorias de ese tamaño no hace falta un KDF lento (pbkdf2/scrypt): no hay
  diccionario que probar, y la Pi no paga 100 ms por pedido.
- `version` sube con cada cambio: sirve para que un `push` viejo no pise uno nuevo (§4.6) y para F4.
- `mode`:
  - `optional` (default al crear el archivo): se aceptan escrituras autenticadas **y** las de hoy (par
    `lock_user`/`lock_token`, `api_token`), y las lecturas siguen abiertas. Sirve para migrar sin cortar a nadie.
  - `required`: **todo pedido** necesita usuario, también las lecturas y el WebSocket (D3, §4.5). El `api_token` queda
    solo como admin heredado (§4.7).
- Sin archivo: todo como hoy.
- Nombres: usuario `[a-z][a-z0-9-]{1,31}`; agente `[a-z0-9][a-z0-9._-]{0,47}`.

### 4.2 Credenciales en el pedido

> Para las personas, reemplazado por §10.6 (D16): `usuario:clave` solo vale para las cuentas de sistema.

HTTP:

```text
Authorization: Bearer alejo:<clave>
X-Espbench-Agent: ota-pr123          # opcional: el pedido lo hace un agente de alejo
X-Espbench-Session: 6f1c…            # F2
```

Flash (TCP, `protocol.handle_control`): el header JSON suma `user`, `key` y opcionales `agent`/`session`. Si vienen,
reemplazan a `token` + `lock_user`/`lock_token`; si no, sigue el camino de hoy (en modo `optional`).

WebSocket (`/ws/device/...`): sigue abierto para leer (§4.5).

### 4.3 Principal y dueño

El **principal** de un pedido es `usuario` o `usuario/agente`. El **dueño** es siempre `usuario`.

- Locks y reservas guardan el principal como holder. En el archivo del lock, el campo `user` es el principal y el
  `token` es el centinela `~auth` (los dos `:` siguen siendo separadores; `/` no necesita escape). Un lock heredado
  `user:token` se sigue leyendo.
- Reglas sobre una placa tomada por `H`, pedidas por `P`:

| Situación | Escribir (send, flash, reset, test) | Liberar / renovar |
|---|---|---|
| `P == H` | sí | sí |
| `P` es el dueño de `H` (alejo sobre `alejo/ota`) | sí | sí, sin forzar |
| `P` es agente del dueño `H` (`alejo/ota` sobre una de `alejo`) | sí | sí (D4: actúa como su usuario) |
| `P` y `H` son agentes hermanos (`alejo/a` vs `alejo/b`) | no (409 `locked`, "la tiene tu agente b") | no |
| Otro usuario | no (423/409, como hoy) | solo con Forzar |

- **Forzar** pasa a ser de rol `admin`, o del dueño sobre sus propios agentes (que ya no necesita forzar). Queda el
  evento `release` con `by` como hoy.
- **Sin cupo por ahora (D5).** El dashboard muestra cuántas placas tiene cada usuario (con sus agentes). Si aparecen
  peleas por placas, se agrega `max_boards` por usuario en `users.json` y un 409 `quota`; un cupo entre benches
  necesita al master (F4).

### 4.4 Roles

| Endpoint | Sin auth (`optional`) | `user` | `admin` | `archiver` |
|---|---|---|---|---|
| `GET` (estado, log, eventos, sesiones, WebSocket) | sí en `optional`, no en `required` | sí | sí | sí |
| send, command, reset, test, reserve, release, devremote-reset, flash TCP | con par (como hoy) | sí | sí | no |
| `PATCH devices/{mac}` (nota, props, ack), `POST properties/.../values` | con `api_token` | sí | sí | no |
| `DELETE properties/...`, `unlock {force}`, update, cleanup, `PATCH bench`, location | con `api_token` | no | sí | no |
| `PUT /api/users`, `GET /api/users` (sin hashes) | no | no (`GET`: sí) | sí | no |
| `/api/archive/*` (F3) | no | no | sí | sí |

`scheduler` (F4, el master): solo lee y crea o borra locks de espera (`hold`, §7.5); no escribe en placas ni reserva.

### 4.5 Lecturas

**Decidido (D3): login en todo**, bench y master, también para leer. Rige en `mode: required`; en `optional` las
lecturas siguen abiertas para no cortar a nadie durante la migración.

- CLI y agentes ya tienen la clave: la mandan en todos los pedidos, no solo en las escrituras.
- **WebSocket**: el navegador no puede poner `Authorization` en un WebSocket. El dashboard pide un ticket de un solo uso
  (`POST /api/ws-ticket` → `{ticket}`, vence en 30 s) y abre `ws/device/<tty>?ticket=<ticket>`. El CLI puede mandar el
  header.
- **Proxy del master**: reenvía `Authorization` y el `?ticket=` tal cual; el ticket lo emite el bench, no el master.
- Herramientas que leen sin usuario hoy (scripts, `tests/benchsim.py`, el `BenchCache` del master): el master usa su
  usuario `benchmaster` (§6.7), que con rol `archiver` también puede leer; el benchsim corre sin `users.json`.

### 4.6 Administración y distribución

- En la Pi: `espbench-admin users add facu [--role user]` (imprime la clave una vez), `list`, `reset`, `rm`, `role`.
  Necesita root (escribe `meta/users.json` por el mismo camino que el api).
- Desde la máquina de un admin: `espbench users push [--bench X]` sube el `users.json` local
  (`~/.config/espbench-users.json`, solo hashes) a todos los benches que encuentra el discovery, por
  `PUT /api/users` (rol `admin`). El bench lo acepta solo si `version` es mayor que la suya. `espbench users add`
  genera la clave en el cliente y actualiza el archivo local; después, `push`.
- Así la lista es una sola desde el día uno sin depender del master. En F4 la pasa a mantener el master (§7.3).
- Bootstrap: el primer admin de un bench se crea en la Pi con `espbench-admin users add <vos> --role admin`, o con un
  `push` autenticado con el `api_token` (admin heredado).

### 4.7 Compatibilidad y migración

1. Deploy con `mode: optional` y los usuarios cargados. Nada se rompe.
2. Cada uno configura `user`/`key` en el CLI y se loguea en el dashboard. Los eventos empiezan a llevar principal.
3. Cuando no queden clientes con el par viejo (el dashboard lo muestra: escrituras sin principal en los últimos 7 días),
   `mode: required`.
4. El `api_token` sigue valiendo como admin heredado (principal `admin-token`) hasta que se lo borre a mano.

`deploy.py` y los `.flashcfg.json`: `remote.user`/`remote.key` (o `~/.config/espbench.json`); si no están, sigue con
`lock_user`/`lock_token`.

### 4.8 Cliente

> Reemplazado por §10.6 (D16): el CLI no usa clave; con `ESPBENCH_USER` + `ESPBENCH_AGENT` va por Tailscale.

- `~/.config/espbench.json` (perfil): `user`, `key`. Env: `ESPBENCH_USER`, `ESPBENCH_KEY`, `ESPBENCH_AGENT`
  (`ESPBENCH_LOCK_TOKEN` queda deprecado; `ESPBENCH_USER` cambia de significado: antes era el `lock_user`).
- `espbench whoami` → principal, rol, y en qué benches la clave es válida.
- `client/agent/SKILL.md`: un agente usa la clave de su usuario y se nombra con `ESPBENCH_AGENT` (ya no inventa un par).
  El holder queda `alejo/<agente>`.

### 4.9 Dashboard

- Login inline (como la barra del token de `auth.js`): usuario + clave, guardados en `localStorage` `eb.auth` **por
  origen** (a través del master todos los benches comparten origen y la misma clave sirve en todos, porque la lista es
  la misma).
- Arriba a la derecha: `alejo ▾` (rol, salir). Sin login, las acciones de escritura invitan a entrar.
- `EBAuth.fetch` manda `Authorization: Bearer user:key`; el proxy del master ya reenvía el header
  (`master/app.py`, `_HOP` no lo filtra).
- El badge del lock muestra el principal: `🔒 alejo/ota-pr123 · vence en 40 min`.

### 4.10 Eventos

`detail.user` pasa a ser el principal; se suma `detail.auth: "user" | "pair" | "token"` para saber cómo se identificó.

### 4.11 Tests

- `tests/test_auth_users.py`: parseo del header, hash, `mode` optional/required, roles por endpoint, `version` en el
  `PUT`, usuario deshabilitado.
- Reglas de dueño de §4.3 (tabla entera, contra `locks.py` y `protocol.LockStore`).
- Flash TCP con `user`/`key` y con el par viejo.
- Proxy del master: el header llega al bench (contra el `server.api` real, como `tests/test_master.py`).
- `tests/js/`: login, `EBAuth.fetch` con usuario, badge del principal.

---

## 5. Fase 2 — Agentes con sesión y reservas

### 5.1 Sesión de agente

Una sesión es "este agente está vivo trabajando". La crea el cliente; el bench la registra al verla por primera vez.

- Id: uuid4 generado por el cliente (`espbench agent start`), en `X-Espbench-Session` (HTTP) o `session` (TCP).
- Archivo `/opt/esp/meta/sessions/<id>.json`:

```json
{"id": "6f1c…", "principal": "alejo/ota-pr123", "purpose": "OTA del PR 123", "host": "alejo-mbp",
 "created": "…", "last_seen": "…", "lease_s": 900}
```

- **Heartbeat**: cualquier pedido autenticado con esa sesión actualiza `last_seen`; además
  `POST /api/sessions/{id}/heartbeat` (lo que hace `espbench agent ping`).
- **Lease (D6)**: 15 min + 5 min de gracia. Tiene que cubrir un `idf.py build` largo sin llamadas al bench; igual es
  mucho mejor que 24 h.
- **Aviso antes de soltar (D6)**: el bench no puede llamar al agente (no inicia conexiones y el CLI no queda
  escuchando), así que avisa al **dueño humano**:
  - Vencido el lease, la sesión pasa a `stale` (sin señal) y queda así durante la gracia.
  - El master muestra una notificación del sistema al dueño (la Notification API que ya usa para alertas):
    "alejo/ota-pr123 sin señal hace 15 min: se suelta en 5 · Mantener". **Mantener** renueva la sesión
    (`POST /api/sessions/{id}/keep`, dueño o admin), como un heartbeat del humano.
  - Cada respuesta del CLI con sesión trae `session.expires_in`; el CLI avisa por stderr cuando quedan menos de 5 min.
- **Reaper** en el api (tarea cada 30 s): sesión con `last_seen + lease + gracia < ahora` → libera todos los locks con
  ese `session` y registra `release` con `reason: lease_expired`. Borra el archivo de la sesión.
- Fin explícito: `DELETE /api/sessions/{id}` (`espbench agent stop`) libera todo lo de la sesión.

### 5.2 Locks atados a la sesión

- Formato del lock: `principal:~auth:expires:mac:session` (se extiende `_EXT_RE` con un `:session` opcional).
- Una reserva hecha con sesión vence en el `expires` pedido **o** cuando muere la sesión, lo que pase primero.
- **El lock del flash deja de ser permanente**:
  - con sesión: muere con la sesión;
  - sin sesión (un humano con `deploy.py`): reserva de 4 h renovable, en vez de permanente (D7). Volver a flashear o
    reservar la renueva.
  - `esp32_tmux.sh` sigue borrando locks sin vencimiento al relanzar (solo quedan los heredados).

### 5.3 Endpoints

```text
GET    /api/sessions[?user=alejo]       # sesiones vivas + sus placas
POST   /api/sessions/{id}/heartbeat
POST   /api/sessions/{id}/keep          # "Mantener": el dueño renueva una sesión sin señal
DELETE /api/sessions/{id}               # dueño de la sesión, su usuario, o admin
POST   /api/device/{tty}/reserve        # + session, + handoff_note opcional en release
```

### 5.4 Cliente

```text
espbench agent start <nombre> [--purpose "..."]   # imprime export ESPBENCH_AGENT=... ESPBENCH_SESSION=...
espbench agent ping
espbench agent stop                               # libera todo lo de la sesión en todos los benches
espbench agents                                   # mis sesiones y sus placas, en todos los benches
espbench release --agent <nombre> | --all         # el dueño suelta lo de sus agentes
espbench mine                                     # lo que tengo yo (humano + agentes)
```

`reservations.json` (registro local del cliente) guarda también la sesión, para que `agent stop` sepa a qué benches
ir.

### 5.5 Dashboard

- **Mis placas**: pestaña fija con lo mío (yo + mis agentes). Aviso (Notification API, la del master) **5 min antes de
  que venza** una reserva mía, con "Renovar".
- **Traspaso al liberar**: al liberar, el diálogo ofrece dejar o borrar la nota ("queda con fw X, OTA a medias"). Si
  la nota es del que libera, por defecto se borra. Evita notas viejas que hoy dependen de la disciplina.
- **Panel de reservas** (master): por usuario, con sus agentes anidados, placas, estado de la sesión (vivo / sin señal
  hace N min / se suelta en M) y "Soltar todo" para el dueño.

### 5.6 Tests

Reaper (con reloj inyectado), lock con sesión, flash con sesión, `agent stop` en varios benches (bench falso por ASGI),
reglas de hermanos, cupo.

---

## 6. Fase 3 — Archivo en el master

### 6.1 Principios

- **Pull, nunca push.** El master le pide al bench por el 8080, que la ACL de [docs/security.md](../security.md) ya
  permite (`tag:benchmaster → tag:bench tcp:8080`). Un bench que empuje necesitaría una regla `tag:bench → master` y
  rompe "un bench no inicia conexiones".
- El bench **no sabe** que existe un master: expone su archivo y acepta acks. Si el master no está, nada cambia.
- **Lo que se ve en vivo y lo que lee un agente sale siempre de la Pi**, del archivo que se está escribiendo, que el
  archivo nunca toca ni borra. Respaldar no puede romper una prueba en curso.
- **Todo se guarda por MAC**: si una placa pasa de un bench a otro, su historial sigue siendo uno.

### 6.2 Sesiones partidas en segmentos (D12)

Hoy una sesión de log dura lo que vive el proceso de la placa: rota solo al reiniciar la sesión o la Pi. Una placa
puede pasar semanas con un único `output.log` que la Pi no puede borrar aunque el master ya lo tenga.

- `DeviceLog` parte la sesión en **segmentos**: al cambiar el día o al pasar 50 MB, cierra el segmento y abre otro.
  `output.log` sigue siendo el que se escribe; los cerrados quedan como `output_<sesión>_<n>.log` (el último segmento de
  una sesión que termina sigue rotando a `output_<sesión>.log`, como hoy, para no romper lectores).
- El cursor lleva la sesión, el segmento y el offset dentro del segmento. Un cursor de hoy (sin segmento) se lee como
  segmento 0. `/log`, `/events?since=` y el WebSocket recorren segmentos dentro de la misma sesión.
- El header de sesión se repite al abrir cada segmento (`segmento N de la sesión X`), para que cada archivo se entienda
  solo.
- Tests: rotación por tamaño y por día con reloj inyectado, cursores que cruzan segmentos, el tail del WebSocket que no
  pierde ni duplica líneas al rotar.

### 6.3 Qué se respalda

| Qué | Dónde en la Pi | Cómo |
|---|---|---|
| Sesiones y segmentos cerrados | `devices/<MAC>/output_<sesión>[_<n>].log` | Inmutables: una vez, con sha256 |
| Segmento en curso | `devices/<MAC>/output.log` | Solo crece: incremental por offset (§6.6) |
| Eventos | `devices/<MAC>/events.jsonl` | Solo crece: incremental por offset |
| Jobs terminados | `devices/<MAC>/jobs/job_*/` | `job.log`, `result.json` y `firmware.elf` (D8) |
| Metadatos | `devices.json`, `meta/properties.json`, nota/props | Snapshot diario |

**Binarios (D8).** Al terminar un flash, la Pi **borra los bins y el `artifact.zip`** del job: no sirven después del
flash (si se quiere volver atrás, se manda otro firmware) y son propiedad intelectual en una máquina que puede estar en
un cliente. Queda `current.elf` mientras sea el firmware actual, para decodificar backtraces en vivo. El master archiva
el `.elf` de cada flash: con eso se decodifican los backtraces de sesiones viejas desde el historial. Esto resuelve el
pendiente "no guardar bins tras el flash" de [docs/security.md](../security.md). El borrado de bins no depende del
master: entra en F3 aunque no haya archivo.

### 6.4 API del bench (rol `archiver` o `admin`)

```text
GET  /api/archive/manifest?since=<seq>
     → {"seq": 812, "items": [{"path": "devices/AABB…/output_20261130_101500_3.log", "kind": "segment",
                               "size": 52428800, "mtime": …, "sha256": "…"}, …]}
GET  /api/archive/file?path=<path>                  # solo paths del manifest (lista blanca por regex)
GET  /api/archive/tail?path=<path>&offset=<bytes>   # output.log o events.jsonl de una placa, desde offset
POST /api/archive/ack  {"items": [{"path": "...", "sha256": "..."}]}
```

- `seq` y los sha256 se calculan una vez, al cerrar el archivo, y se guardan en `meta/archive_index.json` (la Pi no
  rehashea todo en cada manifest).
- Si el segmento en curso rotó desde el último `tail`, el bench contesta `rotated: true` y el path del segmento
  cerrado; el master lo baja entero por `file` y retoma el nuevo `output.log` desde 0.
- Ack en `meta/archive_acked.json`: path → sha256 + cuándo.

### 6.5 Limpieza en la Pi (D9)

`server/cleanup.py` suma la política del archivo:

- **Con ack, se borra enseguida**, salvo dos cosas que la Pi conserva siempre: el archivo que se está escribiendo y
  **el último cerrado** (sesión o segmento). Así un agente que acaba de reiniciar la sesión todavía lee el boot que
  falló sin pasar por el master.
- Sin ack → como hoy (manual, por días).
- Disco > 90 % → borra lo más viejo aunque no esté respaldado, y deja un evento `cleanup` con `unarchived: true`.
- El borrado por ack lo dispara el propio `POST /api/archive/ack` (no espera un timer).
- `devremote --cleanup` pasa a llamar a `cleanup.py` (§3.8: una sola limpieza).

### 6.6 Master: cuándo pide (D10)

Hilo `Archiver` en `master/` (al lado de `BenchCache`). Para no cargar a la Pi:

- **Sesión viva sin novedades**: el segmento en curso y los eventos se piden **cada 1 h**.
- **Con novedades**: si en `/api/devices` o `/api/activity` (que el master ya mira cada pocos segundos) aparece un
  panic, un reset, un boot loop o un flash, se pide esa placa enseguida, **como mucho una vez cada 10 min** por placa.
- Sesiones y segmentos cerrados: apenas aparecen en el manifest.
- Siempre: **un archivo por vez por bench**, con tope de **1 MB/s**, y en pausa en un bench mientras alguna de sus
  placas está flasheando o corriendo tests.
- Bench offline: se reintenta con backoff; al volver, retoma por offset y por `seq`.

### 6.7 Master: dónde guarda

En `/opt/esp/archive/` (`--archive-dir`):

```text
archive/
├── devices/<MAC>/
│   ├── sessions/<bench>__output_<sesión>[_<n>].log.gz
│   ├── live/<bench>__output.log     # copia incremental del segmento en curso
│   ├── events/<bench>.jsonl
│   ├── jobs/<bench>__job_<id>/      # job.log, result.json, firmware.elf
│   └── meta.json                    # último bench, nombre, props, nota
└── benches/<bench_id>/              # devices.json, properties.json (snapshots), estado del archiver
```

- Retención: **180 días** en gzip, a confirmar después de medir el disco de la sensibox (`/api/bench/health` ya lo da)
  y cuánto log genera un bench por día. Esa medición es el primer paso de F3.
- `GET /api/archive/status` en el master: tamaño, último pull por bench, pendientes.
- Credencial: usuario `benchmaster` (rol `archiver`) en `users.json`; su clave va en `/opt/esp/master.conf` de la
  sensibox (root 600).

### 6.8 Tests

Manifest y lista blanca (path traversal), ack con sha256 distinto (no cuenta), `tail` por offset con rotación en el
medio, cleanup con acks (nunca el archivo en curso ni el último cerrado), disparo por evento con el límite de 10 min,
pausa durante un flash, archiver contra un bench real por uvicorn (como el punta a punta de `tests/test_master.py`),
bench que se cae a mitad de un archivo.

---

## 7. Fase 4 — Master como autoridad y dashboard v3

### 7.1 Historial de un bench offline

Si el bench no contesta, el proxy del master sirve desde el archivo las lecturas de historial con la misma forma de
respuesta: `/bench/<n>/api/board/{key}/events`, `/log`, `/api/device/{tty}/sessions`, `/jobs`. Header
`X-Espbench-Source: archive` y un aviso en el monitor ("bench offline: historial respaldado hasta las 14:32").
`events.py` y `logrange.py` trabajan sobre paths: se reusan apuntándolos al directorio del archivo (hoy toman la base
de `ESP_BASE` en cada llamada; hace falta pasarla como parámetro).

Además: **un endpoint por MAC** en el master (`/api/board/<MAC>/history`) que junta todos los benches por los que pasó
la placa.

### 7.2 Dashboard v3 (master; en el bench, lo que aplique)

- **Franja de KPIs** que filtran: en línea / total, libres, reservadas, con problemas, benches caídos. Reemplaza las
  pestañas.
- **Matriz de disponibilidad** chip × conectividad, `libres/total` por celda (verde / ámbar / rojo); click filtra. Libre
  = el criterio de `boardFree` (el mismo que `pick`).
- **Mapa de calor** de 24 h / 7 d: una fila por placa, una columna por hora, color del peor evento; ordenado por
  problemas; las sanas colapsadas.
- **Vistas Cards / Tabla / Calor**: la tabla es densa, una fila por placa, columnas ordenables (estado, bench, chip,
  firmware, último flash, lock, uptime, panics).
- **Panel de reservas** (§5.5) con la cola (§7.5).
- **Modo TV** (`?tv=1`): KPIs + mapa de calor, letra grande, sin interacción.
- En el bench: KPIs, mapa de calor y vistas. La matriz y las reservas suman en el master.

### 7.3 Usuarios desde el master

El master tiene el `users.json` canónico y lo empuja (`PUT /api/users`) a cada bench al cambiar y cada 10 min (un
bench que estuvo offline se pone al día solo). `espbench users push` pasa a hablar con el master. Los benches siguen
validando con su copia local.

### 7.4 Login en el master

Por D3 el master pide login también para leer, y eso **no puede esperar a F4**: sus endpoints propios
(`/api/devices`, `/api/benches`) muestran los datos de todos los benches. Desde F1:

- el master recibe el mismo `users.json` que los benches (`espbench users push` lo incluye como destino) y valida con
  esa copia cuando algún bench está en `mode: required`;
- su `BenchCache` lee los benches con el usuario `benchmaster` (rol `archiver`, que puede leer todo);
- el guard de Host/Origin se queda.

En F4 la copia del master pasa a ser la canónica (§7.3).

### 7.5 Cola de espera

Cubre [#11 — "Placas para suites de test: preferencia, cola de espera y correr la suite en el banco"](https://github.com/AlejoGm/espbench/issues/11)
y se cruza con [#10 — "espbench test --pick: elegir la placa cruzando las etiquetas del test con las propiedades del banco"](https://github.com/AlejoGm/espbench/issues/10).

- La cola vive en el master (abarca todos los benches): `POST /api/queue {filter: "chip:esp32-s3 conectividad:lte",
  ttl_s, session}`.
- **Retener y reclamar (D11).** Al liberarse una placa que cumple, el master no la reserva ni guarda claves de
  usuarios: pone un **lock de espera** (`hold`) a nombre del primero de la cola y le avisa. El cliente la reclama con su
  propia clave.
  - `hold`: un tipo de lock nuevo, con el principal que espera y un vencimiento corto (5 min). Nadie más puede
    reservarla ni escribirle mientras dura; el principal que espera (o su usuario) la convierte en su reserva con
    `POST /reserve`.
  - Para ponerlo, el master usa un rol `scheduler` que **solo** puede crear y borrar `hold` (no escribe en la placa
    ni reserva). Queda el evento `hold` con el principal y "por la cola".
  - Si nadie la reclama a tiempo, el `hold` vence y pasa al siguiente de la cola.
  - Aviso: `espbench pick --wait` hace long-poll al master y reclama solo; a un humano, notificación del master con
    "Tomarla".
- `espbench pick --wait` usa la cola.

### 7.6 Más features (backlog priorizado)

| Feature | Datos que ya existen | Esfuerzo |
|---|---|---|
| **Panics agrupados por firma** ("LoadProhibited ×37, primero/último") y comparar placas con el mismo firmware: ¿es mi código o la placa? | `detail.reason/kind` de los eventos, `fw_version` | M |
| **Placas flaky**: panics o boot loops con varios firmwares y usuarios distintos → sugerir `estado=roto` | eventos + jobs | M |
| **Diff entre dos sesiones o boots** (el bueno y el malo) | sesiones de log | L |
| **Uso por usuario y por placa** (horas reservadas, flasheos) | eventos `reserve`/`release`/`flash` con principal | S |

### 7.7 El master sirve la UI; la Pi, solo datos (D13)

El master pasa a ser **el host de lo visual**: sirve con sus propios archivos el home de cada bench y el monitor
(`/bench/<n>/`, `/bench/<n>/device.html` y sus `.js`/`.css`), y **proxea solo los datos**: `/bench/<n>/api/*` y
`/bench/<n>/ws/*`. Hoy el proxy trae también el HTML del bench, así que cada bench muestra la UI de su propia versión.

- **Una sola UI para todos los benches**: actualizar la sensibox actualiza lo que se ve de todos, sin esperar el
  update de cada Pi. Iterar la UI (F0, dashboard v3) se prueba y se despliega en un solo lugar.
- **La carga no cambia**: los estáticos pesan nada y la API y el WebSocket ya pasan hoy por el proxy. La sensibox (una
  PC x86) aguanta de sobra: 50 placas con log charlatán son ~50 KB/s.
- **La Pi sigue siendo la que hace cumplir**: locks, usuarios (F1), flash y captura serie quedan en la Pi. El CLI y
  `deploy.py` le pueden seguir hablando directo, y las reglas valen igual.
- **La Pi conserva su dashboard en el 8080 como respaldo** para cuando el master o el enlace se caen (son los mismos
  archivos; no cuesta mantenerlo).
- **UI nueva contra API vieja**: con una sola UI, cada bench puede tener otra versión de la API. La UI detecta qué
  soporta cada bench en vez de asumir (ya se hace con `EB.metaSupported`, el 404 de `/api/properties` y "bench
  viejo"). Para no seguir adivinando por 404, `/api/version` suma `features: ["props", "wifi", "test", ...]`. Los
  cambios de la API son aditivos.
- Implementación: en `master/app.py`, antes del proxy, una ruta `/bench/{name}/{file}` que sirve de
  `remote/dashboard/` del clone del master los archivos de una lista blanca (`index.html`, `device.html`, `*.js`,
  `*.css`); el resto sigue al proxy. Tests: el HTML sale del master aunque el bench tenga otro, `api/` y `ws/` siguen
  yendo al bench, un archivo fuera de la lista va al proxy.
- Se puede hacer en cualquier momento después de F0; no depende de F1–F3.

### 7.8 El master como app única (D14)

Hoy, para configurar un bench hay que entrar al master y saltar al dashboard de esa Pi. Con D13 el master ya sirve
la UI: pasa a ser **una sola app con navegación propia** y nadie necesita entrar a una Pi.

- **Menú lateral fijo**:
  - **Placas**: la grilla de todas (inicio). El dashboard v3 de §7.2 es esta página.
  - **Benches**: la lista y una página por bench con pestañas **Resumen** (salud, versión, ubicación), **Placas**
    (las de ese bench), **WiFi del banco**, **Propiedades** (el catálogo de ese bench) y **Mantenimiento**
    (actualizar, liberar espacio). Todo lo que hoy se configura en el dashboard de la Pi pasa acá.
  - **Reservas**: el panel por usuario con sus agentes (§5.5, cola de §7.5).
  - **Alertas**: la lista completa, cada una con link al evento.
  - **Ajustes**: usuarios (F1), notificaciones, tema.
- **El monitor abre adentro de la app**, con migas (`Benches › sensibox › lte-02`) y "volver" a donde estabas.
- **Nota, propiedades, ACK y reservas se editan desde el master.** Deja de ser solo lectura: con F1 hay un login y las
  escrituras van al bench por el proxy (que ya reenvía `Authorization`); el catálogo para editar una placa es el de
  su bench. Antes de F1 vale el token de cada bench que `auth.js` ya guarda por ruta.
- **URLs**: `/` (placas), `/benches`, `/benches/<n>`, `/benches/<n>/<tty>` (monitor), `/reservas`, `/alertas`,
  `/ajustes`. Siguen siendo páginas HTML sin build, con un `nav.js` compartido para el menú y las migas.
- **Código compartido**: la cabecera del bench (ubicación, WiFi, mantenimiento, liberar espacio) sale de
  `remote/dashboard/index.html` a un módulo `bench.js`, que usan la página del bench en el master y el dashboard de
  respaldo de la Pi (las mismas piezas sin el menú lateral).
- Reusa F0 tal cual (modales, menú de Mantenimiento, muñequitos, rango 24 h / 7 d). Va después de D13.

---

## 8. Decisiones (Alejo, 2026-12-02)

| # | Tema | Decisión | Sección |
|---|---|---|---|
| D1 | Hash de la clave | sha256 de una clave aleatoria de 192 bits, sin KDF | §4.1 |
| D2 | Comando de administración en la Pi | `espbench-admin` con subcomandos, los actuales como alias | §3.8 |
| D3 | Lecturas | **login en todo** (bench y master, también leer y el WebSocket) en `mode: required` | §4.5, §7.4 |
| D4 | Agente sobre una placa de su usuario | **todo**, como si fuera el usuario (también liberar y renovar); entre hermanos, nada | §4.3 |
| D5 | Cupo por usuario | **sin cupo por ahora**; solo se muestra cuántas tiene cada uno | §4.3 |
| D6 | Lease de sesión | 15 min + 5 de gracia; al vencer, **notificación del master al dueño** con "Mantener" | §5.1 |
| D7 | Lock del flash de un humano sin sesión | reserva de 4 h renovable | §5.2 |
| D8 | Binarios | **la Pi borra bins y `artifact.zip` al terminar el flash**; el master archiva solo el `.elf` de cada flash; sin "volver al firmware anterior" | §6.3 |
| D9 | Limpieza en la Pi | **con ack se borra enseguida**, salvo el archivo en curso y el último cerrado | §6.5 |
| D10 | Cuándo pide el master | sesión viva: cada 1 h; con panic, reset, boot loop o flash: enseguida, como mucho cada 10 min por placa; un archivo por vez, 1 MB/s, pausa durante flash o tests. Retención 180 días a confirmar midiendo | §6.6, §6.7 |
| D11 | Cola de espera | el master pone un **lock de espera** (`hold`, 5 min) y avisa; el cliente la reclama con su clave. Rol `scheduler` que solo maneja `hold` | §7.5 |
| D12 | Sesiones que no terminan | **partir en segmentos** por día o 50 MB | §6.2 |
| D13 | Quién sirve la UI | **el master** (sensibox), para todos los benches; la Pi solo provee datos y hace cumplir las reglas, y guarda su dashboard como respaldo | §7.7 |
| D14 | Cómo se navega | **el master es una app única** con menú lateral (placas, benches con su configuración, reservas, alertas, ajustes); el monitor abre adentro; nota/props/ACK/reservas se editan desde el master | §7.8 |
| D15 | Identidad de las personas | **por Tailscale**, no por claves: la persona sale del whois de la IP (o de los headers de `tailscale serve` en el propio nodo); "Pedir acceso" con aprobación de un admin en el master; **el master es el dueño de users.json** y lo reparte; la clave queda para el CLI y los agentes, guardada con keyring (2026-12-03, "mandale mecha") | §10 |
| D16 | Claves de personas | **solo Tailscale**: las personas no tienen clave (ni el CLI, ni los agentes, ni el dashboard); la clave queda solo para las cuentas de sistema de bench-master (2026-12-09, "eliminar autenticacion con pass, solo debe ser con tailscale") | §10.6 |

---

## 9. Orden y dependencias

```text
F0 UX y orden ─────────────────────────────────────────────┐ (independiente)
F1 Usuarios y auth ──► F2 Sesiones y reservas ──┐           │
                  └──► F3 Archivo en el master ─┴──► F4 Master autoridad + dashboard v3
```

- F0 y F1 pueden ir en paralelo (tocan archivos distintos salvo `auth.js` y el badge del lock: F0 primero).
- F3 necesita de F1 solo el rol `archiver`; puede ir antes que F2. Dentro de F3, primero: medir disco y volumen de log,
  borrar bins al terminar el flash (D8) y los segmentos (D12); después el archiver.
- El master como host de la UI (§7.7, D13) va cuando quiera después de F0: es chico y no depende del resto. La app
  única (§7.8, D14) va después de D13; editar desde el master con usuarios necesita F1.
- El login del master (§7.4) va con F1, no con F4: con `mode: required` en los benches, el master no puede quedar
  abierto.
- Cada fase: PR propio, tests en host (`pytest tests/`, `tests/js/`), y lo que solo se prueba en la Pi va a
  `docs/PI_CHECKLIST.md`. Al cerrar cada una, actualizar `docs/ARCHITECTURE.md` (el contrato vigente) y dejar este
  documento como histórico, como `agents-cli.md`.

---

## 10. Identidad por Tailscale, pedir acceso y el master dueño de users.json (D15)

Decidido el 2026-12-03 con Alejo ("mandale mecha"). Sale de la puesta en marcha real: los users.json v12 de sensibox,
sensipi04 y sensipi05 quedaron con claves que nadie tiene, y el dueño no quiere que las personas manejen claves.

### 10.1 Quién es cada pedido

- La tailnet ya sabe quién es cada uno. Sin `Authorization`, la persona detrás del pedido sale de Tailscale
  (`remote/server/tsid.py`, lo usan el api del bench, el flash TCP y el master):
  - pedido que llega del **propio nodo** (el par es 127.0.0.1 / ::1 o una IP de Tailscale del propio equipo): es
    `tailscale serve`, que agrega `Tailscale-User-Login` y `Tailscale-User-Name`. **Solo** desde el propio nodo: un
    miembro que le pega directo al 8090 podría mandarlos inventados (test);
  - pedido desde **otra IP de la tailnet**: `whois` al tailscaled local (LocalAPI por su socket,
    `GET /localapi/v0/whois?addr=<ip>`; si no, `tailscale whois --json <ip>`), con cache de 60 s por IP;
  - un nodo **con tag** (los benches, la sensibox) no es una persona: sin identidad, sigue con claves;
  - whois que falla o sin tailscaled: sin identidad, todo como antes (claves). `ESPBENCH_TAILSCALE_ID=off` lo apaga.
- La persona se busca en users.json: cada usuario puede tener `tailscale: ["login@dominio", ...]`. La clave pasa a ser
  opcional (un usuario sin clave solo entra por Tailscale). Un login no puede ser de dos usuarios.
- Agentes, sin cambios: `X-Espbench-Agent` → `usuario/agente`, también con la identidad de Tailscale.
- **Pedidos que el master proxea**: el bench ve la IP del master (con tag). El master se autentica con su credencial
  y agrega `X-Espbench-On-Behalf: <usuario>` (el agente viaja en su header); el bench lo acepta **solo** del rol
  `master` (nuevo). El proxy no pasa `X-Espbench-On-Behalf` ni los `Tailscale-User-*` que mande un navegador: si el
  bench corre en el mismo equipo que el master, los tomaría como de `tailscale serve`.

### 10.2 Roles

`master` (nuevo, el usuario `benchmaster` del master): lee como `archiver`, puede reemplazar users.json
(`PUT /api/users`) y mandar On-Behalf. No es admin de placas (no escribe en ellas ni fuerza).

### 10.3 Pedir acceso

- En el master: `POST /api/access/request {user?, note?}` (necesita identidad de Tailscale; usuario propuesto
  validado, por defecto la parte local del login), `GET /api/access/requests` (admin),
  `POST /api/access/requests/{id}/approve {role, user?}` y `/reject`. Pendientes en `access_requests.json`, al lado
  del users.json del master. `GET /api/whoami` dice la persona (`tailscale`) y su pedido (`request`).
- Al aprobar: el usuario entra al users.json del master con su login y **sin clave**, `version+1`, y se reparte.
- UI: primera visita sin usuario → panel "Hola, <nombre> — te vemos por Tailscale como <login>" con el usuario
  propuesto y "Pedir acceso"; pendiente, se actualiza solo y entra directo al aprobarse. Los admins reciben un aviso
  (`EBApp.notify`) por pedido nuevo y lo aprueban (con rol) o rechazan en Ajustes → Usuarios, donde también ven los
  usuarios con sus logins, cambian el rol, borran, regeneran la clave (se muestra una vez, con `espbench login
  <usuario>` y cómo guardarla a mano en Mac / Windows / Linux) y pasan de optional a required.
- CLI: `espbench register [usuario] [--wait]` (por el master, `ESPBENCH_MASTER`).

### 10.4 El master dueño de users.json (adelanta §7.3)

- La copia del master es la canónica. Cada cambio (aprobar, rol, borrar, clave, modo, `PUT /api/users` de un admin)
  la empuja a todos los benches online con la credencial de rol `master`; cada 10 min reconcilia (bench con una
  versión menor, o sin users.json → push). Un bench con una versión mayor (sus v12 de antes): el master sube la suya
  por encima y reparte.
- Al arrancar, el master se asegura su propio usuario (`benchmaster`, rol `master`, con el hash de la clave de
  `--users-key-file`; `espbench-master enable` la crea una vez) y, con `--admin <login>` (`ADMIN=` en
  `bench-master.conf`), un admin por ese login de Tailscale.
- `espbench users push` sube al master (que reparte); `--direct`, a cada bench como antes.
- **Adopción por el tag del master** (0.64.0, 2026-12-03): un bench con un users.json que no tiene ningún usuario de
  rol `master` (los v12 de antes de D15) no conoce la credencial del master. Igual acepta su `PUT /api/users` si:
  1. el pedido viene de **otro** equipo de la tailnet con `tag:benchmaster` (whois de la IP, `tsid.node`; el tag ya
     está en la ACL de `docs/security.md` y solo lo pone un admin de la tailnet — `tagOwners: autogroup:admin` —, así
     que un miembro no se lo puede dar a su Mac);
  2. el Bearer es un usuario de rol `master`, habilitado, **del archivo que llega**, con su clave;
  3. la versión es mayor que la del bench (como todo PUT: una menor da `stale_version` y el master sube la suya por
     encima y vuelve a mandar).

  Con eso el master entra al users.json del bench y lo que sigue (lecturas por el proxy, On-Behalf, pushes) va por la
  vía normal. La adopción es **una sola vez**: un users.json que ya tiene un usuario de rol `master` (aunque esté
  deshabilitado, que es la forma de desatar un bench del master) solo acepta la clave de ese usuario. No vale desde el
  propio nodo (loopback o su IP: cualquier proceso local llegaría así) ni con el whois caído. `ESPBENCH_MASTER_TAG`
  (env del api) cambia el tag; `off` la apaga. `/api/version` suma `master-adopt`.

  Por qué el tag y no un token de adopción de un solo uso: el token lo tendría que generar o aprobar un admin del
  bench, y los benches con users.json v12 justamente no tienen un admin que pueda entrar (claves que nadie tiene); el
  tag no necesita a nadie en la Pi, usa un control que la tailnet ya tiene (solo los admins de Tailscale ponen tags)
  y no agrega estado ni configuración en el bench. Fijar el nombre del nodo del master en cada bench sería otro paso
  manual por Pi y un nombre lo elige el dueño del equipo; el tag no.
- **Bootstrap a mano** (sin el tag en el equipo del master, un bench anterior a 0.64.0, o el bench de la propia
  sensibox, que el master ve como el propio nodo): copiar el users.json del master (`/opt/esp/meta/master-users.json`
  de la sensibox) e importarlo sin mirar la versión: `sudo espbench-admin users import /tmp/master-users.json`. Un
  bench sin users.json (y sin api_token) lo acepta solo (bootstrap con el usuario master del archivo que llega). Los
  benches viejos (anteriores a F1) contestan 404 y quedan como "actualizalo".

### 10.5 La clave en el CLI: keyring (reemplazado por §10.6: ya no hay claves de personas)

- `espbench login <usuario>` pide la clave sin eco y la guarda en el almacén seguro del sistema con la librería
  `keyring` (Llavero en Mac, Administrador de credenciales en Windows, Secret Service en Linux); sin keyring, en
  `~/.config/espbench.json` (600). El usuario va siempre al archivo. La config lee la clave de keyring cuando hay
  usuario y no hay clave.
- `keyring` es opcional (`client/install.sh` la instala si puede). Con un bench o un master que te reconoce por
  Tailscale, el CLI no necesita clave: con `ESPBENCH_USER` (o `user` en el perfil) y sin clave ni `lock_token`,
  manda el agente y la sesión y el bench sabe quién es.

### 10.6 Solo Tailscale: las personas sin claves (D16, 2026-12-09)

Pedido de Alejo: "eliminar autenticacion con pass, solo debe ser con tailscale". Sale de un incidente: una clave
inválida en `~/.config/espbench.json` hacía que el CLI la mandara en vez de dejar que el bench reconociera a la persona
por Tailscale, y todos los benches contestaban `auth`. Con solo Tailscale no puede pasar.

```mermaid
flowchart LR
    P[persona o su agente<br/>ESPBENCH_USER + ESPBENCH_AGENT] -- sin Authorization --> B[bench]
    B -- whois de la IP --> T[(tailscaled)]
    M[bench-master<br/>nodo con tag] -- "Bearer benchmaster:clave<br/>+ X-Espbench-On-Behalf" --> B
    X[persona con<br/>Bearer usuario:clave] -. 401: es por Tailscale .-> B
```

- **Quién tiene clave**: solo las **cuentas de sistema** (`common.SYSTEM_ROLES`: `master`, `archiver`, `scheduler`).
  Son bench-master y sus partes: corren en nodos con tag, que Tailscale no identifica como persona, así que sin clave
  no tendrían cómo autenticarse. Una persona (`user`, `admin`) nunca tiene clave.
- **Bench** (`auth.py`, `protocol.py`): un `Authorization: Bearer <usuario>:<clave>` de una persona es 401 `auth` con un
  mensaje que dice que es por Tailscale (`auth.TAILSCALE_ONLY`), aunque la clave haya sido la suya y aunque Tailscale
  la reconozca. En el flash TCP, `user`/`key` en el header se rechazan (`unauthorized`). `mode: required` pide la
  persona de Tailscale (o una cuenta de sistema, o el `api_token`). El bootstrap del `PUT /api/users` sin users.json
  lo hace bench-master con su clave o un admin del archivo que llega, por Tailscale. `/api/version` suma la feature
  `tailscale-only`. Un agente con nombre inválido por Tailscale es 400 (antes la persona quedaba anónima).
- **users.json**: las personas no llevan `key_sha256`. Un archivo de antes con hashes de personas se lee igual:
  `common.validate_users_doc` los descarta (la próxima escritura sale sin ellos). Una persona sin login de Tailscale
  queda en el archivo pero nadie puede ser ella. `reset` solo para cuentas de sistema; pasar una a rol de persona le
  saca la clave.
- **Master**: `MasterUsers.verify` acepta solo cuentas de sistema; sin `reset-key` (ni de admin ni del perfil); el
  perfil y Ajustes → Usuarios no crean ni muestran claves; el bootstrap de su `PUT /api/users` sin copia lo hace un
  admin del archivo que llega, por Tailscale. `GET /api/whoami` con una clave de persona sigue dando 401 `bad_key`
  con quién sos por Tailscale.
- **Dashboard** (`auth.js`): no hay login de usuario y clave. Quién soy lo dice `api/whoami` sin Authorization. Una
  clave guardada de antes (`eb.auth`) se borra al cargar, con un aviso. Si nadie te reconoce, la barra explica que se
  entra desde la tailnet (o pidiendo acceso). El token de la API de un bench sin usuarios sigue igual.
- **CLI** (`espbench_lib.Config`): con `ESPBENCH_USER` (o `user` en la config) todo va por Tailscale —lecturas,
  reserva, send, flash TCP, release— sin Authorization, con `X-Espbench-Agent`/`X-Espbench-Session`. Una `key`
  (`ESPBENCH_KEY`, la config, un perfil, el `.flashcfg.json`) se ignora con un aviso por stderr, una vez, sin mostrarla.
  Se fueron `espbench login`, el llavero (`keyring`) y el par derivado de la clave. `register` sigue (pide acceso en el
  master por Tailscale). `users add` de una persona pide `--tailscale <login>`.
- **Lo que queda igual**: la identidad por Tailscale (§10.1), el rol `master` y `X-Espbench-On-Behalf`, la adopción de
  users.json por `tag:benchmaster` (`auth.adopt_by_master`: usa la clave de la cuenta `master`, que es de sistema), el
  `api_token`
  (admin heredado) y el par `lock_user`/`lock_token` de los `.flashcfg.json` viejos y `deploy.py` (para un bench sin
  users.json; con usuarios, el bench reconoce a la persona por la IP y el par no cuenta).

**Decisiones de la implementación** (las tomó el agente; Alejo las puede revertir):

- Las cuentas de sistema conservan la clave. Alternativa descartada: identificar a bench-master por su nodo de
  Tailscale (tag), que cambia cómo se aprovisiona el master y la ACL, y no era el pedido.
- Con usuario, el CLI **no** manda el token de la API (`ESPBENCH_TOKEN`): un token viejo hacía pasar a la persona por
  `admin-token` o daba `auth` en todos los benches, el mismo incidente que la clave. Un bench sin users.json y con
  token queda sin escrituras para quien tiene `ESPBENCH_USER` (hoy no hay ninguno así; `ESPBENCH_USER` vacío lo
  resuelve).
- `ESPBENCH_USER` prende el modo Tailscale aunque haya un par (`lock_token`, típico del `.flashcfg.json` de un
  proyecto). Antes el par lo apagaba y el pedido salía sin agente ni sesión.
- `espbench whoami` avisa cuando `ESPBENCH_USER` no es el usuario que Tailscale reconoce.
- El archivo del bench (`/api/archive/*`) sigue siendo de cuentas de sistema y del `api_token`: un admin persona ya no
  lo lee con su clave (no la tiene) y no se agregó la vía por Tailscale, porque solo lo usa el master.

---

## 11. Perfil de usuario y preferencias (2026-12-03)

Pedido de Alejo: "mejorar el perfil usuario y que se puedan modificar los avatares y config del perfil". Implementado
en `master/profile.py` y `master/dashboard/perfil.html` (0.63.0).

- **Página `/perfil`** en el master (desde el chip de usuario del pie del menú → "Mi perfil", o Ajustes): avatar (grilla
  de íconos y 8 colores, vista previa grande y la de un agente suyo con el robot, "Volver al automático"), nombre para
  mostrar, la cuenta en solo lectura (usuario, rol, logins de Tailscale, cómo entró), mis placas y mis agentes con
  sesión, **Generar clave** self-service (se sacó con D16, §10.6) para el CLI o agentes fuera de Tailscale (se muestra una vez con las
  instrucciones de `espbench login` y Mac / Windows / Linux) y las preferencias.
- **Avatar y nombre** van a users.json (`name`, `avatar: {icon, color}`): version+1 y se reparten a los benches como
  cualquier cambio (§10.4). El ícono se valida contra una lista (los 22 del automático —que no cambian: el hash de
  todos depende del orden— y 28 más de Tabler 3.19; nunca el robot, que marca a un agente) y el color es 0–7.
  `EB.userAvatar` usa el de users.json antes que el hash, en el master y en el dashboard de respaldo de cada Pi.
- **Preferencias** (tema, vista de Placas, rango, agrupar, avisos y cuáles: panics, boot loops, tests que fallan, sin
  log, benches caídos, solo mis placas): siguen al usuario entre equipos. **No** van a users.json (no le importan a
  los benches): `user_prefs.json` al lado del users.json del master, por usuario. En el navegador, localStorage queda
  como cache y, sin usuario, como única fuente (como antes). La primera vez que un usuario abre el master, sube lo
  que tenía ese navegador; después manda el master.
- **API** (master): `GET/PATCH /api/me` (el propio usuario: name, avatar, prefs), `POST /api/me/reset-key`, y para un
  admin `PATCH /api/users/{n}/profile` (name y avatar de otro, con el mismo editor en Ajustes → Usuarios). Los
  usuarios de sistema (master, archiver, scheduler) no tienen perfil.

### 11.1 Admin desde la UI y benches anteriores (mismo PR)

- **Forzar** el update o Liberar espacio con placas en uso: solo un admin (rol admin en el `api/whoami` del bench; sin
  usuarios, el del token). "Forzar aunque haya placas en uso" apagado por defecto; prendido lista quién tiene cada
  placa y pide confirmar antes de mandar `{force: true}`. Si el bench contesta 409 "ocupado", el modal ofrece forzar.
- **Bench anterior a D15** (con usuarios y sin `tailscale` en `features`, o anterior a 0.62.0): un 401/403 de una
  escritura por el master muestra "Este bench es anterior a la identidad por Tailscale: el master no puede
  escribirle…" con los pasos (PI_CHECKLIST P9), en vez de la barra de clave. `/api/version` suma `tailscale`.
- **Clave guardada de antes de D15**: si el Bearer guardado no vale y Tailscale te reconoce, el navegador la descarta
  sola y seguís por Tailscale. `/api/whoami` del master contesta `bad_key` (no `auth`) con quién sos por Tailscale.

