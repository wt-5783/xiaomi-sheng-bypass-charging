"""Denial / Wayland foreign-toplevel + Waydroid / Droidloom auto-bypass watcher."""

from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import time
from typing import Any, Callable

from .core import (
    BypassError,
    collect_status,
    get_paths,
    load_prefs,
    send_desktop_notification,
    set_mode,
)


@dataclass(frozen=True)
class AndroidAppInfo:
    name: str
    package: str
    source: str  # "droidloom" | "waydroid" | "preset"
    component: str = ""


def detect_environments() -> dict[str, Any]:
    """Detect Denial compositor, Wayland foreign-toplevel support, Droidloom, and Waydroid."""
    desktop = os.environ.get("XDG_CURRENT_DESKTOP") or os.environ.get("DESKTOP_SESSION") or ""
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    wl_sock = Path(xdg_runtime) / wayland_display if (wayland_display and xdg_runtime) else None

    droidloom_bin = shutil.which("droidloomctl")
    droidloom_running = False
    if droidloom_bin:
        try:
            res = subprocess.run(
                [droidloom_bin, "status", "--json"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                info = json.loads(res.stdout)
                droidloom_running = str(info.get("state", "")).lower() == "running"
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    waydroid_bin = shutil.which("waydroid")
    waydroid_running = is_waydroid_session_running()

    return {
        "desktop": desktop or "unknown",
        "is_denial": desktop.lower() == "denial",
        "wayland_available": bool(wl_sock and wl_sock.exists()),
        "droidloom_installed": bool(droidloom_bin),
        "droidloom_running": droidloom_running,
        "waydroid_installed": bool(waydroid_bin),
        "waydroid_running": waydroid_running,
    }


def list_android_apps() -> list[AndroidAppInfo]:
    """Discover installed Droidloom and Waydroid applications plus common game presets."""
    apps: list[AndroidAppInfo] = []
    seen_pkgs: set[str] = set()

    # 1. Droidloom apps via `droidloomctl applications --json`
    droidloom_bin = shutil.which("droidloomctl")
    if droidloom_bin:
        try:
            res = subprocess.run(
                [droidloom_bin, "applications", "--json"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                for item in data.get("applications", []):
                    pkg = str(item.get("package", "")).strip()
                    name = str(item.get("name", pkg)).strip() or pkg
                    comp = str(item.get("component", "")).strip()
                    if pkg and pkg not in seen_pkgs:
                        seen_pkgs.add(pkg)
                        apps.append(AndroidAppInfo(name=name, package=pkg, source="droidloom", component=comp))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    # 2. Waydroid / Droidloom desktop entries in ~/.local/share/applications
    apps_dir = Path.home() / ".local" / "share" / "applications"
    if apps_dir.is_dir():
        for desktop_file in sorted(apps_dir.glob("*.desktop")):
            fname = desktop_file.name.lower()
            if not (fname.startswith("waydroid.") or fname.startswith("droidloom-")):
                continue
            try:
                text = desktop_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            name = ""
            pkg = ""
            for line in text.splitlines():
                if line.startswith("Name=") and not name:
                    name = line.split("=", 1)[1].strip()
                elif line.startswith("X-Droidloom-Package="):
                    pkg = line.split("=", 1)[1].strip()
                elif line.startswith("StartupWMClass=") and not pkg:
                    pkg = line.split("=", 1)[1].strip()
            if fname.startswith("waydroid.") and not pkg:
                pkg = desktop_file.stem  # e.g. waydroid.com.example.game
            if pkg and pkg not in seen_pkgs:
                seen_pkgs.add(pkg)
                src = "waydroid" if fname.startswith("waydroid.") else "droidloom"
                apps.append(AndroidAppInfo(name=name or pkg, package=pkg, source=src))

    # 3. Handy universal presets for Waydroid / Steam games
    presets = [
        AndroidAppInfo(name="Waydroid (任意窗口)", package="waydroid*", source="preset"),
        AndroidAppInfo(name="Steam 游戏 (任意)", package="steam_app_*", source="preset"),
        AndroidAppInfo(name="Gamescope 全屏游戏", package="gamescope", source="preset"),
    ]
    for preset in presets:
        if preset.package not in seen_pkgs:
            apps.append(preset)

    return apps


def is_waydroid_session_running() -> bool:
    """Check whether a Waydroid Android session is actively running."""
    proc_root = Path("/proc")
    try:
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if not cmdline:
                continue
            lower = cmdline.lower()
            if b"waydroid" in lower and (b"session" in lower or b"show-full-ui" in lower):
                return True
    except OSError:
        pass
    return False


def launch_android_app(app: AndroidAppInfo) -> None:
    """Launch a Droidloom or Waydroid app in the background."""
    if app.source == "droidloom":
        cmd = ["droidloomctl", "launch", app.package]
        if app.component:
            cmd.extend(["--component", app.component])
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif app.source == "waydroid":
        pkg = app.package.removeprefix("waydroid.")
        subprocess.Popen(
            ["waydroid", "app", "launch", pkg],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


class ForeignToplevelMonitor:
    """Zero-dependency Wayland `ext_foreign_toplevel_list_v1` event-driven window monitor.

    Works natively on Denial (`deniald`), Niri, Sway, Hyprland, KWin, Cosmic, etc.
    Can be integrated directly into a GLib MainLoop via `fileno()` + `process_events()`,
    or polled non-blockingly.
    """

    def __init__(self) -> None:
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self._globals: dict[str, tuple[int, int]] = {}
        self._list_obj_id = 4
        self._bound = False
        self.windows: dict[int, dict[str, str]] = {}
        self.supported = False

    def connect(self) -> bool:
        self.close()
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
        if not xdg_runtime or not wayland_display:
            return False
        sock_path = os.path.join(xdg_runtime, wayland_display)
        if not os.path.exists(sock_path):
            return False
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.6)
            sock.connect(sock_path)
            self._sock = sock
            self._send(1, 1, struct.pack("<I", 2))  # wl_display.get_registry -> 2
            self._send(1, 0, struct.pack("<I", 3))  # wl_display.sync -> 3
            self._drain_until_callback(3)
            if "ext_foreign_toplevel_list_v1" not in self._globals:
                self.close()
                return False
            gname, gver = self._globals["ext_foreign_toplevel_list_v1"]
            iface_b = b"ext_foreign_toplevel_list_v1\0"
            pad = (4 - len(iface_b) % 4) % 4
            payload = (
                struct.pack("<II", gname, len(iface_b))
                + iface_b
                + (b"\0" * pad)
                + struct.pack("<II", min(gver, 1), self._list_obj_id)
            )
            self._send(2, 0, payload)  # wl_registry.bind
            self._send(1, 0, struct.pack("<I", 5))  # sync -> 5
            self._bound = True
            self._drain_until_callback(5)
            sock.setblocking(False)
            self.supported = True
            return True
        except OSError:
            self.close()
            return False

    def fileno(self) -> int | None:
        if self._sock is None:
            return None
        try:
            return self._sock.fileno()
        except OSError:
            return None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buf.clear()
        self._globals.clear()
        self._bound = False
        self.windows.clear()
        self.supported = False

    def _send(self, obj_id: int, opcode: int, payload: bytes = b"") -> None:
        if self._sock is None:
            return
        size = 8 + len(payload)
        self._sock.sendall(struct.pack("<II", obj_id, (size << 16) | opcode) + payload)

    def _drain_until_callback(self, cb_id: int) -> None:
        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline and self._sock is not None:
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            self._buf.extend(chunk)
            if self._parse_messages(stop_callback=cb_id):
                break

    def process_events(self) -> bool:
        """Read pending Wayland events non-blockingly. Returns True if window state changed."""
        if self._sock is None:
            return False
        changed = False
        try:
            while True:
                chunk = self._sock.recv(65536)
                if not chunk:
                    self.close()
                    return True
                self._buf.extend(chunk)
        except BlockingIOError:
            pass
        except OSError:
            self.close()
            return True
        if self._buf:
            before = {k: dict(v) for k, v in self.windows.items()}
            self._parse_messages()
            changed = self.windows != before
        return changed

    def _parse_messages(self, stop_callback: int | None = None) -> bool:
        hit_cb = False
        while len(self._buf) >= 8:
            obj_id, sz_op = struct.unpack_from("<II", self._buf, 0)
            size = sz_op >> 16
            op = sz_op & 0xFFFF
            if size < 8 or len(self._buf) < size:
                break
            payload = bytes(self._buf[8:size])
            del self._buf[:size]

            if obj_id == 2 and op == 0 and len(payload) >= 12:
                name, slen = struct.unpack_from("<II", payload, 0)
                if 8 + slen <= len(payload):
                    iface = payload[8 : 8 + max(0, slen - 1)].decode("utf-8", "replace")
                    off = 8 + ((slen + 3) & ~3)
                    ver = struct.unpack_from("<I", payload, off)[0] if off + 4 <= len(payload) else 1
                    self._globals[iface] = (name, ver)
            elif stop_callback is not None and obj_id == stop_callback and op == 0:
                hit_cb = True
            elif self._bound and obj_id == self._list_obj_id and op == 0 and len(payload) >= 4:
                hid = struct.unpack_from("<I", payload, 0)[0]
                self.windows[hid] = {"app_id": "", "title": ""}
            elif obj_id in self.windows:
                if op == 0:  # closed
                    self.windows.pop(obj_id, None)
                elif op == 2 and len(payload) >= 4:  # title
                    slen = struct.unpack_from("<I", payload, 0)[0]
                    self.windows[obj_id]["title"] = payload[4 : 4 + max(0, slen - 1)].decode(
                        "utf-8", "replace"
                    )
                elif op == 3 and len(payload) >= 4:  # app_id
                    slen = struct.unpack_from("<I", payload, 0)[0]
                    self.windows[obj_id]["app_id"] = payload[4 : 4 + max(0, slen - 1)].decode(
                        "utf-8", "replace"
                    )
        return hit_cb

    def list_windows(self) -> list[dict[str, str]]:
        return [dict(v) for v in self.windows.values() if v.get("app_id") or v.get("title")]


def match_auto_bypass_windows(
    windows: list[dict[str, str]],
    *,
    scope: str,
    selected_patterns: list[str],
    droidloom_packages: set[str],
    waydroid_session_active: bool = False,
) -> list[str]:
    """Return list of matched app_ids/labels that should trigger auto-bypass."""
    matches: list[str] = []

    def _is_android_app_id(app_id: str) -> bool:
        low = app_id.lower()
        if low == "waydroid" or low.startswith("waydroid.") or low.startswith("droidloom"):
            return True
        if app_id in droidloom_packages:
            return True
        return False

    patterns_lower = [p.strip().lower() for p in selected_patterns if p.strip()]

    for win in windows:
        app_id = win.get("app_id", "").strip()
        if not app_id:
            continue
        low = app_id.lower()
        if scope == "all_android":
            if _is_android_app_id(app_id) or any(fnmatch.fnmatch(low, pat) for pat in patterns_lower):
                if app_id not in matches:
                    matches.append(app_id)
        else:
            if any(fnmatch.fnmatch(low, pat) for pat in patterns_lower):
                if app_id not in matches:
                    matches.append(app_id)

    # Fallback for compositors without foreign-toplevel when Waydroid session is active
    if not matches and waydroid_session_active:
        if scope == "all_android" or any("waydroid" in p for p in patterns_lower):
            matches.append("Waydroid")

    return matches


class AutoBypassController:
    """State machine that engages/restores hardware bypass for Waydroid/Droidloom/game windows."""

    def __init__(
        self,
        *,
        debounce_release_sec: float = 3.0,
        on_state_change: Callable[[str | None], None] | None = None,
    ) -> None:
        self.debounce_release_sec = debounce_release_sec
        self.on_state_change = on_state_change
        self.owned_by_auto = False
        self.saved_mode = "auto"
        self.active_trigger: str | None = None
        self.manual_suppressed = False
        self._clear_since: float | None = None
        self._droidloom_packages: set[str] = set()
        self._last_pkg_refresh = 0.0

    def refresh_known_packages(self, force: bool = False) -> set[str]:
        now = time.monotonic()
        if force or now - self._last_pkg_refresh > 30.0:
            self._last_pkg_refresh = now
            self._droidloom_packages = {
                a.package for a in list_android_apps() if a.source == "droidloom"
            }
        return self._droidloom_packages

    def evaluate(
        self,
        windows: list[dict[str, str]],
        *,
        waydroid_session_active: bool = False,
        prefs: dict[str, Any] | None = None,
        status: dict[str, Any] | None = None,
    ) -> str | None:
        """Evaluate current windows & power state; engage or release auto-bypass safely."""
        cfg = prefs if prefs is not None else load_prefs()
        bat_dir, usb_dir, config_path = get_paths()
        st = status if status is not None else collect_status(bat_dir, usb_dir, config_path)

        if not st.get("kernel_supported"):
            return None

        if not cfg.get("auto_android_enabled", False):
            if self.owned_by_auto:
                self._release(bat_dir, cfg, reason="已关闭自动旁路")
            self.manual_suppressed = False
            self.active_trigger = None
            return None

        pkgs = self.refresh_known_packages()
        matches = match_auto_bypass_windows(
            windows,
            scope=str(cfg.get("auto_android_scope", "all_android")),
            selected_patterns=list(cfg.get("auto_apps", [])),
            droidloom_packages=pkgs,
            waydroid_session_active=waydroid_session_active,
        )

        usb_online = bool(st.get("usb", {}).get("online"))
        current_mode = st.get("charge_behaviour") or "auto"
        only_usb = bool(cfg.get("only_when_usb_online", True))
        should_engage = bool(matches) and (usb_online or not only_usb)

        if should_engage:
            self._clear_since = None
            trigger = matches[0]
            if self.owned_by_auto:
                # Detect if user manually turned bypass off while app stayed open
                if current_mode == "auto":
                    self.owned_by_auto = False
                    self.manual_suppressed = True
                    self.active_trigger = None
                    if self.on_state_change:
                        self.on_state_change(None)
                else:
                    self.active_trigger = trigger
                return self.active_trigger

            if self.manual_suppressed:
                return None

            # Do not hijack if user already manually enabled bypass
            if current_mode != "auto":
                return None

            target_mode = str(cfg.get("auto_android_mode", "inhibit-charge"))
            try:
                set_mode(bat_dir, target_mode)
            except BypassError:
                return None

            self.owned_by_auto = True
            self.saved_mode = current_mode
            self.active_trigger = trigger
            if cfg.get("notify_on_switch", True):
                send_desktop_notification(
                    "已自动开启硬件旁路供电",
                    f"检测到 {trigger} 运行中，切换至 {target_mode}（电池 ~0 mA）",
                )
            if self.on_state_change:
                self.on_state_change(trigger)
            return trigger

        # No matching windows (or USB unplugged when only_when_usb_online=True)
        if not matches:
            self.manual_suppressed = False

        if self.owned_by_auto:
            now = time.monotonic()
            if self._clear_since is None:
                self._clear_since = now
            elif now - self._clear_since >= self.debounce_release_sec:
                prev_trigger = self.active_trigger or "Android 应用"
                self._release(bat_dir, cfg, reason=f"{prev_trigger} 已退出")
        else:
            self._clear_since = None
            self.active_trigger = None

        return self.active_trigger

    def _release(self, bat_dir: Path, cfg: dict[str, Any], *, reason: str) -> None:
        restore = self.saved_mode or "auto"
        self.owned_by_auto = False
        self.active_trigger = None
        self._clear_since = None
        try:
            set_mode(bat_dir, restore)
            if cfg.get("notify_on_switch", True):
                send_desktop_notification(
                    "已自动恢复正常充电",
                    f"{reason}，已恢复至 {restore} 模式",
                )
        except BypassError:
            pass
        if self.on_state_change:
            self.on_state_change(None)
