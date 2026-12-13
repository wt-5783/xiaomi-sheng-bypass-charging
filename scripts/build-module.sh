#!/usr/bin/env bash
set -euo pipefail

# Build ONLY the patched qcom_battmgr.ko out-of-tree against an existing
# sm8550-mainline kernel build directory without modifying the kernel source tree.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCH_FILE="${REPO_ROOT}/kernel/0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch"
OUT_DIR="${REPO_ROOT}/build"

KSRC=""
KOUT=""
ARCH_VAL="${ARCH:-arm64}"
LLVM_VAL="${LLVM:-auto}"
JOBS="${JOBS:-$(nproc)}"

usage() {
  cat <<EOF
Usage: $(basename "$0") --ksrc <kernel-src> --kout <kernel-build-out> [options]

Build a standalone patched qcom_battmgr.ko matching the exact vermagic of an
existing kernel build (no full kernel rebuild, no changes to --ksrc).

Options:
  --ksrc <dir>    Path to sm8550-mainline kernel source (must contain drivers/power/supply/qcom_battmgr.c)
  --kout <dir>    Path to kernel build output directory (containing .config, Module.symvers, include/config/kernel.release).
                  Defaults to --ksrc if built in-tree, or /lib/modules/\$(uname -r)/build if present.
  --out <dir>     Output directory for built qcom_battmgr.ko(.zst) [default: ./build]
  --llvm <0|1|auto>  Use LLVM=1 toolchain [default: auto-detected from .config]
  -j, --jobs <N>  Parallel make jobs [default: nproc]
  -h, --help      Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ksrc) KSRC="$2"; shift 2 ;;
    --kout) KOUT="$2"; shift 2 ;;
    --out)  OUT_DIR="$2"; shift 2 ;;
    --llvm) LLVM_VAL="$2"; shift 2 ;;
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

if [[ -z "$KOUT" ]]; then
  if [[ -f "${KSRC}/Module.symvers" ]]; then
    KOUT="$KSRC"
  elif [[ -f "/lib/modules/$(uname -r)/build/Module.symvers" ]]; then
    KOUT="/lib/modules/$(uname -r)/build"
  else
    echo "Error: --kout is required (path to kernel build output containing Module.symvers)." >&2
    exit 1
  fi
fi

KSRC="$(cd "$KSRC" && pwd)"
KOUT="$(cd "$KOUT" && pwd)"

ORIG_C="${KSRC}/drivers/power/supply/qcom_battmgr.c"
if [[ ! -f "$ORIG_C" ]]; then
  echo "Error: not found: $ORIG_C" >&2
  exit 1
fi
if [[ ! -f "$PATCH_FILE" ]]; then
  echo "Error: patch file not found: $PATCH_FILE" >&2
  exit 1
fi
if [[ ! -f "${KOUT}/Module.symvers" || ! -f "${KOUT}/.config" ]]; then
  echo "Error: --kout ($KOUT) must contain .config and Module.symvers." >&2
  exit 1
fi

if [[ "$LLVM_VAL" == "auto" ]]; then
  if grep -q '^CONFIG_CC_IS_CLANG=y$' "${KOUT}/.config"; then
    LLVM_VAL=1
  else
    LLVM_VAL=0
  fi
fi

TMPDIR="$(mktemp -d)"
cleanup() { rm -rf "$TMPDIR"; }
trap cleanup EXIT

mkdir -p "${TMPDIR}/drivers/power/supply"
cp "$ORIG_C" "${TMPDIR}/drivers/power/supply/qcom_battmgr.c"

echo "==> Applying kernel patch in temporary workspace..."
(
  cd "$TMPDIR"
  patch -p1 --batch --forward < "$PATCH_FILE"
)

mv "${TMPDIR}/drivers/power/supply/qcom_battmgr.c" "${TMPDIR}/qcom_battmgr.c"

cat > "${TMPDIR}/Kbuild" <<'EOF'
obj-m := qcom_battmgr.o
EOF

MAKE_ARGS=(
  -C "$KOUT"
  "M=${TMPDIR}"
  "ARCH=${ARCH_VAL}"
  "-j${JOBS}"
)
if [[ "$LLVM_VAL" == "1" ]]; then
  MAKE_ARGS+=("LLVM=1")
fi

echo "==> Building qcom_battmgr.ko (ARCH=${ARCH_VAL}, LLVM=${LLVM_VAL})..."
make "${MAKE_ARGS[@]}" modules

KO_PATH="${TMPDIR}/qcom_battmgr.ko"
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
