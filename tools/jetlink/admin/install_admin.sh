#!/usr/bin/env bash
set -euo pipefail

# Install Jetson Admin (:7011) outside `/opt/carrot-jetlink/current` so official
# signed runtime updates never overwrite it. Never remounts a read-only root.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
JETLINK_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
PORT="${JETSON_ADMIN_PORT:-7011}"

if [ -d /run/carrot-data ] && mountpoint -q /run/carrot-data 2>/dev/null; then
  INSTALL_ROOT="/run/carrot-data/carrot-admin"
else
  INSTALL_ROOT="/opt/carrot-admin"
fi

APP_DIR="${INSTALL_ROOT}/app"
STATE_DIR="${INSTALL_ROOT}/state"
mkdir -p "${APP_DIR}/admin" "${STATE_DIR}"

cp -f "${SCRIPT_DIR}/admin_server.py" "${APP_DIR}/admin/admin_server.py"
cp -f "${SCRIPT_DIR}/admin.html" "${APP_DIR}/admin/admin.html"
for helper in configure_fast_boot.py configure_utmp_delay.py power_setup.py; do
  if [ -f "${JETLINK_DIR}/${helper}" ]; then
    cp -f "${JETLINK_DIR}/${helper}" "${APP_DIR}/${helper}"
  fi
done
chmod 755 "${APP_DIR}/admin/admin_server.py"

ROOT_RO=0
if awk '$2=="/"{split($4,o,","); for(i in o) if(o[i]=="ro") found=1} END{exit !found}' /proc/mounts; then
  ROOT_RO=1
fi

UNIT_BODY="[Unit]
Description=Jetson maintenance and optimization web UI (:${PORT}, no fan control)
After=local-fs.target network.target

[Service]
Type=simple
Environment=JETSON_ADMIN_STATE_DIR=${STATE_DIR}
Environment=JETSON_ADMIN_PORT=${PORT}
ExecStart=/usr/bin/python3 ${APP_DIR}/admin/admin_server.py --host 0.0.0.0 --port ${PORT}
Restart=on-failure
RestartSec=3
Nice=10
CPUAffinity=0 1

[Install]
WantedBy=multi-user.target
"

if [ "${ROOT_RO}" -eq 0 ] && [ -w /etc/systemd/system ]; then
  printf '%s' "${UNIT_BODY}" > /etc/systemd/system/carrot-jetlink-admin.service
  systemctl daemon-reload
  systemctl enable --now carrot-jetlink-admin.service
  echo "[install_admin] installed persistent service carrot-jetlink-admin.service on :${PORT} (state=${STATE_DIR})"
else
  # Protected read-only root: do not remount writable. Start immediately as a
  # runtime systemd unit; re-run this script after reboot (or wire from a user boot hook).
  mkdir -p /run/systemd/system
  printf '%s' "${UNIT_BODY}" > /run/systemd/system/carrot-jetlink-admin.service
  systemctl daemon-reload
  systemctl restart carrot-jetlink-admin.service
  echo "[install_admin] root is read-only (protected): started runtime unit carrot-jetlink-admin.service on :${PORT} (state=${STATE_DIR})"
  echo "[install_admin] files persisted in ${INSTALL_ROOT} across signed runtime updates."
fi
