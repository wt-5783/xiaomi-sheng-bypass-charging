"""Denial / Wayland native StatusNotifierItem tray + Waydroid/Droidloom auto-bypass daemon.

Zero GTK3 / AppIndicator3 dependency: exports both `org.kde.StatusNotifierItem`
and `org.freedesktop.StatusNotifierItem` plus `com.canonical.dbusmenu` directly
over Gio.DBus, renders crisp 48x48 ARGB32 vector Cairo icons for Denial's top
bar, and runs the event-driven `ext_foreign_toplevel_list_v1` auto-bypass
watcher in the same GLib main loop.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
from typing import Any

import cairo
import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from .core import (  # noqa: E402
    BypassError,
    LIMIT_MAX,
    collect_status,
    get_paths,
    load_prefs,
    recover_fixed_pd_9v,
    remember_charge_state,
    restore_remembered_state_if_needed,
    save_prefs,
    send_desktop_notification,
    set_limit,
    set_mode,
)
from .watcher import (  # noqa: E402
    AutoBypassController,
    ForeignToplevelMonitor,
    is_waydroid_session_running,
)

SNI_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"

SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <method name="ProvideXdgActivationToken"><arg name="token" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
    <signal name="NewToolTip"/>
  </interface>
  <interface name="org.freedesktop.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <method name="ProvideXdgActivationToken"><arg name="token" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
    <signal name="NewToolTip"/>
  </interface>
</node>
"""

DBUSMENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="Status" type="s" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
  </interface>
</node>
"""

# Menu entry IDs
ID_HEADER = 1
ID_SEP_1 = 2
ID_MODE_AUTO = 10
ID_MODE_INHIBIT = 11
ID_MODE_AWAKE = 12
ID_SEP_2 = 19
ID_LIMIT_MENU = 20
ID_LIMIT_60 = 21
ID_LIMIT_80 = 22
ID_LIMIT_90 = 23
ID_LIMIT_95 = 25
ID_LIMIT_100 = 24
ID_AUTO_ANDROID = 30
ID_RECOVER_PD = 35
ID_SEP_3 = 39
ID_OPEN_GUI = 40
ID_QUIT = 41


def render_tray_icon_argb32(vcode: str, capacity_pct: int | None, size: int = 48) -> bytes:
    """Render a crisp Denial-styled vector tray icon and return big-endian ARGB32 bytes."""
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surface)
    cr.set_antialias(cairo.ANTIALIAS_BEST)

    color_map = {
        "ACTIVE": (0.204, 0.827, 0.600),        # emerald
        "LIMIT_ACTIVE": (0.220, 0.741, 0.973),  # cyan
        "ARMED": (0.220, 0.741, 0.973),         # cyan
        "SUPPLEMENTING": (0.984, 0.573, 0.235), # orange
        "CHARGING": (0.984, 0.749, 0.141),      # amber
        "INHIBIT_MISMATCH": (0.973, 0.443, 0.443),
        "UNPATCHED": (0.973, 0.443, 0.443),     # red
    }
    r, g, b = color_map.get(vcode, (0.88, 0.91, 0.95))

    # Subtle translucent pill backdrop when bypass is actively protecting battery
    if vcode in ("ACTIVE", "LIMIT_ACTIVE"):
        cr.set_source_rgba(r, g, b, 0.18)
        cr.arc(size / 2, size / 2, size * 0.46, 0, 2 * math.pi)
        cr.fill()

    # Horizontal rounded battery shell
    bx, by, bw, bh = size * 0.12, size * 0.27, size * 0.68, size * 0.46
    rad = size * 0.09
    cr.new_sub_path()
    cr.arc(bx + bw - rad, by + rad, rad, -math.pi / 2, 0)
    cr.arc(bx + bw - rad, by + bh - rad, rad, 0, math.pi / 2)
    cr.arc(bx + rad, by + bh - rad, rad, math.pi / 2, math.pi)
    cr.arc(bx + rad, by + rad, rad, math.pi, 3 * math.pi / 2)
    cr.close_path()
    cr.set_line_width(size * 0.075)
    cr.set_source_rgba(r, g, b, 0.96)
    cr.stroke()

    # Battery positive terminal nub
    nx = bx + bw + size * 0.03
    ny = by + bh * 0.28
    nw = size * 0.065
    nh = bh * 0.44
    cr.rectangle(nx, ny, nw, nh)
    cr.fill()

    if vcode in ("ACTIVE", "LIMIT_ACTIVE", "SUPPLEMENTING"):
        # Clean horizontal direct-pass arrow / shield bar through battery center
        cy = by + bh / 2.0
        cr.set_line_width(size * 0.075)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_source_rgba(r, g, b, 1.0)
        cr.move_to(bx + bw * 0.20, cy)
        cr.line_to(bx + bw * 0.72, cy)
        cr.stroke()
        # Arrowhead
        cr.move_to(bx + bw * 0.56, cy - bh * 0.22)
        cr.line_to(bx + bw * 0.75, cy)
        cr.line_to(bx + bw * 0.56, cy + bh * 0.22)
        cr.stroke()
    elif vcode == "CHARGING":
        # Crisp lightning bolt inside battery
        cx, cy = bx + bw * 0.50, by + bh * 0.50
        cr.move_to(cx + size * 0.04, by + bh * 0.14)
        cr.line_to(cx - size * 0.09, cy + size * 0.02)
        cr.line_to(cx + size * 0.01, cy + size * 0.02)
        cr.line_to(cx - size * 0.05, by + bh * 0.86)
        cr.line_to(cx + size * 0.10, cy - size * 0.03)
        cr.line_to(cx - size * 0.01, cy - size * 0.03)
        cr.close_path()
        cr.fill()
    else:
        # Proportional charge bar inside battery
        pct = max(0, min(100, capacity_pct if capacity_pct is not None else 50))
        inner_pad = size * 0.085
        fill_w = max(size * 0.04, (bw - inner_pad * 2) * (pct / 100.0))
        cr.set_source_rgba(r, g, b, 0.85)
        cr.rectangle(bx + inner_pad, by + inner_pad, fill_w, bh - inner_pad * 2)
        cr.fill()

    surface.flush()
    # Cairo ARGB32 on little-endian stores bytes as [B, G, R, A] (premultiplied).
    # StatusNotifierItem IconPixmap requires big-endian [A, R, G, B] (unpremultiplied).
    raw = bytes(surface.get_data())
    out = bytearray(len(raw))
    for i in range(0, len(raw), 4):
        b8, g8, r8, a8 = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        if a8 and a8 < 255:
            r8 = min(255, (r8 * 255) // a8)
            g8 = min(255, (g8 * 255) // a8)
            b8 = min(255, (b8 * 255) // a8)
        out[i] = a8
        out[i + 1] = r8
        out[i + 2] = g8
        out[i + 3] = b8
    return bytes(out)


def _find_gui_command() -> list[str]:
    installed = Path("/usr/bin/sheng-bypass-charging-gui")
    if installed.is_file() and os.access(installed, os.X_OK):
        return [str(installed)]
    found = shutil.which("sheng-bypass-charging-gui")
    if found:
        return [found]
    repo_gui = Path(__file__).resolve().parents[2] / "bin" / "sheng-bypass-charging-gui"
    if repo_gui.is_file():
        return [sys.executable, str(repo_gui)]
    return [sys.executable, "-m", "sheng_bypass_charging.gui"]


class BypassTrayDaemon:
    def __init__(self, loop: GLib.MainLoop) -> None:
        self.loop = loop
        self.conn: Gio.DBusConnection | None = None
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._reg_ids: list[int] = []
        self._name_owner_sub: int | None = None
        self._menu_revision = 1
        self._status: dict[str, Any] = {}
        self._icon_bytes = b""
        self._icon_sig: tuple[str, int] = ("", -1)

        self._wl_monitor = ForeignToplevelMonitor()
        self._wl_watch_id: int | None = None
        self._auto_ctrl = AutoBypassController(on_state_change=self._on_auto_state_change)

    def start(self) -> None:
        bat_dir, _, config_path = get_paths()
        restore_remembered_state_if_needed(bat_dir, config_path)
        self._refresh_status_and_icon(emit=False)
        self._connect_wayland()
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self._export_objects()
        Gio.bus_own_name_on_connection(
            self.conn,
            self.bus_name,
            Gio.BusNameOwnerFlags.NONE,
            self._on_name_acquired,
            None,
        )
        # Re-register automatically if Denial / StatusNotifierWatcher restarts
        self._name_owner_sub = self.conn.signal_subscribe(
            "org.freedesktop.DBus",
            "org.freedesktop.DBus",
            "NameOwnerChanged",
            "/org/freedesktop/DBus",
            None,
            Gio.DBusSignalFlags.NONE,
            self._on_bus_name_owner_changed,
        )
        GLib.timeout_add_seconds(2, self._on_tick)

    def stop(self) -> None:
        if self._wl_watch_id is not None:
            GLib.source_remove(self._wl_watch_id)
            self._wl_watch_id = None
        self._wl_monitor.close()
        if self.conn is not None:
            if self._name_owner_sub is not None:
                self.conn.signal_unsubscribe(self._name_owner_sub)
            for rid in self._reg_ids:
                self.conn.unregister_object(rid)
        self._reg_ids.clear()

    def _connect_wayland(self) -> None:
        if self._wl_watch_id is not None:
            GLib.source_remove(self._wl_watch_id)
            self._wl_watch_id = None
        if self._wl_monitor.connect():
            fd = self._wl_monitor.fileno()
            if fd is not None:
                self._wl_watch_id = GLib.io_add_watch(
                    fd,
                    GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR,
                    self._on_wayland_io,
                )

    def _on_wayland_io(self, _fd: int, condition: GLib.IOCondition) -> bool:
        if condition & (GLib.IOCondition.HUP | GLib.IOCondition.ERR):
            self._wl_monitor.close()
            self._wl_watch_id = None
            return False
        changed = self._wl_monitor.process_events()
        if not self._wl_monitor.supported:
            self._wl_watch_id = None
            return False
        if changed:
            self._evaluate_auto_bypass()
        return True

    def _on_auto_state_change(self, _trigger: str | None) -> None:
        self._refresh_status_and_icon(emit=True)

    def _evaluate_auto_bypass(self) -> None:
        windows = self._wl_monitor.list_windows() if self._wl_monitor.supported else []
        waydroid_active = is_waydroid_session_running() if not windows else False
        self._auto_ctrl.evaluate(
            windows,
            waydroid_session_active=waydroid_active,
            status=self._status,
        )

    def _on_tick(self) -> bool:
        if not self._wl_monitor.supported:
            self._connect_wayland()
        self._refresh_status_and_icon(emit=True)
        self._evaluate_auto_bypass()
        return True

    def _export_objects(self) -> None:
        assert self.conn is not None
        sni_info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
        for iface in sni_info.interfaces:
            rid = self.conn.register_object(
                SNI_PATH,
                iface,
                self._handle_sni_call,
                self._handle_sni_get_prop,
                None,
            )
            self._reg_ids.append(rid)

        menu_info = Gio.DBusNodeInfo.new_for_xml(DBUSMENU_XML)
        rid = self.conn.register_object(
            MENU_PATH,
            menu_info.interfaces[0],
            self._handle_menu_call,
            self._handle_menu_get_prop,
            None,
        )
        self._reg_ids.append(rid)

    def _on_name_acquired(self, _conn: Gio.DBusConnection, _name: str) -> None:
        self._register_with_watchers()

    def _on_bus_name_owner_changed(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        _sig: str,
        params: GLib.Variant,
    ) -> None:
        name, _old_owner, new_owner = params.unpack()
        if new_owner and name in (
            "org.kde.StatusNotifierWatcher",
            "org.freedesktop.StatusNotifierWatcher",
        ):
            GLib.timeout_add(300, self._retry_register)

    def _retry_register(self) -> bool:
        self._register_with_watchers()
        return False

    def _register_with_watchers(self) -> None:
        if self.conn is None:
            return
        for watcher_name, watcher_iface in (
            ("org.kde.StatusNotifierWatcher", "org.kde.StatusNotifierWatcher"),
            ("org.freedesktop.StatusNotifierWatcher", "org.freedesktop.StatusNotifierWatcher"),
        ):
            try:
                self.conn.call_sync(
                    watcher_name,
                    "/StatusNotifierWatcher",
                    watcher_iface,
                    "RegisterStatusNotifierItem",
                    GLib.Variant("(s)", (self.bus_name,)),
                    None,
                    Gio.DBusCallFlags.NONE,
                    1500,
                    None,
                )
                return
            except GLib.Error:
                continue

    def _refresh_status_and_icon(self, *, emit: bool) -> None:
        bat_dir, usb_dir, config_path = get_paths()
        prev_vcode = self._status.get("verdict_code")
        prev_beh = self._status.get("charge_behaviour")
        prev_thr = self._status.get("charge_control_end_threshold")
        prev_pct = self._status.get("battery", {}).get("capacity_pct")
        prev_pd_5v = bool(self._status.get("pd", {}).get("stuck_5v"))

        st = collect_status(bat_dir, usb_dir, config_path)
        self._status = st

        vcode = str(st.get("verdict_code", "DISCHARGING"))
        cap = st.get("battery", {}).get("capacity_pct")
        bucket = (cap // 10) * 10 if isinstance(cap, int) else -1
        if (vcode, bucket) != self._icon_sig or not self._icon_bytes:
            self._icon_bytes = render_tray_icon_argb32(vcode, cap, 48)
            self._icon_sig = (vcode, bucket)
            if emit:
                self._emit_sni_signal("NewIcon")

        if emit and (
            vcode != prev_vcode
            or st.get("charge_behaviour") != prev_beh
            or st.get("charge_control_end_threshold") != prev_thr
            or cap != prev_pct
            or bool(st.get("pd", {}).get("stuck_5v")) != prev_pd_5v
        ):
            self._menu_revision += 1
            self._emit_sni_signal("NewTitle")
            self._emit_sni_signal("NewToolTip")
            self._emit_menu_updated()

    def _emit_sni_signal(self, name: str, params: GLib.Variant | None = None) -> None:
        if self.conn is None:
            return
        for iface in ("org.kde.StatusNotifierItem", "org.freedesktop.StatusNotifierItem"):
            try:
                self.conn.emit_signal(None, SNI_PATH, iface, name, params)
            except GLib.Error:
                pass

    def _emit_menu_updated(self) -> None:
        if self.conn is None:
            return
        try:
            self.conn.emit_signal(
                None,
                MENU_PATH,
                "com.canonical.dbusmenu",
                "LayoutUpdated",
                GLib.Variant("(ui)", (self._menu_revision, 0)),
            )
        except GLib.Error:
            pass

    def _title_summary(self) -> str:
        st = self._status
        label = st.get("verdict_label_zh", "旁路供电")
        bat = st.get("battery", {})
        cap = bat.get("capacity_pct")
        ma = bat.get("current_ma")
        parts = [f"旁路供电 · {label}"]
        if cap is not None:
            parts.append(f"{cap}%")
        if ma is not None:
            parts.append(f"{int(round(ma)):+d} mA" if ma != 0 else "0 mA")
        if self._auto_ctrl.active_trigger:
            parts.append(f"自动: {self._auto_ctrl.active_trigger}")
        return " · ".join(parts)

    def _handle_sni_get_prop(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        if prop == "Category":
            return GLib.Variant("s", "Hardware")
        if prop == "Id":
            return GLib.Variant("s", "xiaomi-sheng-bypass-charging")
        if prop == "Title":
            return GLib.Variant("s", self._title_summary())
        if prop == "Status":
            return GLib.Variant("s", "Active")
        if prop in ("IconName", "IconThemePath", "AttentionIconName", "OverlayIconName"):
            return GLib.Variant("s", "")
        if prop == "IconPixmap":
            return GLib.Variant("a(iiay)", [(48, 48, self._icon_bytes)])
        if prop in ("AttentionIconPixmap", "OverlayIconPixmap"):
            return GLib.Variant("a(iiay)", [])
        if prop == "Menu":
            return GLib.Variant("o", MENU_PATH)
        if prop == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop == "ToolTip":
            return GLib.Variant(
                "(sa(iiay)ss)",
                ("", [], "旁路供电 (sheng)", self._title_summary()),
            )
        return None

    def _handle_sni_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "Activate":
            self._open_gui()
        elif method == "SecondaryActivate":
            self._quick_toggle()
        invocation.return_value(None)

    def _open_gui(self) -> None:
        try:
            subprocess.Popen(
                _find_gui_command(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def _quick_toggle(self) -> None:
        bat_dir, _, config_path = get_paths()
        beh = self._status.get("charge_behaviour") or "auto"
        prefs = load_prefs()
        target = str(prefs.get("preferred_bypass_mode", "inhibit-charge")) if beh == "auto" else "auto"
        try:
            set_mode(bat_dir, target, allow_pkexec=True)
            remember_charge_state(bat_dir, config_path, mode=target)
            self._refresh_status_and_icon(emit=True)
            if prefs.get("notify_on_switch", True):
                if target == "auto":
                    send_desktop_notification("旁路供电已关闭", "已恢复自动充电模式")
                else:
                    send_desktop_notification("硬件旁路供电已开启", f"当前模式：{target}（电池 ~0 mA）")
        except BypassError as exc:
            send_desktop_notification("旁路供电切换失败", str(exc))

    def _menu_item(
        self,
        item_id: int,
        props: dict[str, GLib.Variant],
        children: list[GLib.Variant] | None = None,
    ) -> GLib.Variant:
        return GLib.Variant("(ia{sv}av)", (item_id, props, children or []))

    def _build_menu_root(self) -> GLib.Variant:
        st = self._status
        beh = st.get("charge_behaviour") or "auto"
        thr = st.get("charge_control_end_threshold")
        kernel_ok = bool(st.get("kernel_supported"))
        prefs = load_prefs()
        auto_on = bool(prefs.get("auto_android_enabled", False))

        bat = st.get("battery", {})
        usb = st.get("usb", {})
        cap = bat.get("capacity_pct")
        ma = bat.get("current_ma")
        uw = usb.get("power_w")
        hdr = f"{st.get('verdict_label_zh', '旁路供电')}"
        if cap is not None:
            hdr += f" · {cap}%"
        if ma is not None:
            hdr += f" · {int(round(ma))} mA"
        if usb.get("online") and uw is not None:
            hdr += f" · USB {uw:.1f}W"

        limit_children = [
            self._menu_item(
                ID_LIMIT_60,
                {
                    "label": GLib.Variant("s", "60%（长期插电保护）"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if thr == 60 else 0),
                },
            ),
            self._menu_item(
                ID_LIMIT_80,
                {
                    "label": GLib.Variant("s", "80%（日常推荐）"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if thr == 80 else 0),
                },
            ),
            self._menu_item(
                ID_LIMIT_90,
                {
                    "label": GLib.Variant("s", "90%（均衡模式）"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if thr == 90 else 0),
                },
            ),
            self._menu_item(
                ID_LIMIT_95,
                {
                    "label": GLib.Variant("s", "95%（高电量旁路）"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if thr == 95 else 0),
                },
            ),
            self._menu_item(
                ID_LIMIT_100,
                {
                    "label": GLib.Variant("s", "不限制 (100%)"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if thr == 100 else 0),
                },
            ),
        ]

        thr_desc = f"{thr}%" if (isinstance(thr, int) and thr < LIMIT_MAX) else "不限"
        auto_label = (
            f"Android/游戏自动旁路（触发中: {self._auto_ctrl.active_trigger}）"
            if self._auto_ctrl.active_trigger
            else "Android/游戏自动旁路（Waydroid / Droidloom）"
        )

        items = [
            self._menu_item(
                ID_HEADER,
                {
                    "label": GLib.Variant("s", hdr),
                    "enabled": GLib.Variant("b", False),
                    "visible": GLib.Variant("b", True),
                },
            ),
            self._menu_item(ID_SEP_1, {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", True)}),
            self._menu_item(
                ID_MODE_AUTO,
                {
                    "label": GLib.Variant("s", "自动充电 (Auto)"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if beh == "auto" else 0),
                },
            ),
            self._menu_item(
                ID_MODE_INHIBIT,
                {
                    "label": GLib.Variant("s", "持续硬件旁路 (Inhibit Charge)"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if beh == "inhibit-charge" else 0),
                },
            ),
            self._menu_item(
                ID_MODE_AWAKE,
                {
                    "label": GLib.Variant("s", "亮屏旁路 / 休眠恢复充电"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "radio"),
                    "toggle-state": GLib.Variant("i", 1 if beh == "inhibit-charge-awake" else 0),
                },
            ),
            self._menu_item(ID_SEP_2, {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", True)}),
            self._menu_item(
                ID_LIMIT_MENU,
                {
                    "label": GLib.Variant("s", f"充电上限保护 ({thr_desc})"),
                    "enabled": GLib.Variant("b", kernel_ok),
                    "visible": GLib.Variant("b", True),
                    "children-display": GLib.Variant("s", "submenu"),
                },
                limit_children,
            ),
            self._menu_item(
                ID_AUTO_ANDROID,
                {
                    "label": GLib.Variant("s", auto_label),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                    "toggle-type": GLib.Variant("s", "checkmark"),
                    "toggle-state": GLib.Variant("i", 1 if auto_on else 0),
                },
            ),
            self._menu_item(
                ID_RECOVER_PD,
                {
                    "label": GLib.Variant("s", "恢复 9V PD 供电（当前降档 5V/1.6A）"),
                    "enabled": GLib.Variant("b", bool(st.get("pd", {}).get("recover_supported"))),
                    "visible": GLib.Variant("b", bool(st.get("pd", {}).get("stuck_5v"))),
                },
            ),
            self._menu_item(ID_SEP_3, {"type": GLib.Variant("s", "separator"), "visible": GLib.Variant("b", True)}),
            self._menu_item(
                ID_OPEN_GUI,
                {
                    "label": GLib.Variant("s", "打开旁路供电控制中心..."),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
            ),
            self._menu_item(
                ID_QUIT,
                {
                    "label": GLib.Variant("s", "退出托盘"),
                    "enabled": GLib.Variant("b", True),
                    "visible": GLib.Variant("b", True),
                },
            ),
        ]
        return self._menu_item(
            0,
            {"children-display": GLib.Variant("s", "submenu")},
            items,
        )

    def _find_subtree(self, node: GLib.Variant, target_id: int) -> GLib.Variant | None:
        nid = node.get_child_value(0).get_int32()
        if nid == target_id:
            return node
        children_arr = node.get_child_value(2)
        for idx in range(children_arr.n_children()):
            inner = children_arr.get_child_value(idx).get_variant()
            found = self._find_subtree(inner, target_id)
            if found is not None:
                return found
        return None

    def _handle_menu_get_prop(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop: str,
    ) -> GLib.Variant | None:
        if prop == "Version":
            return GLib.Variant("u", 3)
        if prop == "Status":
            return GLib.Variant("s", "normal")
        return None

    def _handle_menu_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method == "AboutToShow":
            self._refresh_status_and_icon(emit=False)
            invocation.return_value(GLib.Variant("(b)", (True,)))
            return
        if method == "GetLayout":
            parent_id, _depth, _props = params.unpack()
            root = self._build_menu_root()
            target = root if parent_id == 0 else (self._find_subtree(root, parent_id) or root)
            invocation.return_value(
                GLib.Variant.new_tuple(GLib.Variant("u", self._menu_revision), target)
            )
            return
        if method == "GetGroupProperties":
            invocation.return_value(GLib.Variant("(a(ia{sv}))", ([],)))
            return
        if method == "GetProperty":
            invocation.return_value(GLib.Variant("(v)", (GLib.Variant("s", ""),)))
            return
        if method == "Event":
            item_id, event_id, _data, _ts = params.unpack()
            if event_id == "clicked":
                self._activate_menu_id(item_id)
            invocation.return_value(None)
            return
        invocation.return_value(None)

    def _refresh_status_and_icon_idle(self) -> bool:
        self._refresh_status_and_icon(emit=True)
        return False

    def _activate_menu_id(self, item_id: int) -> None:
        bat_dir, _, config_path = get_paths()
        try:
            if item_id == ID_MODE_AUTO:
                set_mode(bat_dir, "auto", allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, mode="auto")
            elif item_id == ID_MODE_INHIBIT:
                set_mode(bat_dir, "inhibit-charge", allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, mode="inhibit-charge")
            elif item_id == ID_MODE_AWAKE:
                set_mode(bat_dir, "inhibit-charge-awake", allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, mode="inhibit-charge-awake")
            elif item_id == ID_LIMIT_60:
                set_limit(bat_dir, 60, allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, limit=60)
            elif item_id == ID_LIMIT_80:
                set_limit(bat_dir, 80, allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, limit=80)
            elif item_id == ID_LIMIT_90:
                set_limit(bat_dir, 90, allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, limit=90)
            elif item_id == ID_LIMIT_95:
                set_limit(bat_dir, 95, allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, limit=95)
            elif item_id == ID_LIMIT_100:
                set_limit(bat_dir, 100, allow_pkexec=True)
                remember_charge_state(bat_dir, config_path, limit=100)
            elif item_id == ID_AUTO_ANDROID:
                prefs = load_prefs()
                new_val = not bool(prefs.get("auto_android_enabled", False))
                save_prefs({"auto_android_enabled": new_val})
                self._evaluate_auto_bypass()
            elif item_id == ID_RECOVER_PD:
                def _recover_worker() -> None:
                    try:
                        state = recover_fixed_pd_9v(bat_dir, allow_pkexec=True)
                        if state == "already_9v":
                            send_desktop_notification("USB-C PD 状态正常", "当前已是 9V PD 供电")
                        else:
                            send_desktop_notification(
                                "已恢复 9V / 2A PD 供电",
                                "已完成软重协商，未断开 USB 与外接显示",
                            )
                    except BypassError as exc:
                        send_desktop_notification("9V PD 恢复失败", str(exc))
                    GLib.idle_add(self._refresh_status_and_icon_idle)

                threading.Thread(target=_recover_worker, daemon=True).start()
                return
            elif item_id == ID_OPEN_GUI:
                self._open_gui()
                return
            elif item_id == ID_QUIT:
                self.stop()
                self.loop.quit()
                return
        except BypassError as exc:
            send_desktop_notification("旁路供电操作失败", str(exc))
        self._refresh_status_and_icon(emit=True)


def main(_argv: list[str] | None = None) -> int:
    loop = GLib.MainLoop()
    daemon = BypassTrayDaemon(loop)

    def _handle_exit(_signum: int, _frame: Any) -> None:
        daemon.stop()
        loop.quit()

    signal.signal(signal.SIGINT, _handle_exit)
    signal.signal(signal.SIGTERM, _handle_exit)

    daemon.start()
    try:
        loop.run()
    finally:
        daemon.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
