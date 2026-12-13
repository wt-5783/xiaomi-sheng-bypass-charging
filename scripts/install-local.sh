#!/usr/bin/env bash
set -euo pipefail

# Install or uninstall xiaomi-sheng-bypass-charging userspace components:
#   - /usr/bin/sheng-bypass-charging
#   - /etc/xiaomi-sheng-bypass-charging.conf (preserved if already present)
#   - /usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules
#   - /usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION="install"
DESTDIR=""
NO_SYSTEMD=0

usage() {
  cat <<EOF
Usage: sudo $(basename "$0") [--install|--uninstall] [--destdir <dir>] [--no-systemd]

Options:
  --install        Install CLI, udev rule, systemd unit, and default config [default]
  --uninstall      Remove installed CLI, udev rule, and systemd unit (keeps /etc config)
  --destdir <dir>  Stage installation under <dir> (for packaging; implies --no-systemd)
  --no-systemd     Skip systemctl/udevadm live reload commands
  -h, --help       Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install)    ACTION="install"; shift ;;
    --uninstall)  ACTION="uninstall"; shift ;;
    --destdir)    DESTDIR="$2"; NO_SYSTEMD=1; shift 2 ;;
    --no-systemd) NO_SYSTEMD=1; shift ;;
    -h|--help)    usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$DESTDIR" && "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Error: please run as root (e.g. sudo $0 --${ACTION})." >&2
  exit 1
fi

if [[ "$ACTION" == "uninstall" ]]; then
  if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
    systemctl disable --now xiaomi-sheng-bypass-charging.service 2>/dev/null || true
  fi
  rm -f "${DESTDIR}/usr/bin/sheng-bypass-charging"
  rm -f "${DESTDIR}/usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules"
  rm -f "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service"
  if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
    systemctl daemon-reload 2>/dev/null || true
    udevadm control --reload-rules 2>/dev/null || true
  fi
  echo "Uninstalled xiaomi-sheng-bypass-charging userspace files (preserved ${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf)."
  exit 0
fi

install -Dm755 "${REPO_ROOT}/bin/sheng-bypass-charging" \
  "${DESTDIR}/usr/bin/sheng-bypass-charging"
install -Dm644 "${REPO_ROOT}/udev/90-xiaomi-sheng-bypass-charging.rules" \
  "${DESTDIR}/usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules"
install -Dm644 "${REPO_ROOT}/systemd/xiaomi-sheng-bypass-charging.service" \
  "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service"

if [[ -n "$DESTDIR" || ! -f "${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf" ]]; then
  install -Dm644 "${REPO_ROOT}/config/xiaomi-sheng-bypass-charging.conf" \
    "${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf"
else
  echo "Preserving existing ${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf"
fi

if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
  systemctl daemon-reload
  systemctl enable xiaomi-sheng-bypass-charging.service
  udevadm control --reload-rules
  udevadm trigger --subsystem-match=power_supply --sysname-match=qcom-battmgr-bat || true
  echo "Enabled xiaomi-sheng-bypass-charging.service and reloaded udev rules."
fi

echo "Installed xiaomi-sheng-bypass-charging userspace tools."
