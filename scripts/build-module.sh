#!/usr/bin/env bash
set -euo pipefail

# Build ONLY the patched qcom_battmgr.ko out-of-tree against an existing
# sm8550-mainline kernel build directory OR automatically prepare headers in a
# temporary directory from --ksrc + /proc/config.gz (no full kernel rebuild,
# zero changes to --ksrc).

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCH_DIR="${REPO_ROOT}/kernel"
OUT_DIR="${REPO_ROOT}/build"

KSRC=""
KOUT=""
KCONFIG=""
ARCH_VAL="${ARCH:-arm64}"
LLVM_VAL="${LLVM:-auto}"
JOBS="${JOBS:-$(nproc)}"

usage() {
  cat <<EOF
Usage: $(basename "$0") --ksrc <kernel-src> [--kout <kernel-build-out>] [--config <path>] [options]

Build a standalone patched qcom_battmgr.ko matching the exact vermagic of the
target kernel (no full kernel rebuild, no changes to --ksrc).

Options:
  --ksrc <dir>       Path to sm8550-mainline kernel source (must contain drivers/power/supply/qcom_battmgr.c)
  --kout <dir>       Optional path to existing kernel build output (containing .config and Module.symvers).
                     If omitted, prepares a lightweight temporary build tree from --ksrc + --config (/proc/config.gz).
  --config <file>    Kernel .config (or .gz) used when --kout is omitted [default: /proc/config.gz]
  --out <dir>        Output directory for built qcom_battmgr.ko(.zst) [default: ./build]
  --llvm <0|1|auto>  Use LLVM=1 toolchain [default: auto-detected from .config]
  -j, --jobs <N>     Parallel make jobs [default: nproc]
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ksrc)   KSRC="$2"; shift 2 ;;
    --kout)   KOUT="$2"; shift 2 ;;
    --config) KCONFIG="$2"; shift 2 ;;
    --out)    OUT_DIR="$2"; shift 2 ;;
    --llvm)   LLVM_VAL="$2"; shift 2 ;;
    -j|--jobs) JOBS="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$KSRC" ]]; then
  if [[ -f "/lib/modules/$(uname -r)/build/drivers/power/supply/qcom_battmgr.c" ]]; then
    KSRC="/lib/modules/$(uname -r)/build"
  else
    echo "Error: --ksrc is required (path to sm8550-mainline kernel source)." >&2
    exit 1
  fi
fi

KSRC="$(cd "$KSRC" && pwd)"

ORIG_C="${KSRC}/drivers/power/supply/qcom_battmgr.c"
if [[ ! -f "$ORIG_C" ]]; then
  echo "Error: not found: $ORIG_C" >&2
  exit 1
fi
shopt -s nullglob
PATCH_FILES=("${PATCH_DIR}"/[0-9][0-9][0-9][0-9]-*.patch)
shopt -u nullglob
if [[ ${#PATCH_FILES[@]} -eq 0 ]]; then
  echo "Error: no kernel patch files found in ${PATCH_DIR}" >&2
  exit 1
fi

TMPDIR="$(mktemp -d)"
cleanup() { rm -rf "$TMPDIR"; }
trap cleanup EXIT

MODPOST_EXTRA=()

if [[ -z "$KOUT" ]]; then
  if [[ -f "${KSRC}/Module.symvers" && -f "${KSRC}/.config" ]]; then
    KOUT="$KSRC"
  elif [[ -f "/lib/modules/$(uname -r)/build/Module.symvers" && -f "/lib/modules/$(uname -r)/build/.config" ]]; then
    KOUT="/lib/modules/$(uname -r)/build"
  else
    # Prepare minimal out-of-tree Kbuild metadata from --ksrc + /proc/config.gz
    KOUT="${TMPDIR}/kout"
    mkdir -p "$KOUT"
    if [[ -z "$KCONFIG" ]]; then
      if [[ -r /proc/config.gz ]]; then
        KCONFIG="/proc/config.gz"
      elif [[ -r "/boot/config-$(uname -r)" ]]; then
        KCONFIG="/boot/config-$(uname -r)"
      else
        echo "Error: --kout not supplied and no /proc/config.gz or /boot/config-$(uname -r) found." >&2
        exit 1
      fi
    fi
    if [[ "$KCONFIG" == *.gz ]]; then
      gzip -dc "$KCONFIG" > "${KOUT}/.config"
    else
      cp "$KCONFIG" "${KOUT}/.config"
    fi
    if [[ "$LLVM_VAL" == "auto" ]]; then
      if grep -q '^CONFIG_CC_IS_CLANG=y$' "${KOUT}/.config"; then
        LLVM_VAL=1
      else
        LLVM_VAL=0
      fi
    fi
    PREP_ARGS=(
      -C "$KSRC"
      "O=${KOUT}"
      "ARCH=${ARCH_VAL}"
      "-j${JOBS}"
    )
    if [[ "$LLVM_VAL" == "1" ]]; then
      PREP_ARGS+=("LLVM=1")
    fi
    echo "==> Preparing lightweight kernel headers from ${KCONFIG}..."
    make "${PREP_ARGS[@]}" olddefconfig modules_prepare
    MODPOST_EXTRA+=("KBUILD_MODPOST_WARN=1")
  fi
fi

KOUT="$(cd "$KOUT" && pwd)"
if [[ ! -f "${KOUT}/.config" ]]; then
  echo "Error: --kout ($KOUT) must contain .config." >&2
  exit 1
fi

if [[ "$LLVM_VAL" == "auto" ]]; then
  if grep -q '^CONFIG_CC_IS_CLANG=y$' "${KOUT}/.config"; then
    LLVM_VAL=1
  else
    LLVM_VAL=0
  fi
fi

MODDIR="${TMPDIR}/mod"
mkdir -p "${MODDIR}/drivers/power/supply"
cp "$ORIG_C" "${MODDIR}/drivers/power/supply/qcom_battmgr.c"

echo "==> Applying ${#PATCH_FILES[@]} kernel patch(es) in temporary workspace..."
(
  cd "$MODDIR"
  for pfile in "${PATCH_FILES[@]}"; do
    echo "    -> $(basename "$pfile")"
    patch -p1 --batch --forward < "$pfile"
  done
)

mv "${MODDIR}/drivers/power/supply/qcom_battmgr.c" "${MODDIR}/qcom_battmgr.c"

cat > "${MODDIR}/Kbuild" <<'EOF'
obj-m := qcom_battmgr.o
EOF

MAKE_ARGS=(
  -C "$KOUT"
  "M=${MODDIR}"
  "ARCH=${ARCH_VAL}"
  "-j${JOBS}"
)
if [[ "$LLVM_VAL" == "1" ]]; then
  MAKE_ARGS+=("LLVM=1")
fi
if [[ ${#MODPOST_EXTRA[@]} -gt 0 ]]; then
  MAKE_ARGS+=("${MODPOST_EXTRA[@]}")
fi

echo "==> Building qcom_battmgr.ko (ARCH=${ARCH_VAL}, LLVM=${LLVM_VAL})..."
make "${MAKE_ARGS[@]}" modules

KO_PATH="${MODDIR}/qcom_battmgr.ko"
if [[ ! -f "$KO_PATH" ]]; then
  echo "Error: build finished without producing qcom_battmgr.ko" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
cp "$KO_PATH" "${OUT_DIR}/qcom_battmgr.ko"

if command -v zstd >/dev/null 2>&1; then
  zstd -q -f -19 "${OUT_DIR}/qcom_battmgr.ko" -o "${OUT_DIR}/qcom_battmgr.ko.zst"
fi

echo "==> Verifying built module..."
if command -v modinfo >/dev/null 2>&1; then
  modinfo "${OUT_DIR}/qcom_battmgr.ko" | grep -E '^(filename|description|license|vermagic|depends|alias):' || true
fi

if command -v nm >/dev/null 2>&1; then
  if nm "${OUT_DIR}/qcom_battmgr.ko" | grep -F '__ksymtab_qcom_battmgr_set_keyboard_plugin' >/dev/null; then
    echo "OK: preserved exported symbol qcom_battmgr_set_keyboard_plugin"
  else
    echo "WARNING: qcom_battmgr_set_keyboard_plugin export not found in nm output!" >&2
    exit 1
  fi
fi

KREL=""
if [[ -f "${KOUT}/include/config/kernel.release" ]]; then
  KREL="$(cat "${KOUT}/include/config/kernel.release")"
  echo "Target kernel release : ${KREL}"
  echo "Running kernel release: $(uname -r)"
  if [[ "$KREL" != "$(uname -r)" ]]; then
    echo "NOTE: built vermagic (${KREL}) differs from currently running kernel ($(uname -r))."
  fi
fi

echo "==> Output ready:"
ls -lh "${OUT_DIR}"/qcom_battmgr.ko*
