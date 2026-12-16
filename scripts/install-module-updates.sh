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
DO_RELOAD=0
FORCE_RELOAD=0

usage() {
  cat <<EOF
Usage: pkexec/sudo $(basename "$0") --install|--uninstall [options]

Options:
  --install           Install built qcom_battmgr.ko(.zst) into /usr/lib/modules/<krel>/updates/
  --uninstall         Remove override module and restore stock qcom_battmgr
  --reload            Attempt live module reload without reboot (skips if stock unpatched
                      module is active under a live desktop to avoid upstream unload race)
  --force-reload      Force live module reload even from stock unpatched qcom_battmgr
  --module <path>     Path to qcom_battmgr.ko or qcom_battmgr.ko.zst
                      [default: ./build/qcom_battmgr.ko.zst or ./build/qcom_battmgr.ko]
  --krel <release>    Target kernel release [default: \$(uname -r)]
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --install)      ACTION="install"; shift ;;
    --uninstall)    ACTION="uninstall"; shift ;;
    --reload)       DO_RELOAD=1; shift ;;
    --force-reload) DO_RELOAD=1; FORCE_RELOAD=1; shift ;;
    --module)       MODULE_FILE="$2"; shift 2 ;;
    --krel)         KREL="$2"; shift 2 ;;
    -h|--help)      usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$ACTION" ]]; then
  usage >&2
  exit 2
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Error: please run as root (e.g. pkexec $0 --${ACTION})." >&2
  exit 1
fi

MOD_BASE="/usr/lib/modules/${KREL}"
if [[ ! -d "$MOD_BASE" ]]; then
  echo "Error: kernel modules directory not found: $MOD_BASE" >&2
  exit 1
fi

UPDATES_DIR="${MOD_BASE}/updates/xiaomi-sheng-bypass-charging"

attempt_live_reload() {
  if [[ "$KREL" != "$(uname -r)" ]]; then
    echo "Skipping live reload: target kernel ($KREL) != running kernel ($(uname -r))."
    return 0
  fi

  # Stock unpatched qcom_battmgr (no charge_behaviour ABI) lacks our teardown
  # locking fix for pmic_glink_client_release(). Unloading it while Denial,
  # UPower, or Droidloom healthd are polling power_supply sysfs can trigger an
  # upstream kernel UAF Oops and wedge rmmod until forced reboot.
  if [[ "$FORCE_RELOAD" -eq 0 ]] && \
     grep -q '^qcom_battmgr ' /proc/modules 2>/dev/null && \
     [[ ! -e /sys/class/power_supply/qcom-battmgr-bat/charge_behaviour ]] && \
     (pgrep -x deniald >/dev/null 2>&1 || pgrep -x upowerd >/dev/null 2>&1 || pgrep -x healthd >/dev/null 2>&1); then
    echo "WARN: Stock unpatched qcom_battmgr is currently loaded under an active desktop."
    echo "      Skipping live unload to avoid upstream PMIC GLINK teardown race."
    echo "      Reboot to load the override cleanly at early boot via xiaomi-sheng-bypass-charging-module.service"
    echo "      (or pass --force-reload if all power_supply consumers are stopped)."
    return 0
  fi

  echo "==> Attempting live reload of qcom_battmgr..."
  local devauth_was_active=0
  local upower_was_active=0
  local nanosic_was_loaded=0

  if systemctl is-active --quiet upower.service 2>/dev/null; then
    upower_was_active=1
    systemctl stop upower.service || true
  fi
  if systemctl is-active --quiet xiaomi-sheng-devauth.service 2>/dev/null; then
    devauth_was_active=1
    systemctl stop xiaomi-sheng-devauth.service || true
    sleep 0.3
  fi

  if lsmod | awk '{print $1}' | grep -Fx hid_nanosic_wn8030 >/dev/null; then
    nanosic_was_loaded=1
    if ! modprobe -r hid_nanosic_wn8030 2>/dev/null; then
      echo "WARN: hid_nanosic_wn8030 is still busy; live reload deferred until reboot."
      if [[ "$devauth_was_active" -eq 1 ]]; then
        systemctl start xiaomi-sheng-devauth.service || true
      fi
      if [[ "$upower_was_active" -eq 1 ]]; then
        systemctl start upower.service || true
      fi
      return 1
    fi
  fi

  if ! modprobe -r qcom_battmgr 2>/dev/null; then
    echo "WARN: qcom_battmgr is still busy; live reload deferred until reboot."
    if [[ "$nanosic_was_loaded" -eq 1 ]]; then
      modprobe hid_nanosic_wn8030 || true
    fi
    if [[ "$devauth_was_active" -eq 1 ]]; then
      systemctl start xiaomi-sheng-devauth.service || true
    fi
    if [[ "$upower_was_active" -eq 1 ]]; then
      systemctl start upower.service || true
    fi
    return 1
  fi

  modprobe qcom_battmgr
  if [[ "$nanosic_was_loaded" -eq 1 ]]; then
    modprobe hid_nanosic_wn8030 || true
  fi
  if [[ "$devauth_was_active" -eq 1 ]]; then
    sleep 0.4
    systemctl start xiaomi-sheng-devauth.service || true
  fi

  # Wait briefly for PMIC GLINK PDR and trigger udev + UPower re-probe
  for _ in $(seq 1 20); do
    if [[ -e /sys/class/power_supply/qcom-battmgr-bat/capacity ]]; then
      break
    fi
    sleep 0.25
  done
  udevadm trigger --subsystem-match=power_supply --sysname-match=qcom-battmgr-bat || true
  if [[ "$upower_was_active" -eq 1 ]]; then
    systemctl start upower.service || true
  fi
  echo "OK: live-reloaded qcom_battmgr successfully without reboot!"
  return 0
}

if [[ "$ACTION" == "uninstall" ]]; then
  rm -f "${UPDATES_DIR}/qcom_battmgr.ko" "${UPDATES_DIR}/qcom_battmgr.ko.zst"
  rmdir --ignore-fail-on-non-empty "$UPDATES_DIR" 2>/dev/null || true
  depmod -a "$KREL"
  echo "Removed qcom_battmgr override for ${KREL} and ran depmod -a."
  if [[ "$DO_RELOAD" -eq 1 ]]; then
    attempt_live_reload || echo "Reboot to return to the stock module."
  else
    echo "Reboot (or pass --reload) to return to the stock module."
  fi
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

if [[ "$DO_RELOAD" -eq 1 ]]; then
  attempt_live_reload || echo "Note: live reload could not unload busy module; reboot to activate."
else
  echo
  echo "Next step: run with --reload for live reload, or reboot:"
  echo "  sudo systemctl reboot"
fi
