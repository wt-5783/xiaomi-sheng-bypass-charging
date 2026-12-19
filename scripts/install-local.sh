#!/usr/bin/env bash
set -euo pipefail

# Install or uninstall xiaomi-sheng-bypass-charging userspace components:
#   - /usr/lib/xiaomi-sheng-bypass-charging/sheng_bypass_charging/*.py
#   - /usr/bin/sheng-bypass-charging{,-gui,-tray}
#   - /etc/xiaomi-sheng-bypass-charging.conf (preserved if already present)
#   - /usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules
#   - /usr/share/polkit-1/actions/org.xiaomi.sheng-bypass-charging.policy
#   - /usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service
#   - /usr/lib/systemd/system/xiaomi-sheng-bypass-charging-module.service
#   - /usr/lib/systemd/user/xiaomi-sheng-bypass-charging-tray.service
#   - /usr/share/applications/org.xiaomi.ShengBypassCharging.desktop
#   - /usr/share/icons/hicolor/scalable/apps/xiaomi-sheng-bypass-charging.svg

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION="install"
DESTDIR=""
NO_SYSTEMD=0

usage() {
  cat <<EOF
Usage: pkexec/sudo $(basename "$0") [--install|--uninstall] [--destdir <dir>] [--no-systemd]

Options:
  --install        Install CLI, GUI, tray daemon, udev, Polkit, systemd units, and desktop entry [default]
  --uninstall      Remove installed files (preserves /etc/xiaomi-sheng-bypass-charging.conf)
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
  echo "Error: please run as root (e.g. pkexec $0 --${ACTION})." >&2
  exit 1
fi

LIB_DIR="${DESTDIR}/usr/lib/xiaomi-sheng-bypass-charging/sheng_bypass_charging"

if [[ "$ACTION" == "uninstall" ]]; then
  if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
    systemctl disable --now xiaomi-sheng-bypass-charging.service 2>/dev/null || true
    systemctl disable xiaomi-sheng-bypass-charging-module.service 2>/dev/null || true
  fi
  rm -rf "${DESTDIR}/usr/lib/xiaomi-sheng-bypass-charging"
  rm -f "${DESTDIR}/usr/bin/sheng-bypass-charging" \
        "${DESTDIR}/usr/bin/sheng-bypass-charging-gui" \
        "${DESTDIR}/usr/bin/sheng-bypass-charging-tray" \
        "${DESTDIR}/usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules" \
        "${DESTDIR}/usr/share/polkit-1/actions/org.xiaomi.sheng-bypass-charging.policy" \
        "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service" \
        "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging-module.service" \
        "${DESTDIR}/usr/lib/systemd/user/xiaomi-sheng-bypass-charging-tray.service" \
        "${DESTDIR}/usr/share/applications/org.xiaomi.ShengBypassCharging.desktop" \
        "${DESTDIR}/usr/share/icons/hicolor/scalable/apps/xiaomi-sheng-bypass-charging.svg"
  if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
    systemctl daemon-reload 2>/dev/null || true
    udevadm control --reload-rules 2>/dev/null || true
  fi
  echo "Uninstalled xiaomi-sheng-bypass-charging userspace files (preserved ${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf)."
  exit 0
fi

install -d -m 0755 "$LIB_DIR"
for pyfile in "${REPO_ROOT}"/src/sheng_bypass_charging/*.py; do
  install -m 0644 "$pyfile" "${LIB_DIR}/$(basename "$pyfile")"
done
install -Dm755 "${REPO_ROOT}/scripts/udev-set-perms" \
  "${DESTDIR}/usr/lib/xiaomi-sheng-bypass-charging/udev-set-perms"
install -Dm755 "${REPO_ROOT}/scripts/ensure-module-loaded" \
  "${DESTDIR}/usr/lib/xiaomi-sheng-bypass-charging/ensure-module-loaded"

install -Dm755 "${REPO_ROOT}/bin/sheng-bypass-charging" \
  "${DESTDIR}/usr/bin/sheng-bypass-charging"
install -Dm755 "${REPO_ROOT}/bin/sheng-bypass-charging-gui" \
  "${DESTDIR}/usr/bin/sheng-bypass-charging-gui"
install -Dm755 "${REPO_ROOT}/bin/sheng-bypass-charging-tray" \
  "${DESTDIR}/usr/bin/sheng-bypass-charging-tray"

install -Dm644 "${REPO_ROOT}/udev/90-xiaomi-sheng-bypass-charging.rules" \
  "${DESTDIR}/usr/lib/udev/rules.d/90-xiaomi-sheng-bypass-charging.rules"
install -Dm644 "${REPO_ROOT}/polkit/org.xiaomi.sheng-bypass-charging.policy" \
  "${DESTDIR}/usr/share/polkit-1/actions/org.xiaomi.sheng-bypass-charging.policy"
install -Dm644 "${REPO_ROOT}/systemd/xiaomi-sheng-bypass-charging.service" \
  "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging.service"
install -Dm644 "${REPO_ROOT}/systemd/xiaomi-sheng-bypass-charging-module.service" \
  "${DESTDIR}/usr/lib/systemd/system/xiaomi-sheng-bypass-charging-module.service"
install -Dm644 "${REPO_ROOT}/systemd/xiaomi-sheng-bypass-charging-tray.service" \
  "${DESTDIR}/usr/lib/systemd/user/xiaomi-sheng-bypass-charging-tray.service"
install -Dm644 "${REPO_ROOT}/desktop/org.xiaomi.ShengBypassCharging.desktop" \
  "${DESTDIR}/usr/share/applications/org.xiaomi.ShengBypassCharging.desktop"
install -Dm644 "${REPO_ROOT}/desktop/xiaomi-sheng-bypass-charging.svg" \
  "${DESTDIR}/usr/share/icons/hicolor/scalable/apps/xiaomi-sheng-bypass-charging.svg"

if [[ -n "$DESTDIR" || ! -f "${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf" ]]; then
  install -Dm644 "${REPO_ROOT}/config/xiaomi-sheng-bypass-charging.conf" \
    "${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf"
else
  echo "Preserving existing ${DESTDIR}/etc/xiaomi-sheng-bypass-charging.conf"
fi

if [[ -z "$DESTDIR" && -f /etc/xiaomi-sheng-bypass-charging.conf ]]; then
  for grp in wheel sudo plugdev; do
    if getent group "$grp" >/dev/null 2>&1; then
      chgrp "$grp" /etc/xiaomi-sheng-bypass-charging.conf 2>/dev/null || true
      chmod 0664 /etc/xiaomi-sheng-bypass-charging.conf 2>/dev/null || true
      break
    fi
  done
fi

if [[ "$NO_SYSTEMD" -eq 0 && -d /run/systemd/system ]]; then
  systemctl daemon-reload
  systemctl enable xiaomi-sheng-bypass-charging-module.service
  systemctl enable xiaomi-sheng-bypass-charging.service
  udevadm control --reload-rules
  udevadm trigger --subsystem-match=power_supply --sysname-match=qcom-battmgr-bat || true
  if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor 2>/dev/null || true
  fi
  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications 2>/dev/null || true
  fi
  echo "Enabled xiaomi-sheng-bypass-charging services and reloaded udev/desktop caches."
fi

echo "Installed xiaomi-sheng-bypass-charging userspace tools (CLI + GUI + Denial Tray)."
