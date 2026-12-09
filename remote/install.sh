#!/bin/bash
# install.sh — Deploy remoteFlashServer to a Raspberry Pi.
# Idempotent: safe to run multiple times.
# Must run as root.
set -euo pipefail

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
info()  { echo "[INFO]  $*"; }
warn()  { echo "[WARN]  $*"; }
die()   { echo "[ERROR] $*" >&2; exit 1; }

# ---------------------------------------------------------------------------
# 1. Root check
# ---------------------------------------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
    die "Este script debe ejecutarse como root (usa sudo)."
fi

# ---------------------------------------------------------------------------
# 2. Dependency check
# ---------------------------------------------------------------------------
for cmd in tmux python3 pip3; do
    if ! command -v "$cmd" &>/dev/null; then
        die "Dependencia faltante: '$cmd' no encontrado en PATH. Instalalo antes de continuar."
    fi
done
info "Dependencias OK (tmux, python3, pip3)."

# ---------------------------------------------------------------------------
# Script location — all source paths are relative to the repo root,
# which is the directory that contains this script.
# ---------------------------------------------------------------------------
REMOTE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$REMOTE_DIR")"

# ---------------------------------------------------------------------------
# 3. Create directory structure
# ---------------------------------------------------------------------------
info "Creando directorios..."
mkdir -p /opt/esp/server /opt/esp/logs /opt/esp/jobs /opt/esp/dashboard /opt/esp/toolchain /opt/esp/locks
# devices/<mac>/: log, jobs y .elf de cada device. run/<tty>.json: estado runtime de cada sesión.
# Los escribe remote_esp32.py (root); el dashboard (sfypi) solo lee.
mkdir -p /opt/esp/devices /opt/esp/run
chmod 755 /opt/esp/devices /opt/esp/run
chmod 777 /opt/esp/logs /opt/esp/locks
# devices.json: lo escriben el device (root) y el api (sfypi: rename, nota, propiedades) en el
# lugar, con flock (DevicesFile): 666 alcanza, /opt/esp no tiene que ser escribible.
touch /opt/esp/devices.json
chmod 666 /opt/esp/devices.json
# meta/: lo que crea el api (properties.json + su .lck, escritura atómica = archivo temporal
# + rename en el directorio): tiene que ser escribible por sfypi, como locks/.
mkdir -p /opt/esp/meta
chmod 777 /opt/esp/meta
if [ -f /opt/esp/properties.json ] && [ ! -f /opt/esp/meta/properties.json ]; then
    mv /opt/esp/properties.json /opt/esp/meta/properties.json      # 0.36–0.39 lo ponía en /opt/esp
fi

# ---------------------------------------------------------------------------
# 4. Toolchain xtensa-esp32-elf (addr2line para backtrace decoding)
# ---------------------------------------------------------------------------
IDF_VER="v5.3.2"
install_xtensa_toolchain() {
    if command -v xtensa-esp32-elf-addr2line &>/dev/null; then
        info "Toolchain xtensa ya presente: $(which xtensa-esp32-elf-addr2line)"
        return 0
    fi

    info "Descargando toolchain xtensa-esp32-elf (ESP-IDF ${IDF_VER}, ~100 MB)..."
    local IDFSCRIPTS
    IDFSCRIPTS=$(mktemp -d)
    mkdir -p "$IDFSCRIPTS/tools"

    # idf_tools.py importa python_version_checker del mismo directorio
    local BASE_URL="https://raw.githubusercontent.com/espressif/esp-idf/${IDF_VER}/tools"
    wget -q --show-progress -O "$IDFSCRIPTS/idf_tools.py"             "$BASE_URL/idf_tools.py" \
        || { warn "No se pudo descargar idf_tools.py — backtrace decoding no disponible."; return 0; }
    wget -q --show-progress -O "$IDFSCRIPTS/python_version_checker.py" "$BASE_URL/python_version_checker.py" \
        || { warn "No se pudo descargar python_version_checker.py — backtrace decoding no disponible."; return 0; }
    wget -q --show-progress -O "$IDFSCRIPTS/tools/tools.json"          "$BASE_URL/tools.json" \
        || { warn "No se pudo descargar tools.json — backtrace decoding no disponible."; return 0; }

    # ESP-IDF 5.x usa "xtensa-esp-elf"; 4.x usaba "xtensa-esp32-elf"
    IDF_PATH="$IDFSCRIPTS" IDF_TOOLS_PATH=/opt/esp/toolchain \
        python3 "$IDFSCRIPTS/idf_tools.py" install xtensa-esp-elf \
        || { warn "Instalación del toolchain falló — backtrace decoding no disponible."; return 0; }
    rm -rf "$IDFSCRIPTS"

    # Symlinks en /usr/local/bin
    local addr2line
    addr2line=$(find /opt/esp/toolchain -name "*elf-addr2line" -type f 2>/dev/null | head -1)
    if [ -n "$addr2line" ]; then
        local bindir
        bindir=$(dirname "$addr2line")
        for f in "$bindir"/*elf-*; do
            [ -f "$f" ] || continue
            ln -sf "$f" "/usr/local/bin/$(basename "$f")"
        done
        # esp_idf_monitor busca "xtensa-esp32-elf-addr2line" específicamente
        # Si el binario instalado es xtensa-esp-elf-*, crear aliases
        if [ ! -e /usr/local/bin/xtensa-esp32-elf-addr2line ] && \
           [ -e /usr/local/bin/xtensa-esp-elf-addr2line ]; then
            for f in /usr/local/bin/xtensa-esp-elf-*; do
                local base32
                base32="xtensa-esp32-elf-${f##*xtensa-esp-elf-}"
                ln -sf "$f" "/usr/local/bin/$base32"
            done
        fi
        info "Toolchain instalado: $bindir"
    else
        warn "addr2line no encontrado tras instalar — backtrace decoding no disponible."
    fi
}
install_xtensa_toolchain

# ---------------------------------------------------------------------------
# 5. Create venv and install Python dependencies
# ---------------------------------------------------------------------------
info "Creando venv en /opt/esp/venv..."
python3 -m venv /opt/esp/venv
info "Instalando dependencias Python..."
# regex es opcional: si falla, avisa y sigue (logrange tiene fallback). Ver pip-deps.sh.
bash "$REMOTE_DIR/infra/pip-deps.sh" /opt/esp/venv/bin/pip "$REMOTE_DIR/requirements.txt"

# ---------------------------------------------------------------------------
# 5. Copy server files
# ---------------------------------------------------------------------------
info "Copiando server/ -> /opt/esp/server/..."
cp -r "$REMOTE_DIR/server/"* /opt/esp/server/
# server/dashboard.py se renombró a api.py: que no quede la copia vieja
rm -f /opt/esp/server/dashboard.py

# ---------------------------------------------------------------------------
# 6. Copy common.py
# ---------------------------------------------------------------------------
info "Copiando common.py -> /opt/esp/common.py..."
cp "$REPO_DIR/common.py" /opt/esp/common.py

# ---------------------------------------------------------------------------
# 6c. Copy VERSION
# ---------------------------------------------------------------------------
info "Copiando VERSION -> /opt/esp/VERSION..."
cp "$REPO_DIR/VERSION" /opt/esp/VERSION

# ---------------------------------------------------------------------------
# 6b. Copy dashboard static files
# ---------------------------------------------------------------------------
info "Copiando dashboard/ -> /opt/esp/dashboard/..."
cp -r "$REMOTE_DIR/dashboard/"* /opt/esp/dashboard/

# ---------------------------------------------------------------------------
# 6. Install devremote CLI
# ---------------------------------------------------------------------------
info "Instalando devremote en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/devremote" /usr/local/bin/devremote
chmod +x /usr/local/bin/devremote

# ---------------------------------------------------------------------------
# 7. Install esp32_tmux.sh
# ---------------------------------------------------------------------------
info "Instalando esp32_tmux.sh en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/esp32_tmux.sh" /usr/local/bin/esp32_tmux.sh
chmod +x /usr/local/bin/esp32_tmux.sh

# espbench-name: regla única de nombre/puerto de cada device (slots.conf).
# Tiene que estar antes de recargar udev: la regla de slots la llama.
info "Instalando espbench-name en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-name" /usr/local/bin/espbench-name
chmod +x /usr/local/bin/espbench-name

# espbench-procs: los procesos de una placa (devremote --reset/--check, esp32_tmux.sh).
info "Instalando espbench-procs en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-procs" /usr/local/bin/espbench-procs
chmod +x /usr/local/bin/espbench-procs

# espbench-wifi: el WiFi del banco en un dongle USB (docs/specs/bench-wifi.md). Sin /opt/esp/wifi.conf
# no hace nada (una Pi sin dongle): se configura a mano con `sudo espbench-wifi setup`.
info "Instalando espbench-wifi en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-wifi" /usr/local/bin/espbench-wifi
chmod +x /usr/local/bin/espbench-wifi

# espbench-admin: administración con subcomandos (status, restart, unlock, cleanup, update, master); llama a los de siempre.
info "Instalando espbench-admin en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-admin" /usr/local/bin/espbench-admin
chmod +x /usr/local/bin/espbench-admin

# espbench-master: bench-master en este bench, para el equipo. Se instala siempre pero no corre: se
# activa a mano (sudo espbench-master enable), y el servicio solo arranca si existe bench-master.conf.
info "Instalando espbench-master en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-master" /usr/local/bin/espbench-master
chmod +x /usr/local/bin/espbench-master

# espbench-update: se instala con cp + mv (no cp encima): si este install lo
# corre el propio espbench-update, no se le pisa el archivo mientras corre.
info "Instalando espbench-update en /usr/local/bin/..."
cp "$REMOTE_DIR/infra/espbench-update" /usr/local/bin/.espbench-update.new
chmod +x /usr/local/bin/.espbench-update.new
mv -f /usr/local/bin/.espbench-update.new /usr/local/bin/espbench-update

# update.conf: dónde está el clone (REPO_DIR) y el PIN. Lo escribe espbench-update
# (tests/test_update.py): antes estaba acá y un grep sin match abortaba el install (set -e).
if conf="$(/usr/local/bin/espbench-update --setup "$REPO_DIR" 2>&1)"; then
    info "update.conf: $(echo $conf)"
else
    warn "no se pudo escribir /opt/esp/update.conf ($conf): el update automático no va a andar"
fi

# ---------------------------------------------------------------------------
# 8. Install udev rules
# ---------------------------------------------------------------------------
info "Instalando reglas udev..."
cp "$REMOTE_DIR/infra/99-esp32.rules" /etc/udev/rules.d/99-esp32.rules

# ---------------------------------------------------------------------------
# 9. sfypi user + sudo
# ---------------------------------------------------------------------------
if ! id sfypi &>/dev/null; then
    info "Creando usuario sfypi..."
    useradd -m -s /bin/bash sfypi
    usermod -aG dialout sfypi
fi
# video: `vcgencmd get_throttled` (undervoltage de la Pi en /api/bench/health). Un sfypi creado por el
# Raspberry Pi Imager ya lo tiene; uno creado acá, no. El dashboard lo toma al reiniciarse (espbench-update lo reinicia).
if getent group video >/dev/null; then
    usermod -aG video sfypi
fi
echo "sfypi ALL=(ALL) NOPASSWD: ALL" > /etc/sudoers.d/sfypi
chmod 440 /etc/sudoers.d/sfypi
info "sfypi: sudo sin password configurado"

# ---------------------------------------------------------------------------
# 10. Install systemd services
# ---------------------------------------------------------------------------
info "Instalando servicio systemd devremote..."
cp "$REMOTE_DIR/infra/devremote.service" /etc/systemd/system/devremote.service

info "Instalando servicio systemd dashboard..."
cp "$REMOTE_DIR/infra/dashboard.service" /etc/systemd/system/dashboard.service

info "Instalando servicio bench-master (inactivo salvo espbench-master enable)..."
cp "$REMOTE_DIR/infra/bench-master.service" /etc/systemd/system/bench-master.service

info "Instalando servicio de hotplug espbench-attach@..."
cp "$REMOTE_DIR/infra/espbench-attach@.service" /etc/systemd/system/espbench-attach@.service

info "Instalando update automático (espbench-update.timer: boot + 04:00)..."
cp "$REMOTE_DIR/infra/espbench-update.service" /etc/systemd/system/espbench-update.service
cp "$REMOTE_DIR/infra/espbench-update.timer" /etc/systemd/system/espbench-update.timer

# ---------------------------------------------------------------------------
# 10. Reload udev
# ---------------------------------------------------------------------------
info "Recargando reglas udev..."
udevadm control --reload-rules
# change (no add) y solo tty: aplica la regla de slots (/dev/esp-slotK) sin disparar el
# hotplug (ACTION=="add" → espbench-attach@), que relanzaría sesiones en paralelo con el
# devremote --reset que hace espbench-update después del install.
udevadm trigger --action=change --subsystem-match=tty

# ---------------------------------------------------------------------------
# 11. Enable systemd services
# ---------------------------------------------------------------------------
# devremote.service espera a time-sync.target (la Pi no tiene RTC). Ese target
# solo espera de verdad si systemd-time-wait-sync está habilitado. Sin red la
# espera sería infinita (TimeoutStartSec=infinity en el unit original): el
# drop-in la limita y, vencida, devremote arranca igual (Wants=, no Requires=).
if systemctl cat systemd-time-wait-sync.service &>/dev/null; then
    mkdir -p /etc/systemd/system/systemd-time-wait-sync.service.d
    printf '[Service]\nTimeoutStartSec=90\n' \
        > /etc/systemd/system/systemd-time-wait-sync.service.d/espbench.conf
else
    warn "systemd-time-wait-sync no está: devremote no va a esperar a NTP al boot."
fi

info "Habilitando servicios systemd..."
systemctl daemon-reload
systemctl enable devremote
systemctl enable dashboard
systemctl enable --now espbench-update.timer
if systemctl cat systemd-time-wait-sync.service &>/dev/null; then
    systemctl enable systemd-time-wait-sync.service
fi

# ---------------------------------------------------------------------------
# 12. Fan por temperatura (solo Pi 4; no pisa una config existente). Ver fan.sh.
# ---------------------------------------------------------------------------
BOOT_CONFIG=/boot/firmware/config.txt
[ -f "$BOOT_CONFIG" ] || BOOT_CONFIG=/boot/config.txt
if [ -f "$BOOT_CONFIG" ] && [ -f /proc/device-tree/model ]; then
    bash "$REMOTE_DIR/infra/fan.sh" "$BOOT_CONFIG" /proc/device-tree/model \
        || warn "no se pudo configurar el fan en $BOOT_CONFIG"
fi

# ---------------------------------------------------------------------------
# 13. Summary
# ---------------------------------------------------------------------------
echo ""
echo "========================================"
echo "  remoteFlashServer — instalacion OK"
echo "========================================"
echo "  Archivos instalados:"
echo "    /opt/esp/server/          <- servidor"
echo "    /opt/esp/dashboard/       <- dashboard frontend"
echo "    /opt/esp/common.py        <- modulo compartido"
echo "    /opt/esp/logs/            <- logs"
echo "    /opt/esp/jobs/            <- jobs temporales"
echo "    /usr/local/bin/devremote  <- CLI"
echo "    /usr/local/bin/esp32_tmux.sh"
echo "    /usr/local/bin/espbench-name"
echo "    /usr/local/bin/espbench-procs"
echo "    /usr/local/bin/espbench-wifi (WiFi del banco: sudo espbench-wifi setup)"
echo "    /etc/udev/rules.d/99-esp32.rules"
echo "    /etc/systemd/system/devremote.service"
echo "    /etc/systemd/system/dashboard.service"
echo "    /etc/systemd/system/espbench-attach@.service (hotplug)"
echo ""
echo "  Puertos estables por slot USB (opcional): 'devremote --slots'"
echo "  y armar /opt/esp/slots.conf. Sin ese archivo todo sigue igual."
echo ""
echo "  Servicios habilitados (no iniciados)."
echo "  Para iniciar:    systemctl start devremote"
echo "                   systemctl start dashboard"
echo "  Dashboard:       http://<host>:8080/"
echo "  Para ver estado: devremote --status"
echo "========================================"
