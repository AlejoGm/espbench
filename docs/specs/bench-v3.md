# Spec — espbench v3: usuarios, agentes, master central y dashboard

Estado: **propuesta** · sin implementar · 2026-12-01

Sale de una charla con Alejo (2026-12-01) y de una revisión de UX del código (dashboard del bench, monitor, bench-master,
CLI e infra). Lo marcado **[decidir]** es propuesta, no decisión: la lista está en §8.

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

**[decidir]** Un comando de administración con subcomandos, `espbench-admin`:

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
    "alejo": {"key_sha256": "9f2c…", "role": "admin", "name": "Alejo", "max_boards": 8, "disabled": false},
    "facu":  {"key_sha256": "41ab…", "role": "user",  "name": "Facu"},
    "benchmaster": {"key_sha256": "c3d0…", "role": "archiver", "name": "bench-master (sensibox)"}
  }
}
```

- **Claves**: las genera la herramienta (`secrets.token_urlsafe(24)`, 192 bits) y se muestran **una sola vez**. Se
  guarda el sha256. Con claves aleatorias de ese tamaño no hace falta un KDF lento (pbkdf2/scrypt): no hay diccionario
  que probar, y la Pi no paga 100 ms por pedido. **[decidir]**
- `version` sube con cada cambio: sirve para que un `push` viejo no pise uno nuevo (§4.6) y para F4.
- `mode`:
  - `optional` (default al crear el archivo): se aceptan escrituras autenticadas **y** las de hoy (par
    `lock_user`/`lock_token`, `api_token`). Sirve para migrar sin cortar a nadie.
  - `required`: toda escritura necesita usuario. El `api_token` queda solo como admin heredado (§4.7).
- Sin archivo: todo como hoy.
- Nombres: usuario `[a-z][a-z0-9-]{1,31}`; agente `[a-z0-9][a-z0-9._-]{0,47}`.

### 4.2 Credenciales en el pedido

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
| `P` es agente del dueño `H` (`alejo/ota` sobre una de `alejo`) | **[decidir]** sí | no |
| `P` y `H` son agentes hermanos (`alejo/a` vs `alejo/b`) | no (409 `locked`, "la tiene tu agente b") | no |
| Otro usuario | no (423/409, como hoy) | solo con Forzar |

- **Forzar** pasa a ser de rol `admin`, o del dueño sobre sus propios agentes (que ya no necesita forzar). Queda el
  evento `release` con `by` como hoy.
- **Cupo**: `max_boards` por usuario (default **[decidir]** 6), contando reservas y locks de todos sus agentes en ese
  bench. Al pasarse: 409 `quota`, con la lista de lo que tiene.

### 4.4 Roles

| Endpoint | Sin auth (`optional`) | `user` | `admin` | `archiver` |
|---|---|---|---|---|
| `GET` (estado, log, eventos, sesiones, WebSocket) | sí | sí | sí | sí |
| send, command, reset, test, reserve, release, devremote-reset, flash TCP | con par (como hoy) | sí | sí | no |
| `PATCH devices/{mac}` (nota, props, ack), `POST properties/.../values` | con `api_token` | sí | sí | no |
| `DELETE properties/...`, `unlock {force}`, update, cleanup, `PATCH bench`, location | con `api_token` | no | sí | no |
| `PUT /api/users`, `GET /api/users` (sin hashes) | no | no (`GET`: sí) | sí | no |
| `/api/archive/*` (F3) | no | no | sí | sí |

### 4.5 Lecturas

**[decidir]** Siguen abiertas en el bench (la tailnet + ACL ya filtran, y agentes y scripts leen sin credenciales).
En el master se pide login también para leer a partir de F4 (§7.4).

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
- **Lease** **[decidir]** 15 min + gracia 5 min. Tiene que cubrir un `idf.py build` largo sin llamadas al bench;
  igual es mucho mejor que 24 h.
- **Reaper** en el api (tarea cada 30 s): sesión con `last_seen + lease + gracia < ahora` → libera todos los locks con
  ese `session` y registra `release` con `reason: lease_expired`. Borra el archivo de la sesión.
- Fin explícito: `DELETE /api/sessions/{id}` (`espbench agent stop`) libera todo lo de la sesión.

### 5.2 Locks atados a la sesión

- Formato del lock: `principal:~auth:expires:mac:session` (se extiende `_EXT_RE` con un `:session` opcional).
- Una reserva hecha con sesión vence en el `expires` pedido **o** cuando muere la sesión, lo que pase primero.
- **El lock del flash deja de ser permanente**:
  - con sesión: muere con la sesión;
  - sin sesión (un humano con `deploy.py`): **[decidir]** reserva de 4 h renovable, en vez de permanente.
  - `esp32_tmux.sh` sigue borrando locks sin vencimiento al relanzar (solo quedan los heredados).

### 5.3 Endpoints

```text
GET    /api/sessions[?user=alejo]       # sesiones vivas + sus placas
POST   /api/sessions/{id}/heartbeat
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
- **Todo se guarda por MAC**: si una placa pasa de un bench a otro, su historial sigue siendo uno.

### 6.2 Qué se respalda

| Qué | Dónde en la Pi | Cómo |
|---|---|---|
| Sesiones de log rotadas | `devices/<MAC>/output_<sesión>.log` | Inmutables: una vez, con sha256 |
| Eventos | `devices/<MAC>/events.jsonl` | Solo crece: incremental por offset |
| Jobs terminados | `devices/<MAC>/jobs/job_*/` | Inmutables: `job.log`, `result.json`; **[decidir]** `artifact.zip` y `firmware.elf` |
| Sesión en curso | `devices/<MAC>/output.log` | No en F3 (se respalda cuando rota) |
| Metadatos | `devices.json`, `meta/properties.json`, nota/props | Snapshot diario |

Sobre los binarios: [docs/security.md](../security.md) tiene pendiente "no guardar bins tras el flash" por propiedad
intelectual. Llevarlos a la sensibox (lugar controlado) y borrarlos de la Pi (que puede estar en un cliente) **mejora**
eso. Se necesitan para "volver al firmware anterior" (§7.6).

### 6.3 API del bench (rol `archiver` o `admin`)

```text
GET  /api/archive/manifest?since=<seq>
     → {"seq": 812, "items": [{"path": "devices/AABB…/output_20261130_101500.log", "kind": "session",
                               "size": 1048576, "mtime": …, "sha256": "…"}, …]}
GET  /api/archive/file?path=<path>                 # solo paths del manifest (lista blanca por regex)
GET  /api/archive/events/<MAC>?offset=<bytes>      # el resto de events.jsonl desde offset
POST /api/archive/ack  {"items": [{"path": "...", "sha256": "..."}]}
```

- `seq` y los sha256 se calculan una vez y se guardan en `meta/archive_index.json` (la Pi no rehashea todo en cada
  manifest).
- Ack en `meta/archive_acked.json`: path → sha256 + cuándo.

### 6.4 Limpieza en la Pi

`server/cleanup.py` suma la política del archivo:

- Respaldado (con ack y el sha256 igual) y más viejo que `keep_local_days` (**[decidir]** 3) → se borra.
- No respaldado → como hoy (manual, por días).
- Disco > 90 % → borra lo más viejo aunque no esté respaldado, y deja un evento `cleanup` con `unarchived: true`.
- Corre solo con un timer (como `espbench-update.timer`) cuando el bench tiene acks.
- `devremote --cleanup` pasa a llamar a `cleanup.py` (§3.8: una sola limpieza).

### 6.5 Master

- Hilo `Archiver` en `master/` (al lado de `BenchCache`): cada **[decidir]** 10 min por bench online: manifest →
  descarga lo nuevo → verifica sha256 → escribe atómico → ack.
- Guarda en `/opt/esp/archive/` (`--archive-dir`):

```text
archive/
├── devices/<MAC>/
│   ├── sessions/<bench>__output_<sesión>.log.gz
│   ├── events/<bench>.jsonl
│   ├── jobs/<bench>__job_<id>/
│   └── meta.json            # último bench, nombre, props, nota
└── benches/<bench_id>/      # devices.json, properties.json (snapshots), estado del archiver
```

- Retención **[decidir]** 180 días, logs en gzip. `GET /api/archive/status` en el master: tamaño, último pull por
  bench, pendientes.
- Credencial: usuario `benchmaster` (rol `archiver`) en `users.json`; su clave va en
  `/opt/esp/master.conf` de la sensibox (root 600).
- Antes de F3: medir el disco de la sensibox (`/api/bench/health` ya lo da) y el volumen de logs por día de un bench.

### 6.6 Tests

Manifest y lista blanca (path traversal), ack con sha256 distinto (no cuenta), events por offset con rotación,
cleanup con acks, archiver contra un bench real por uvicorn (como el punta a punta de `tests/test_master.py`), bench que
se cae a mitad de un archivo.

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

El master valida contra su copia (es la canónica) y pide login también para leer. El guard de Host/Origin se queda.

### 7.5 Cola de espera

Cubre [#11 — "Placas para suites de test: preferencia, cola de espera y correr la suite en el banco"](https://github.com/AlejoGm/espbench/issues/11)
y se cruza con [#10 — "espbench test --pick: elegir la placa cruzando las etiquetas del test con las propiedades del banco"](https://github.com/AlejoGm/espbench/issues/10).

- La cola vive en el master (abarca todos los benches): `POST /api/queue {filter: "chip:esp32-s3 conectividad:lte",
  ttl_s, session}`.
- Al liberarse una placa que cumple, el master la reserva para el primero de la cola. **[decidir]** cómo: el master no
  guarda claves de usuarios, así que necesita un rol `scheduler` que pueda reservar `on_behalf_of` un principal (con
  evento que lo diga), o avisa al cliente y el cliente reserva (más simple, con carrera).
- `espbench pick --wait` usa la cola.

### 7.6 Más features (backlog priorizado)

| Feature | Datos que ya existen | Esfuerzo |
|---|---|---|
| **Panics agrupados por firma** ("LoadProhibited ×37, primero/último") y comparar placas con el mismo firmware: ¿es mi código o la placa? | `detail.reason/kind` de los eventos, `fw_version` | M |
| **Volver al firmware anterior** desde un job viejo, para dejar la placa en un estado conocido | `artifact.zip` de los jobs (en el archivo, F3) | M |
| **Placas flaky**: panics o boot loops con varios firmwares y usuarios distintos → sugerir `estado=roto` | eventos + jobs | M |
| **Diff entre dos sesiones o boots** (el bueno y el malo) | sesiones de log | L |
| **Uso por usuario y por placa** (horas reservadas, flasheos) | eventos `reserve`/`release`/`flash` con principal | S |

---

## 8. Decisiones abiertas

| # | Tema | Propuesta | Sección |
|---|---|---|---|
| D1 | Hash de la clave | sha256 de una clave aleatoria de 192 bits, sin KDF | §4.1 |
| D2 | Comando de administración en la Pi | `espbench-admin` con subcomandos, los actuales como alias | §3.8 |
| D3 | Lecturas en el bench | abiertas; en el master, login desde F4 | §4.5, §7.4 |
| D4 | Agente sobre una placa de su usuario | puede escribir, no liberar ni renovar | §4.3 |
| D5 | Cupo por usuario | 6 placas por bench | §4.3 |
| D6 | Lease de sesión | 15 min + 5 min de gracia | §5.1 |
| D7 | Lock del flash de un humano sin sesión | reserva de 4 h renovable | §5.2 |
| D8 | Binarios en el archivo | sí (`artifact.zip` y `.elf`), y se borran de la Pi con el ack | §6.2 |
| D9 | Ventana local en la Pi después del ack | 3 días | §6.4 |
| D10 | Frecuencia del archiver / retención en el master | 10 min / 180 días, gzip | §6.5 |
| D11 | Reserva de la cola | rol `scheduler` con `on_behalf_of` | §7.5 |

---

## 9. Orden y dependencias

```text
F0 UX y orden ─────────────────────────────────────────────┐ (independiente)
F1 Usuarios y auth ──► F2 Sesiones y reservas ──┐           │
                  └──► F3 Archivo en el master ─┴──► F4 Master autoridad + dashboard v3
```

- F0 y F1 pueden ir en paralelo (tocan archivos distintos salvo `auth.js` y el badge del lock: F0 primero).
- F3 necesita de F1 solo el rol `archiver`; puede ir antes que F2.
- Cada fase: PR propio, tests en host (`pytest tests/`, `tests/js/`), y lo que solo se prueba en la Pi va a
  `docs/PI_CHECKLIST.md`. Al cerrar cada una, actualizar `docs/ARCHITECTURE.md` (el contrato vigente) y dejar este
  documento como histórico, como `agents-cli.md`.
