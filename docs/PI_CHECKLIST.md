# Checklist de la Pi (espbench para agentes)

Lo que los tests del host no cubren (`docs/ARCHITECTURE.md` §10): correrlo en la Pi después
de cada update grande, en orden. **P0** bloquea el uso; **P1** es lo que valida la feature
con hardware real; **P2** concurrencia y seguridad; **P3** infra que falla poco pero duele.
bench-master y el bench nuevo (identidad, URLs relativas, proxy, `host: auto`): [BENCH_MASTER_TESTING.md](BENCH_MASTER_TESTING.md).

`<dev>` = `device_key`, SN o MAC de una placa; `<tty>` = su `ttyUSBN` / `esp-slotK`. Los comandos
`espbench` corren en la Mac con `ESPBENCH_HOST=<pi>` (o perfil), siempre con `--json`.

## P0 — despliegue

- [ ] `sudo bash remote/infra/update.sh` desde el clone en `feat/agents` (o la rama ya mergeada);
      `cat /opt/esp/VERSION` = el `VERSION` del repo.
- [ ] `/opt/esp/venv/bin/python -c "import regex"` anda. Si no, el install lo avisó
      (`[WARN] no se pudo instalar 'regex'`) y siguió: `/log` usa el fallback (rechaza `(a+)+`).
- [ ] `systemctl is-enabled systemd-time-wait-sync` → `enabled`, con el drop-in
      `/etc/systemd/system/systemd-time-wait-sync.service.d/espbench.conf` (`TimeoutStartSec=90`).
- [ ] `timedatectl`: zona `America/Argentina/Buenos_Aires` (ART, -03) y
      `System clock synchronized: yes` / NTP activo.
- [ ] `devremote --status`: las 3 sesiones `RUNNING` y en `monitoring`.
- [ ] `head -1 /opt/esp/devices/<MAC>/output.log` es el header de sesión
      (`| INFO  | devicelog | sesión <id> tty=…`); después de `devremote --reset <tty>` la anterior
      quedó como `output_<id>.log`.
- [ ] `ls -l /opt/esp/devices/<MAC>/events.jsonl` → `-rw-rw-rw-`, con un evento `session` de la
      sesión actual. `ls -ld /opt/esp/locks` → `drwxrwxrwx`; `locks/*.lck` → `-rw-rw-rw-`.
- [ ] `deploy.py` de `main` y el de esta rama flashean igual (`.flashcfg.json` sin `token` mientras
      no haya `api_token`); un `lock_token` con `:` flashea (en `locks/<tty>` queda como `%3A`).
- [ ] Dashboard con Ctrl-F5: botón **Hora** en el log, pestaña **Eventos**, marcas ⚠/↻ en el vivo,
      contadores de reservas en la home.

- [ ] **Ubicación del bench**: después de `update`, `cat /opt/esp/meta/bench_geo.json` (ciudad de la IP pública, `ts`);
      el header del dashboard la muestra con "auto"; fijar una a mano y volver a "automática" sin 500. Con
      `sudo touch /opt/esp/geo_disabled` y reiniciar el dashboard, `/api/version` da `location: null` (o la manual).
- [ ] **Nota y propiedades con el api como sfypi**: `ls -ld /opt/esp/meta` → `drwxrwxrwx`; desde el dashboard
      (o `espbench note <dev> "x"` / `espbench set <dev> chip=esp32` / `espbench props add uso prueba` y
      `props rm uso prueba`) sin 500; `/opt/esp/meta/properties.json` creado; `devices.json` sigue `-rw-rw-rw-`
      y con los nombres de antes. `journalctl -u dashboard` sin `PermissionError`.
- [ ] **Update con placas leyendo MAC** (el 2026-10-06 un update `ok` dejó las 3 placas DOWN: el tmux
      server nació en el unit del update y systemd lo mató al terminar): con las placas enchufadas,
      `curl -X POST -H 'Content-Type: application/json' -d '{"ref":"<rama>"}' http://<pi>:8080/api/update`
      (el `devremote --reset` del update las deja en `discovering` justo cuando el update termina).
      Con `GET /api/update` en `ok`: `"warning": null`; 30 s después `devremote --status` → todas `RUNNING`
      en `monitoring`, y `devremote --check` sale con 0. El tmux server, en su scope:
      `ps -u sfypi -o pid=,cgroup=,comm= | grep tmux` → `.../espbench-tmux-<dev>-<pid>.scope`, **no**
      `espbench-update-manual-*.service`. En `devices/<MAC>/output.log`, ninguna `señal 15`/`señal 1` después
      del `inicio` de la sesión nueva. Y `dmesg -T | grep -iE 'ttyUSB|disconnect|over-current'` sin
      desconexiones durante el update.
- [ ] `devremote --reset 1` con la placa en `discovering`: la sesión nueva arranca recién cuando la vieja
      murió (en el log, el `fin` de la vieja antes del `inicio` de la nueva) y no queda ningún esptool
      huérfano: `ps -ww -eo pid,ppid,args | grep -E 'esptool|esp_idf_monitor'` solo con hijos de un
      `remote_esp32.py` vivo. `devremote --reset 1` no toca las otras sesiones.

## P1 — hardware

- [ ] `espbench logs <dev> --since boot` y `espbench logs <dev> --around <cursor de un evento>`
      caen en la línea correcta con `esp_idf_monitor` real (sus `\r\n`, colores, backtrace decodificado).
- [ ] **Resets seguidos (C1)**: `espbench flash <dev> --verify` y después `espbench reset <dev> --verify`
      cinco veces seguidas: todas exit 0, sin `boot_loop` en la respuesta. En `run/<tty>.json`,
      `health.boots` vuelve a 1 después de cada reset (el reset pedido al monitor pone los contadores en cero).
- [ ] Botón EN apretado 5 veces en menos de 60 s: aparece un `boot_loop start` (y el `end` un minuto
      después del último). Un `reset --verify` justo cuando el loop arranca da `boot_loop: true`
      informativo, no exit 3.
- [ ] Panic real con backtrace: `espbench send <dev> <comando que crashea> --until OK` → exit 3
      `crashed`, y `espbench logs <dev> --around panic` muestra el backtrace decodificado.
- [ ] `espbench send <dev> help --until idle:500ms` y `--until "<texto de la respuesta>"` con
      `esp_console`: el eco sale como `↪`, el prompt `esp> ` aparece a los ~150 ms, y el `match` es la
      respuesta, no el eco.
- [ ] `espbench flash <dev> --verify` en un ESP32 (UART) y en un S3/C3 (USB-Serial-JTAG): en la
      S3/C3 la placa re-enumera, la respuesta trae `new_session` y el `boot` de la sesión nueva.
- [ ] **Encryption sin reintento en plano**: en una placa **sin** flash encryption, `espbench flash <dev> --encrypt`
      termina bien (el `job.log` muestra "Flash encryption key is not programmed" y el reintento en plano). En una
      placa **con** flash encryption en development, `--encrypt` flashea cifrado; con la placa trabada en el
      download mode (o el puerto ocupado) el flash falla con `write_rc` 2 y el hint "no se reintenta en plano", y la
      placa no queda en loop con `invalid header`.

## P2 — API, concurrencia y seguridad

- [ ] `send` en loop (200 veces, con el firmware logueando) y después todas las líneas de
      `events.jsonl` son JSON válido:
      `python3 -c "import json,sys; [json.loads(l) for l in open(sys.argv[1])]" events.jsonl`.
- [ ] Reservas: `espbench reserve <dev>` + replug → sigue reservada; otra placa en el mismo puerto →
      la reserva se borra al arrancar; otro usuario → `send` da 423 `locked` y `flash` `locked`;
      `--ttl 25h` → 400 `bad_request` (tope 24 h).
- [ ] Tres agentes a la vez (cada uno con su `ESPBENCH_USER`, `send --until` en loop): CPU de
      uvicorn en `top`, y el dashboard sigue respondiendo (log en vivo, eventos).
- [ ] Token: crear `/opt/esp/api_token` (`chown root:sfypi`, `chmod 640`, ver README "Despliegue y
      seguridad") → el dashboard pide el token; un `.flashcfg.json` sin `remote.token` falla con
      `unauthorized`; con el token flashea; aparece **Forzar**; `devremote --unlock <tty>` deja un
      `release` con `by_host: devremote`. Al terminar, borrar el archivo (o dejarlo, si se decide activarlo).

## P3 — infra

- [ ] Reboot sin red: `devremote` arranca en ≤ 90 s. Reboot con red: espera a NTP (la hora del header
      de la primera sesión es la correcta).
- [ ] Hotplug: desenchufar y enchufar → sesión nueva sola; slots udev (`esp-slotK` estable, si hay
      `slots.conf`); `espbench restart-session <dev>` relanza el proceso (sesión nueva).
- [ ] Firmware en boot loop 5 min: `events.jsonl` crece poco (un `boot_loop start` y un `end` con
      `panics`, no un evento por panic) y el poll (`espbench logs <dev> --since now --until x --timeout 2s`)
      no se pone más lento.
- [ ] Pi 4 con el fan en GPIO14: después del install y un reboot, `grep gpio-fan /boot/firmware/config.txt`
      muestra la línea y el fan prende recién arriba de 70 °C (`vcgencmd measure_temp`).
- [ ] `devremote --cleanup` y después `espbench logs <dev> --around <cursor de una sesión borrada>` →
      `cursor_expired` (esperado: los eventos quedan, el log no).

## P4 — archivo para el master (bench-v3 F3)

Lo que los tests en host no pueden ver: el api corriendo como `sfypi`, `sudo -n` de verdad, el reloj de la Pi y un
disco lleno de verdad.

- [ ] Segmentos por día: una placa que queda monitoreando de un día a otro → después de las 00:00 hay un
      `devices/<MAC>/output_<sesión>_0.log` y el `output.log` empieza con `sesión <id> tty=<tty> segmento 1`;
      `espbench logs <dev> --since <cursor de ayer>` sigue hasta hoy sin cortar, y el log en vivo del dashboard
      no perdió ni repitió líneas a la medianoche.
- [ ] Segmentos por tamaño: con un firmware muy verboso (o el tope bajado a mano en `device.py` para la prueba),
      el segmento se cierra a los ~50 MB y los cursores nuevos son `c:<sesión>:<n>:<offset>`; el visor de un
      evento de un segmento anterior abre su archivo (⤓ baja el segmento correcto).
- [ ] Binarios (D8): después de un `espbench flash` (y de uno que falla), `ls devices/<MAC>/jobs/<job>/` muestra solo
      `job.log`, `result.json` y `firmware.elf`; `current.elf` sigue y decodifica un backtrace.
- [ ] `curl -H "Authorization: Bearer $(sudo cat /opt/esp/api_token)" localhost:8080/api/archive/manifest`: lista
      sesiones, segmentos y jobs con sha256, y `sha256sum` del archivo coincide. El primer manifest de un bench con
      muchos logs viejos contesta en pocos segundos (`pending` > 0 hasta terminar de hashear).
- [ ] `GET /api/archive/file?path=../api_token` y `?path=devices/<MAC>/output.log` → 400.
- [ ] `POST /api/archive/ack` con el sha256 de un segmento viejo → se borra de verdad (el api como `sfypi`,
      `sudo -n` corre `cleanup.py --archive`); el último cerrado de la placa y `output.log` quedan; un ack con otro
      sha256 → `rejected: sha256_mismatch` y no se borra nada.
- [ ] `meta/archive_index.json` y `meta/archive_acked.json` los escribe `sfypi` (no root) y el api los puede reescribir
      después de una limpieza.
- [ ] Disco > 90 % (llenarlo con un archivo grande en un USB de prueba o en una Pi de descarte):
      `sudo /opt/esp/venv/bin/python -m server.cleanup --archive --dry-run --base /opt/esp` muestra lo más viejo con
      `disk`; sin `--dry-run` lo borra hasta bajar del 90 % y queda un evento `cleanup` con `unarchived: true` en la
      placa (pestaña Eventos del dashboard).

## P5 — archiver de bench-master (en la sensibox)

- [ ] `espbench-master` con `--archive-auth-file` (root 600, `Bearer <api_token>` del bench; con F1, `Bearer
      benchmaster:<clave>`): `curl localhost:8090/api/archive/status` lista cada bench con `last_pull` y sin
      `last_error`; `/opt/esp/archive/devices/<MAC>/` se llena (`sessions/*.gz`, `live/`, `events/`, `jobs/`).
- [ ] El primer pull de un bench con mucho log viejo: el uso de red de la Pi no pasa de ~1 MB/s (`iftop`/`nload` en la
      Pi) y el dashboard del bench sigue respondiendo; `pending` baja vuelta a vuelta.
- [ ] Después del pull, en la Pi quedan solo el `output.log`, el último cerrado de cada placa y el último job
      (`ls /opt/esp/devices/<MAC>/`), y `zcat` del `.gz` en la sensibox da el mismo `sha256sum` que tenía en la Pi.
- [ ] Un panic en una placa (`espbench send <dev> panic`): en menos de una vuelta (≤ 60 s) la copia viva de la
      sensibox tiene el Guru Meditation; un segundo panic a los 2 min no dispara otro pull hasta los 10 min.
- [ ] Durante un `espbench flash` o un `espbench test` el status del bench dice `paused` y la Pi no recibe pedidos
      del archivo (log del api).
- [ ] Apagar un bench: el monitor de una placa suya (`/benches/<n>/<tty>`) muestra "bench offline: historial
      respaldado hasta las HH:MM", y las pestañas Eventos y Sesiones y el visor de un evento funcionan; al volver,
      el archiver retoma sin bajar de nuevo lo que ya tenía.
- [ ] Reiniciar el master con un bench apagado: el historial de ese bench se sigue viendo (sale del disco).
- [ ] Medir el disco de la sensibox (`du -sh /opt/esp/archive`, `/api/bench/health`) a la semana, para confirmar los
      180 días de `--archive-days` (D10).

## P6 — usuarios (spec bench-v3 F1; personas solo por Tailscale desde P10)

- [ ] `sudo espbench-admin users add <vos> --role admin --tailscale <tu login>` no imprime clave; `meta/users.json`
      queda 644 y del dueño de `meta/` (el api lo puede reemplazar con `PUT /api/users`). `espbench-admin users
      list` sin claves.
- [ ] `mode: optional`: desde la tailnet el dashboard te muestra como tu usuario; reservar desde el monitor deja
      `🔒 <usuario>` y el evento `reserve` con `auth: user`. Un `.flashcfg.json` viejo (par) sigue flasheando.
- [ ] `ESPBENCH_USER`/`ESPBENCH_AGENT=prueba` en la Mac: `espbench whoami --json` válido en el bench (`via:
      tailscale`), `espbench flash <dev> --verify` deja el lock `<usuario>/prueba:~auth` (`cat /opt/esp/locks/<tty>`).
- [ ] `sudo espbench-admin users mode required`: desde fuera de la tailnet (o un nodo con tag) el dashboard dice
      que se entra por Tailscale (también para leer), el log en vivo conecta con ticket (`?ticket=` en la pestaña
      Network) y `curl :8080/api/devices` desde la Pi misma da 401.
- [ ] bench-master en la sensibox con `$ESP_BASE/master.key` (clave de `benchmaster`, la única que queda: cuenta de
      sistema): con un bench en `required` sigue viendo sus placas; su página te reconoce por Tailscale; el monitor de una placa por el proxy anda (log en
      vivo con ticket). `espbench users push` (con `ESPBENCH_MASTER`) llega a los benches y al master.

## P7 — sesiones de agente y cola (spec bench-v3 F2 y D11)

- [ ] `eval "$(espbench agent start prueba)"`, `espbench reserve <dev>`: `cat /opt/esp/locks/<tty>` termina en
      `:<sesión>`; `/opt/esp/meta/sessions/<sesión>.json` existe (dueño `sfypi`, 666). Sin `agent ping` 15 min:
      Reservas del master la muestra "sin señal" y (con notificaciones) avisa al dueño; "Mantener" la renueva. Sin
      nada 20 min: el reaper suelta la placa (evento `release` `lease_expired`) y borra el archivo.
- [ ] `espbench agent stop`: suelta la reserva en todos los benches donde se usó la sesión.
- [ ] Flash con `deploy.py` (sin sesión): el lock queda `...:<exp>:<MAC>::flash` y vence a las 4 h; la consola del
      dashboard de otro usuario sigue escribiendo (no bloquea); un replug no lo borra (`esp32_tmux.sh`).
- [ ] Cola: con un usuario de rol `scheduler` y `$ESP_BASE/master-scheduler.key` en la sensibox, `espbench pick
      --where chip=<algo ocupado> --wait 10m` espera; al liberar la placa (otro `release`), en un poll del master
      queda `hold` a tu nombre y el CLI la reserva. Un hold que nadie reclama vence a los 5 min.

## P8 — HTTPS del master y avisos

- [ ] Con los certificados HTTPS prendidos en la tailnet y el 443 en la ACL: `sudo espbench-master https on` → `https://<sensibox MagicDNS>/` abre la app con candado; login, monitor (WebSocket por `wss://`), reservar y editar una nota funcionan (el guard acepta el Origin https).
- [ ] Por HTTPS: Alertas → avisarme pide permiso y llega una notificación del sistema con un panic provocado.
- [ ] Por `http://sensibox:8090`: el interruptor prende igual y el panic llega como tarjeta en la página, con sonido y "(1)" en el título.
- [ ] `sudo espbench-master https off` lo saca.

## P9 — identidad por Tailscale y el master dueño de users.json (spec bench-v3 D15, §10)

Antes de esto, actualizar **todos** los benches a la versión con D15: uno anterior rechaza el users.json del master
(usuarios sin clave, rol `master`) y el master lo marca `error` en el estado del reparto.

- [ ] **whois como `sfypi`** (el api y los `remote_esp32.py` corren como `sfypi`, no root): en un bench,
      `sudo -u sfypi tailscale whois --json <IP de Tailscale de tu Mac>` devuelve `UserProfile.LoginName` con tu
      login, y `sudo -u sfypi curl -s --unix-socket /var/run/tailscale/tailscaled.sock
      'http://local-tailscaled.sock/localapi/v0/whois?addr=<IP>:1'` también. Si alguno da `permission denied` /
      `Access denied`: `sudo tailscale set --operator=sfypi` y repetir. Con un nodo con tag (otra Pi):
      `UserProfile.LoginName` = `tagged-devices` → el bench no lo toma como persona.
- [ ] **Bootstrap único** (en la sensibox, la del master): `sudo espbench-master enable` crea
      `/opt/esp/master.key` (600, de `sfypi`) si no estaba; poner `ADMIN=<tu login de Tailscale>` en
      `/opt/esp/bench-master.conf` y `sudo systemctl restart bench-master`. Al arrancar, el master agrega a
      `/opt/esp/meta/master-users.json` el usuario `benchmaster` (rol `master`, con la clave de `master.key`) y a vos
      como admin sin clave.
- [ ] **Adopción por el tag** (0.64.0, spec §10.4): la sensibox tiene `tag:benchmaster` (`tailscale status --json
      | jq .Self.Tags`, o en el panel). En un bench con users.json viejo (Europa, v12) actualizado a ≥ 0.64.0, sin
      tocar nada en la Pi: al siguiente cambio de usuarios en el master, o como mucho en 10 min (`reconcile`), el
      bench queda con la versión del master (`espbench-admin users list` muestra `benchmaster` (master) y tu login),
      `journalctl -u dashboard` dice `adopción por bench-master (benchmaster desde sensibox, tag:benchmaster)` y en
      Ajustes → Usuarios el bench sale sincronizado. `curl -X PUT` del users.json del master desde tu Mac (sin el
      tag) da 401. Si no adopta: `sudo -u sfypi tailscale whois --json <IP de la sensibox>` tiene que listar
      `tag:benchmaster` en `Node.Tags`.
- [ ] **Bootstrap a mano**, solo donde no hay adopción (el bench de la propia sensibox, o sin el tag): copiar
      `/opt/esp/meta/master-users.json` de la sensibox al bench (`scp`) y
      `sudo espbench-admin users import /tmp/master-users.json`.
- [ ] **Headers de `tailscale serve`** (con `espbench-master https on`): `https://<sensibox MagicDNS>/` sin login
      guardado te muestra como tu usuario (chip "por Tailscale"), sin pedir clave. `curl -H 'Tailscale-User-Login:
      otro@x.com' http://<sensibox>:8090/api/whoami` desde la Mac **no** te convierte en `otro`: sale tu login por
      whois (los headers solo valen si el pedido viene del propio nodo).
- [ ] **Pedir acceso**: desde una máquina de la tailnet con un login sin usuario, el master muestra "Hola, <nombre> —
      te vemos por Tailscale como <login>" con el usuario propuesto; "Pedir acceso" → al admin le llega el aviso y el
      número en Ajustes; Aprobar con rol `user` → la página de la otra persona entra sola (≤ 10 s) y en cada bench
      online `espbench-admin users list` la muestra con su login (versión nueva). Rechazar → "rechazado".
- [ ] `espbench register --wait` desde la Mac de alguien sin usuario: queda esperando, el admin aprueba, el CLI guarda
      `user` en `~/.config/espbench.json`; `espbench whoami` muestra `tailscale` y `via: tailscale` en cada bench.
- [ ] Por Tailscale: `ESPBENCH_AGENT=prueba espbench reserve <dev>` deja el lock
      `<usuario>/prueba:~auth`; un flash con `espbench flash` también (el TCP de flasheo reconoce la IP por whois).
- [ ] Desde el master, reservar una placa de un bench en `required`: el bench la deja a nombre de la persona (no de
      `benchmaster`), con `X-Espbench-On-Behalf` (evento `reserve` con el principal de la persona).
- [ ] Reconciliación: con un bench apagado durante un cambio de usuarios, al volver se actualiza solo en ≤ 10 min
      (estado del reparto en Ajustes: `ok` con la versión del master).

## P10 — solo Tailscale: sin claves de personas (2026-12-09, spec bench-v3 §10.6)

Cada bench y el master con la versión 0.68.0 o posterior. Los pasos de despliegue están en el PR.

- [ ] `curl -s http://<bench>:8080/api/version | jq .features` incluye `tailscale-only`.
- [ ] **Una clave de persona ya no entra**: desde la Mac, `curl -s -H 'Authorization: Bearer <tu usuario>:<la clave
      de antes>' http://<bench>:8080/api/whoami` da 401 `auth` con un mensaje que dice "por Tailscale"; sin el header,
      `curl -s http://<bench>:8080/api/whoami` te muestra como tu usuario (`via: tailscale`).
- [ ] **El master sigue andando con su cuenta de sistema**: Ajustes → Usuarios muestra el reparto en `ok` en cada
      bench; reservar una placa desde el master la deja a tu nombre (On-Behalf); el archivo sigue bajando
      (`curl localhost:8090/api/archive/status` en la sensibox, `last_pull` reciente); `pick --wait` sigue
      reteniendo (rol `scheduler`).
- [ ] **El CLI con una clave vieja**: con `"key"` en `~/.config/espbench.json` o `ESPBENCH_KEY` exportada, `espbench
      whoami` avisa una vez por stderr que la ignora y te muestra como tu usuario en todos los benches (antes daba
      `auth` en todos).
- [ ] **El navegador con una clave guardada**: abrir el dashboard de un bench en un navegador que tenía `eb.auth`
      guardado: aparece el aviso "Se borró la clave guardada…" y te reconoce por Tailscale; no hay barra de usuario y
      clave, ni "Generar clave" en el perfil, ni "Clave" en Ajustes → Usuarios.
- [ ] **users.json de antes**: `sudo espbench-admin users list` en un bench que tenía personas con clave las muestra
      igual; la próxima versión que reparta el master ya no trae sus `key_sha256` (`sudo jq '.users' /opt/esp/meta/
      users.json`: solo `benchmaster` y las otras cuentas de sistema tienen).
- [ ] **deploy.py y el `.flashcfg.json` viejo**: `sfy deploy` con un `.flashcfg.json` de par (`lock_user`/
      `lock_token`) flashea y el lock queda a nombre de tu usuario de Tailscale (el bench reconoce la IP); con
      `"key"` en el remote, se ignora con el aviso.
