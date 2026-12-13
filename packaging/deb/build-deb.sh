#!/usr/bin/env bash
set -euo pipefail

# Build a Debian/Ubuntu .deb package for xiaomi-sheng-bypass-charging userspace tools.
# Compatible with both `dpkg -i` on debian-sheng and `deb2pkg.sh` on archlinux-sheng.
# Uses `dpkg-deb` when available, or falls back to standard `ar` + `tar` on Arch.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEB_DIR="${REPO_ROOT}/packaging/deb"
OUT_DIR="${1:-${REPO_ROOT}/dist}"

PKG_NAME="$(awk -F': ' '/^Package:/{print $2; exit}' "${DEB_DIR}/DEBIAN/control")"
PKG_VER="$(awk -F': ' '/^Version:/{print $2; exit}' "${DEB_DIR}/DEBIAN/control")"
PKG_ARCH="$(awk -F': ' '/^Architecture:/{print $2; exit}' "${DEB_DIR}/DEBIAN/control")"
DEB_FILE="${OUT_DIR}/${PKG_NAME}_${PKG_VER}_${PKG_ARCH}.deb"

STAGE="$(mktemp -d)"
cleanup() { rm -rf "$STAGE"; }
trap cleanup EXIT

ROOTFS="${STAGE}/root"
mkdir -p "$ROOTFS" "$OUT_DIR"

"${REPO_ROOT}/scripts/install-local.sh" --install --destdir "$ROOTFS" --no-systemd
install -Dm644 "${REPO_ROOT}/LICENSE" \
  "${ROOTFS}/usr/share/doc/${PKG_NAME}/copyright"
install -Dm644 "${REPO_ROOT}/README.md" \
  "${ROOTFS}/usr/share/doc/${PKG_NAME}/README.md"

mkdir -p "${ROOTFS}/DEBIAN"
install -m644 "${DEB_DIR}/DEBIAN/control" "${ROOTFS}/DEBIAN/control"
install -m644 "${DEB_DIR}/DEBIAN/conffiles" "${ROOTFS}/DEBIAN/conffiles"
install -m755 "${DEB_DIR}/DEBIAN/postinst" "${ROOTFS}/DEBIAN/postinst"
install -m755 "${DEB_DIR}/DEBIAN/postrm" "${ROOTFS}/DEBIAN/postrm"

if command -v dpkg-deb >/dev/null 2>&1; then
  dpkg-deb --root-owner-group --build "$ROOTFS" "$DEB_FILE"
else
  # Pure tar + ar fallback for Arch / non-Debian build hosts
  printf '2.0\n' > "${STAGE}/debian-binary"
  tar --owner=0 --group=0 -czf "${STAGE}/control.tar.gz" -C "${ROOTFS}/DEBIAN" .
  tar --owner=0 --group=0 --exclude='./DEBIAN' -czf "${STAGE}/data.tar.gz" -C "${ROOTFS}" .
  rm -f "$DEB_FILE"
  (
    cd "$STAGE"
    ar rcs "$DEB_FILE" debian-binary control.tar.gz data.tar.gz
  )
fi

echo "Built package: ${DEB_FILE}"
ls -lh "$DEB_FILE"
