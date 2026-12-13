#!/usr/bin/env bash
set -euo pipefail

# Install or uninstall the built qcom_battmgr.ko(.zst) override into
# /usr/lib/modules/<krel>/updates/xiaomi-sheng-bypass-charging/ so depmod prioritizes it
# over the stock kernel/drivers/power/supply/qcom_battmgr.ko.zst without
# overwriting kernel-package-owned files.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODULE_FILE=""
KREL="$(uname -r)"
ACTION=""

usage() {
  cat <<EOF
Usage: sudo $(basename "$0") --install|--uninstall [options]

Options:
  --install           Install built qcom_battmgr.ko(.zst) into /usr/lib/modules/<krel>/updates/
  --uninstall         Remove override module and restore stock qcom_battmgr
  --module <path>     Path to qcom_battmgr.ko or qcom_battmgr.ko.zst
                      [default: ./build/qcom_battmgr.ko.zst or ./build/qcom_battmgr.ko]
  --krel <release>    Target kernel release [default: \$(uname -r)]
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install)   ACTION="install"; shift ;;
    --uninstall) ACTION="uninstall"; shift ;;
    --module)    MODULE_FILE="$2"; shift 2 ;;
    --krel)      KREL="$2"; shift 2 ;;
    -h|--help)   usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$ACTION" ]]; then
  usage >&2
  exit 2
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Error: please run as root (e.g. sudo $0 --${ACTION})." >&2
  exit 1
fi

MOD_BASE="/usr/lib/modules/${KREL}"
if [[ ! -d "$MOD_BASE" ]]; then
  echo "Error: kernel modules directory not found: $MOD_BASE" >&2
  exit 1
fi

UPDATES_DIR="${MOD_BASE}/updates/xiaomi-sheng-bypass-charging"

if [[ "$ACTION" == "uninstall" ]]; then
  rm -f "${UPDATES_DIR}/qcom_battmgr.ko" "${UPDATES_DIR}/qcom_battmgr.ko.zst"
  rmdir --ignore-fail-on-non-empty "$UPDATES_DIR" 2>/dev/null || true
  depmod -a "$KREL"
  echo "Removed qcom_battmgr override for ${KREL} and ran depmod -a."
  echo "Reboot (or reload qcom_battmgr) to return to the stock module."
  exit 0
fi

if [[ -z "$MODULE_FILE" ]]; then
  if [[ -f "${REPO_ROOT}/build/qcom_battmgr.ko.zst" ]]; then
    MODULE_FILE="${REPO_ROOT}/build/qcom_battmgr.ko.zst"
  elif [[ -f "${REPO_ROOT}/build/qcom_battmgr.ko" ]]; then
    MODULE_FILE="${REPO_ROOT}/build/qcom_battmgr.ko"
  else
    echo "Error: no built module found in ${REPO_ROOT}/build/. Run scripts/build-module.sh first." >&2
    exit 1
  fi
fi

if [[ ! -f "$MODULE_FILE" ]]; then
  echo "Error: module file not found: $MODULE_FILE" >&2
  exit 1
fi

if command -v modinfo >/dev/null 2>&1; then
  VERMAGIC="$(modinfo -F vermagic "$MODULE_FILE" 2>/dev/null || true)"
  if [[ -n "$VERMAGIC" && "$VERMAGIC" != "${KREL} "* ]]; then
    echo "Error: module vermagic '${VERMAGIC}' does not match target kernel '${KREL}'!" >&2
    exit 1
  fi
fi

install -d -m 0755 "$UPDATES_DIR"
rm -f "${UPDATES_DIR}/qcom_battmgr.ko" "${UPDATES_DIR}/qcom_battmgr.ko.zst"
BASENAME="$(basename "$MODULE_FILE")"
install -m 0644 "$MODULE_FILE" "${UPDATES_DIR}/${BASENAME}"

depmod -a "$KREL"

RESOLVED="$(modinfo -k "$KREL" -n qcom_battmgr 2>/dev/null || true)"
echo "Installed override: ${UPDATES_DIR}/${BASENAME}"
echo "modinfo resolves qcom_battmgr -> ${RESOLVED}"
echo
echo "Next step: reboot (recommended) or live-reload if no dependent module blocks unload:"
echo "  sudo systemctl reboot"
echo "  # Or live reload (note: hid_nanosic_wn8030 uses qcom_battmgr_set_keyboard_plugin):"
echo "  # sudo modprobe -r hid_nanosic_wn8030 qcom_battmgr && sudo modprobe qcom_battmgr hid_nanosic_wn8030"
