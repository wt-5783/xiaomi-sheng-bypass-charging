"""Denial-native GTK4 + Libadwaita graphical control center for Xiaomi Pad 6S Pro bypass charging."""

from __future__ import annotations

import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Any

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402

from .core import (  # noqa: E402
    BypassError,
    LIMIT_MAX,
    LIMIT_MIN,
    VERSION,
    collect_status,
    get_paths,
    load_prefs,
    read_denial_theme,
    save_config,
    save_prefs,
    set_limit,
    set_mode,
)
from .watcher import (  # noqa: E402
    AndroidAppInfo,
    detect_environments,
    launch_android_app,
    list_android_apps,
)

APP_ID = "org.xiaomi.ShengBypassCharging"
TRAY_SERVICE = "xiaomi-sheng-bypass-charging-tray.service"

MODE_EXPLANATIONS = {
    "auto": "正常充电模式：遵循下方电量上限保护（100% 表示不限制）。",
    "inhibit-charge": "持续硬件旁路：只要接通 USB-C，电池电流保持 ~0 mA；重插充电器或休眠唤醒后仍保持旁路。",
    "inhibit-charge-awake": "亮屏旁路模式：使用期间 USB 直供不充电（~0 mA），合盖/休眠时自动恢复充电，唤醒后切回旁路。",
}


def _hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return (0.204, 0.827, 0.600)
    return (
        int(h[0:2], 16) / 255.0,
        int(h[2:4], 16) / 255.0,
        int(h[4:6], 16) / 255.0,
    )


def _contrast_fg_for_hex(hex_color: str) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    return "#091118" if lum >= 0.58 else "#ffffff"


def _draw_rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


class PowerFlowCanvas(Gtk.DrawingArea):
    """Animated vector hardware power-path diagram (USB-C -> PM8550B Buck -> System / Battery)."""

    def __init__(self, prefer_dark: bool, accent_hex: str) -> None:
        super().__init__()
        self.prefer_dark = prefer_dark
        self.accent_rgb = _hex_to_rgb(accent_hex)
        self.phase = 0.0
        self.status: dict[str, Any] = {}
        self.set_content_height(152)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)

    def update_status(self, status: dict[str, Any]) -> None:
        self.status = status
        self.queue_draw()

    def advance_phase(self) -> None:
        self.phase = (self.phase + 0.035) % 1.0
        self.queue_draw()

    def _draw_flow_line(
        self,
        cr: cairo.Context,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        color: tuple[float, float, float],
        active: bool,
        reverse: bool = False,
        dashed: bool = False,
    ) -> None:
        r, g, b = color
        cr.save()
        cr.set_line_width(2.6 if active else 1.8)
        if dashed:
            cr.set_dash([5.0, 5.0])
        cr.set_source_rgba(r, g, b, 0.38 if active else 0.18)
        cr.move_to(x1, y1)
        cr.line_to(x2, y2)
        cr.stroke()

        if active and not dashed:
            # Draw 3 smooth animated energy beads along the pipe
            for i in range(3):
                t = (self.phase + i / 3.0) % 1.0
                if reverse:
                    t = 1.0 - t
                px = x1 + (x2 - x1) * t
                py = y1 + (y2 - y1) * t
                cr.set_source_rgba(r, g, b, 0.28)
                cr.arc(px, py, 6.2, 0, 2 * math.pi)
                cr.fill()
                cr.set_source_rgba(r, g, b, 0.96)
                cr.arc(px, py, 3.0, 0, 2 * math.pi)
                cr.fill()
        cr.restore()

    def _draw_pango_text(
        self,
        cr: cairo.Context,
        x: float,
        y: float,
        text: str,
        font_desc: str,
        rgba: tuple[float, float, float, float],
        max_width: float | None = None,
        center: bool = False,
    ) -> None:
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription.from_string(font_desc))
        layout.set_text(text, -1)
        if max_width is not None:
            layout.set_width(int(max_width * Pango.SCALE))
            layout.set_ellipsize(Pango.EllipsizeMode.END)
        if center:
            pw, ph = layout.get_pixel_size()
            x -= pw / 2.0
            y -= ph / 2.0
        cr.set_source_rgba(*rgba)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, layout)

    def _draw_node(
        self,
        cr: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        title: str,
        value: str,
        subtitle: str,
        border_rgb: tuple[float, float, float],
        highlight: bool,
    ) -> None:
        cr.save()
        _draw_rounded_rect(cr, x, y, w, h, 12.0)
        if self.prefer_dark:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.085 if highlight else 0.045)
        else:
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.06 if highlight else 0.03)
        cr.fill_preserve()

        r, g, b = border_rgb
        cr.set_line_width(1.5 if highlight else 1.0)
        cr.set_source_rgba(r, g, b, 0.72 if highlight else 0.24)
        cr.stroke()

        text_primary = (0.95, 0.97, 1.0) if self.prefer_dark else (0.10, 0.13, 0.18)
        text_muted = (0.68, 0.73, 0.81) if self.prefer_dark else (0.38, 0.43, 0.50)
        inner_w = max(40.0, w - 20.0)

        self._draw_pango_text(cr, x + 10, y + 7, title, "Sans Bold 8.5", (*text_muted, 0.95), inner_w)
        val_rgb = border_rgb if highlight else text_primary
        self._draw_pango_text(cr, x + 10, y + 23, value, "Sans Bold 11", (*val_rgb, 1.0), inner_w)
        self._draw_pango_text(cr, x + 10, y + 44, subtitle, "Sans 7.8", (*text_muted, 0.86), inner_w)
        cr.restore()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        if width < 220 or height < 100:
            return
        st = self.status
        vcode = st.get("verdict_code", "DISCHARGING")
        bat = st.get("battery", {})
        usb = st.get("usb", {})

        usb_online = bool(usb.get("online"))
        usb_w = usb.get("power_w")
        usb_v = usb.get("voltage_v")
        usb_type = usb.get("type") or "USB"
        bat_pct = bat.get("capacity_pct")
        bat_ma = bat.get("current_ma")
        bat_temp = bat.get("temp_c")

        emerald = (0.204, 0.827, 0.600)
        cyan = (0.220, 0.741, 0.973)
        amber = (0.984, 0.749, 0.141)
        orange = (0.984, 0.573, 0.235)
        slate = (0.580, 0.639, 0.722)
        red = (0.973, 0.443, 0.443)

        is_bypass = vcode in ("ACTIVE", "LIMIT_ACTIVE")
        is_supp = vcode == "SUPPLEMENTING"
        is_chg = vcode in ("CHARGING", "INHIBIT_MISMATCH")

        pad = 4.0
        node_h = 64.0
        node_w = max(116.0, min(154.0, (width - 104.0) / 3.0))

        left_x = pad
        mid_x = (width - node_w) / 2.0
        right_x = width - pad - node_w

        top_y = 6.0
        mid_y = (height - node_h) / 2.0
        bot_y = height - node_h - 6.0

        # Connections: USB -> PM8550B Buck
        usb_flow_color = emerald if is_bypass else (orange if is_supp else (amber if is_chg else cyan))
        self._draw_flow_line(
            cr,
            left_x + node_w,
            mid_y + node_h / 2.0,
            mid_x,
            mid_y + node_h / 2.0,
            usb_flow_color if usb_online else slate,
            active=usb_online,
        )

        # PM8550B Buck -> System (top right)
        sys_color = emerald if is_bypass else (orange if is_supp else (cyan if usb_online else self.accent_rgb))
        self._draw_flow_line(
            cr,
            mid_x + node_w,
            mid_y + node_h * 0.32,
            right_x,
            top_y + node_h * 0.52,
            sys_color,
            active=True,
        )

        # PM8550B Buck <-> Battery (bottom right)
        bat_charging = usb_online and bat_ma is not None and bat_ma > 60.0
        bat_discharging = bat_ma is not None and bat_ma < -60.0
        if is_bypass:
            self._draw_flow_line(
                cr,
                mid_x + node_w,
                mid_y + node_h * 0.68,
                right_x,
                bot_y + node_h * 0.48,
                emerald,
                active=False,
                dashed=True,
            )
            # Draw clean "旁路隔离" badge centered inside the gap without overlapping nodes
            bx = (mid_x + node_w + right_x) / 2.0
            by = (mid_y + node_h * 0.68 + bot_y + node_h * 0.48) / 2.0
            gap = max(36.0, right_x - (mid_x + node_w))
            bw = min(56.0, gap - 6.0)
            cr.save()
            _draw_rounded_rect(cr, bx - bw / 2.0, by - 9.5, bw, 19.0, 9.5)
            cr.set_source_rgba(0.06, 0.24, 0.19, 0.96)
            cr.fill_preserve()
            cr.set_source_rgba(*emerald, 0.95)
            cr.set_line_width(1.1)
            cr.stroke()
            badge_lbl = "0 mA" if bw < 48.0 else "旁路隔离"
            self._draw_pango_text(cr, bx, by, badge_lbl, "Sans Bold 7", (*emerald, 1.0), center=True)
            cr.restore()
        elif bat_charging:
            self._draw_flow_line(
                cr,
                mid_x + node_w,
                mid_y + node_h * 0.68,
                right_x,
                bot_y + node_h * 0.48,
                amber,
                active=True,
                reverse=False,
            )
        elif bat_discharging:
            self._draw_flow_line(
                cr,
                mid_x + node_w,
                mid_y + node_h * 0.68,
                right_x,
                bot_y + node_h * 0.48,
                orange if usb_online else self.accent_rgb,
                active=True,
                reverse=True,
            )
        else:
            self._draw_flow_line(
                cr,
                mid_x + node_w,
                mid_y + node_h * 0.68,
                right_x,
                bot_y + node_h * 0.48,
                slate,
                active=False,
                dashed=True,
            )

        # Draw 4 hardware nodes
        usb_val = f"{usb_w:.1f} W" if (usb_online and usb_w is not None) else ("已接入" if usb_online else "未接电源")
        usb_sub = f"{usb_type} · {usb_v:.1f}V" if (usb_online and usb_v is not None) else "USB-C PD / PPS"
        self._draw_node(
            cr,
            left_x,
            mid_y,
            node_w,
            node_h,
            "USB-C 输入",
            usb_val,
            usb_sub,
            usb_flow_color if usb_online else slate,
            highlight=usb_online,
        )

        buck_val = "硬件直供" if is_bypass else ("协同供电" if is_supp else ("充电管理" if usb_online else "电池通路"))
        buck_color = emerald if is_bypass else (orange if is_supp else (red if vcode == "UNPATCHED" else cyan))
        self._draw_node(
            cr,
            mid_x,
            mid_y,
            node_w,
            node_h,
            "PM8550B Buck",
            buck_val,
            "NVDC · BATFET",
            buck_color,
            highlight=is_bypass or is_supp,
        )

        sys_val = "USB 直供" if (usb_online and (is_bypass or vcode in ("FULL", "IDLE"))) else ("双源供电" if is_supp else ("外部供电" if usb_online else "电池供电"))
        self._draw_node(
            cr,
            right_x,
            top_y,
            node_w,
            node_h,
            "整机系统",
            sys_val,
            "VPH_PWR 主供电轨",
            sys_color,
            highlight=True,
        )

        if bat_ma is None:
            bat_val = f"{bat_pct}%" if bat_pct is not None else "n/a"
        else:
            sign = "+" if bat_ma > 0 else ""
            bat_val = f"{sign}{int(round(bat_ma))} mA"
        bat_sub = (
            f"{bat_pct}% · {bat_temp:.1f}°C"
            if (bat_pct is not None and bat_temp is not None)
            else "双电芯电池组"
        )
        bat_color = emerald if is_bypass else (amber if bat_charging else (orange if is_supp else slate))
        self._draw_node(
            cr,
            right_x,
            bot_y,
            node_w,
            node_h,
            "电池组",
            bat_val,
            bat_sub,
            bat_color,
            highlight=is_bypass or bat_charging,
        )


class BypassWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, theme: dict[str, Any]) -> None:
        super().__init__(application=app, title="旁路供电")
        self.theme = theme
        self.set_default_size(560, 820)
        self.set_size_request(420, 620)

        self._syncing_ui = False
        self._last_status: dict[str, Any] = {}
        self._prefs: dict[str, Any] = load_prefs()
        self._limit_debounce_id: int | None = None
        self._app_rows: list[Gtk.Widget] = []

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        # Header Bar
        header = Adw.HeaderBar()
        title_box = Adw.WindowTitle(title="旁路供电", subtitle="Xiaomi Pad 6S Pro · Hardware Bypass")
        header.set_title_widget(title_box)

        self._doctor_btn = Gtk.Button(icon_name="dialog-information-symbolic", tooltip_text="环境与内核自检 (Doctor)")
        self._doctor_btn.connect("clicked", self._on_doctor_clicked)
        header.pack_end(self._doctor_btn)

        self._refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="立即刷新状态")
        self._refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        header.pack_end(self._refresh_btn)

        toolbar_view.add_top_bar(header)

        # Scrollable main body
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=640, tightening_threshold=460)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        body.set_margin_top(14)
        body.set_margin_bottom(24)
        body.set_margin_start(16)
        body.set_margin_end(16)
        clamp.set_child(body)

        # Kernel patch warning banner (hidden when patched)
        self._unpatched_banner = Adw.Banner(
            title="未检测到旁路供电内核补丁（qcom_battmgr）",
            button_label="查看自检详情",
        )
        self._unpatched_banner.connect("button-clicked", self._on_doctor_clicked)
        self._unpatched_banner.set_revealed(False)
        toolbar_view.add_top_bar(self._unpatched_banner)

        # 1. Hero Live Power Flow Card
        hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        hero_card.add_css_class("bypass-hero-card")
        body.append(hero_card)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        hero_card.append(top_row)

        self._status_pill = Gtk.Label(label="正在读取硬件状态...")
        self._status_pill.add_css_class("status-pill")
        self._status_pill.set_halign(Gtk.Align.START)
        top_row.append(self._status_pill)

        spacer = Gtk.Box(hexpand=True)
        top_row.append(spacer)

        self._temp_pill = Gtk.Label(label="--.-°C")
        self._temp_pill.add_css_class("metric-chip-sm")
        top_row.append(self._temp_pill)

        self._soc_label = Gtk.Label(label="--%")
        self._soc_label.add_css_class("soc-big")
        top_row.append(self._soc_label)

        self._verdict_detail = Gtk.Label(label="正在连接 ADSP 电池管理服务...")
        self._verdict_detail.add_css_class("dim-label")
        self._verdict_detail.set_halign(Gtk.Align.START)
        self._verdict_detail.set_wrap(True)
        hero_card.append(self._verdict_detail)

        self._flow_canvas = PowerFlowCanvas(
            prefer_dark=bool(theme.get("prefer_dark", True)),
            accent_hex=str(theme.get("accent_hex", "#34d399")),
        )
        hero_card.append(self._flow_canvas)

        # Bottom 3 metric tiles
        metrics_grid = Gtk.Grid(column_spacing=10, row_spacing=8, column_homogeneous=True)
        hero_card.append(metrics_grid)
        self._metric_bat = self._make_metric_tile("电池电流 / 功率", "-- mA", "-- W")
        self._metric_usb = self._make_metric_tile("USB 输入", "-- W", "未连接")
        self._metric_cap = self._make_metric_tile("充电上限", "100%", "未限制")
        metrics_grid.attach(self._metric_bat[0], 0, 0, 1, 1)
        metrics_grid.attach(self._metric_usb[0], 1, 0, 1, 1)
        metrics_grid.attach(self._metric_cap[0], 2, 0, 1, 1)

        # 2. Core Bypass & Charge Limit Control Group
        ctrl_group = Adw.PreferencesGroup(
            title="旁路与充电控制",
            description="基于 PM8550B 硬件路径（ADSP 0xdb / 0x70），纯内存态安全可控",
        )
        body.append(ctrl_group)

        self._master_switch = Adw.SwitchRow(
            title="立即启用硬件旁路供电",
            subtitle="电池电流归零（~0 mA），USB 经降压电路直供整机",
        )
        self._master_switch.connect("notify::active", self._on_master_switch_toggled)
        ctrl_group.add(self._master_switch)

        # 3-segment mode selector inside a clean PreferencesRow
        mode_row = Adw.PreferencesRow(activatable=False)
        mode_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        mode_box.set_margin_top(12)
        mode_box.set_margin_bottom(12)
        mode_box.set_margin_start(14)
        mode_box.set_margin_end(14)
        mode_row.set_child(mode_box)

        seg_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        seg_box.add_css_class("mode-segment-box")
        mode_box.append(seg_box)

        self._mode_buttons: dict[str, Gtk.ToggleButton] = {}
        first_btn: Gtk.ToggleButton | None = None
        for mode_id, label in (
            ("auto", "自动充电"),
            ("inhibit-charge", "持续旁路"),
            ("inhibit-charge-awake", "亮屏旁路"),
        ):
            btn = Gtk.ToggleButton(label=label)
            btn.add_css_class("mode-segment-btn")
            if first_btn is None:
                first_btn = btn
            else:
                btn.set_group(first_btn)
            btn.connect("toggled", self._on_mode_btn_toggled, mode_id)
            seg_box.append(btn)
            self._mode_buttons[mode_id] = btn

        self._mode_hint = Gtk.Label(label=MODE_EXPLANATIONS["auto"])
        self._mode_hint.add_css_class("dim-label")
        self._mode_hint.add_css_class("caption")
        self._mode_hint.set_halign(Gtk.Align.START)
        self._mode_hint.set_wrap(True)
        mode_box.append(self._mode_hint)
        ctrl_group.add(mode_row)

        # Charge limit row (presets + slider)
        limit_row = Adw.PreferencesRow(activatable=False)
        limit_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        limit_box.set_margin_top(12)
        limit_box.set_margin_bottom(12)
        limit_box.set_margin_start(14)
        limit_box.set_margin_end(14)
        limit_row.set_child(limit_box)

        limit_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        limit_title = Gtk.Label(label="充电电量上限（电池健康保护）", xalign=0, hexpand=True)
        limit_title.add_css_class("heading")
        self._limit_value_lbl = Gtk.Label(label="不限 (100%)")
        self._limit_value_lbl.add_css_class("accent-badge")
        limit_hdr.append(limit_title)
        limit_hdr.append(self._limit_value_lbl)
        limit_box.append(limit_hdr)

        preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        self._preset_buttons: dict[int, Gtk.Button] = {}
        for pct, text in ((60, "60% 长期插电"), (80, "80% 推荐"), (90, "90% 均衡"), (100, "关闭上限")):
            pbtn = Gtk.Button(label=text)
            pbtn.add_css_class("preset-chip")
            pbtn.connect("clicked", self._on_limit_preset_clicked, pct)
            preset_box.append(pbtn)
            self._preset_buttons[pct] = pbtn
        limit_box.append(preset_box)

        self._limit_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, LIMIT_MIN, LIMIT_MAX, 5)
        self._limit_scale.set_draw_value(False)
        self._limit_scale.set_hexpand(True)
        self._limit_scale.set_value(100)
        self._limit_scale.connect("value-changed", self._on_limit_scale_changed)
        limit_box.append(self._limit_scale)

        self._limit_hint = Gtk.Label(label="达上限后自动切入 0 mA 硬件旁路，低于上限 5% 自动回充")
        self._limit_hint.add_css_class("dim-label")
        self._limit_hint.add_css_class("caption")
        self._limit_hint.set_halign(Gtk.Align.START)
        self._limit_hint.set_wrap(True)
        limit_box.append(self._limit_hint)
        ctrl_group.add(limit_row)

        # 3. Denial & Waydroid / Droidloom Smart Integration Group
        smart_group = Adw.PreferencesGroup(
            title="Denial 桌面与 Waydroid / Droidloom 联动",
            description="通过 Wayland 顶层窗口协议实时感知 Android / 游戏窗口，零轮询损耗",
        )
        body.append(smart_group)

        # Environment pills row
        env_row = Adw.PreferencesRow(activatable=False)
        self._env_box = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=8,
            row_spacing=6,
            max_children_per_line=4,
        )
        self._env_box.set_margin_top(10)
        self._env_box.set_margin_bottom(10)
        self._env_box.set_margin_start(12)
        self._env_box.set_margin_end(12)
        env_row.set_child(self._env_box)
        smart_group.add(env_row)

        self._auto_switch = Adw.SwitchRow(
            title="Android / 游戏窗口自动旁路",
            subtitle="打开 Waydroid / Droidloom 窗口时自动切入旁路，退出 3 秒后自动恢复",
        )
        self._auto_switch.connect("notify::active", self._on_pref_changed)
        smart_group.add(self._auto_switch)

        self._scope_row = Adw.ComboRow(
            title="触发范围",
            subtitle="选择针对全部 Android 窗口，或仅限下方勾选的应用/游戏",
            model=Gtk.StringList.new(["全部 Android 窗口（Waydroid / Droidloom）", "仅勾选的应用 / 游戏"]),
        )
        self._scope_row.connect("notify::selected", self._on_pref_changed)
        smart_group.add(self._scope_row)

        self._auto_mode_row = Adw.ComboRow(
            title="自动触发旁路模式",
            model=Gtk.StringList.new(["持续旁路 (inhibit-charge)", "亮屏旁路 (inhibit-charge-awake)"]),
        )
        self._auto_mode_row.connect("notify::selected", self._on_pref_changed)
        smart_group.add(self._auto_mode_row)

        self._only_usb_switch = Adw.SwitchRow(
            title="仅插电时自动触发",
            subtitle="仅当检测到 USB-C 电源接入时切换，避免拔电状态下变更状态",
        )
        self._only_usb_switch.connect("notify::active", self._on_pref_changed)
        smart_group.add(self._only_usb_switch)

        self._notify_switch = Adw.SwitchRow(
            title="切换时发送 Denial 桌面通知",
            subtitle="自动开启旁路或退出恢复充电时在桌面右上角提示",
        )
        self._notify_switch.connect("notify::active", self._on_pref_changed)
        smart_group.add(self._notify_switch)

        self._apps_expander = Adw.ExpanderRow(
            title="Android 应用与游戏列表（勾选监听 / 一键旁路启动）",
            subtitle="自动发现 Droidloom / Waydroid 应用与 Steam 游戏预设",
        )
        smart_group.add(self._apps_expander)

        self._tray_switch = Adw.SwitchRow(
            title="Denial 顶栏托盘与后台自动旁路守护",
            subtitle="在 Denial 顶栏显示实时图标和右键快捷菜单，并开机自动后台监听",
        )
        self._tray_switch.connect("notify::active", self._on_tray_switch_toggled)
        smart_group.add(self._tray_switch)

        # 4. Boot Default & System Persistence Group
        boot_group = Adw.PreferencesGroup(title="开机默认策略")
        body.append(boot_group)

        self._boot_row = Adw.ActionRow(
            title="当前开机配置",
            subtitle="/etc/xiaomi-sheng-bypass-charging.conf",
        )
        save_boot_btn = Gtk.Button(label="保存当前为开机默认", valign=Gtk.Align.CENTER)
        save_boot_btn.add_css_class("suggested-action")
        save_boot_btn.connect("clicked", self._on_save_boot_clicked)
        self._boot_row.add_suffix(save_boot_btn)
        boot_group.add(self._boot_row)

        # Populate environment, prefs, apps, and start timers
        self._populate_environment_and_apps()
        self._load_prefs_into_ui()
        self.refresh_all()

        # 1.5s telemetry refresh + smooth 30fps canvas flow while visible
        GLib.timeout_add(1500, self._on_periodic_refresh)
        GLib.timeout_add(50, self._on_animation_tick)

    def _make_metric_tile(self, title: str, primary: str, secondary: str) -> tuple[Gtk.Box, Gtk.Label, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("metric-tile")
        lbl_t = Gtk.Label(label=title, xalign=0)
        lbl_t.add_css_class("dim-label")
        lbl_t.add_css_class("caption")
        lbl_p = Gtk.Label(label=primary, xalign=0)
        lbl_p.add_css_class("metric-val")
        lbl_s = Gtk.Label(label=secondary, xalign=0)
        lbl_s.add_css_class("dim-label")
        lbl_s.add_css_class("caption")
        box.append(lbl_t)
        box.append(lbl_p)
        box.append(lbl_s)
        return box, lbl_p, lbl_s

    def _toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast.new(message))

    def _run_async(self, fn: Any, on_done: Any) -> None:
        def _worker() -> None:
            try:
                result = fn()
                GLib.idle_add(on_done, result, None)
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(on_done, None, exc)

        threading.Thread(target=_worker, daemon=True).start()

    def _populate_environment_and_apps(self) -> None:
        while child := self._env_box.get_first_child():
            self._env_box.remove(child)

        env_info = detect_environments()
        badges = [
            (
                f"Denial 桌面" if env_info["is_denial"] else f"桌面: {env_info['desktop']}",
                env_info["is_denial"],
            ),
            (
                "Wayland 窗口感知" if env_info["wayland_available"] else "无 Wayland",
                env_info["wayland_available"],
            ),
            (
                f"Droidloom {'运行中' if env_info['droidloom_running'] else '已安装'}"
                if env_info["droidloom_installed"]
                else "Droidloom 未安装",
                env_info["droidloom_running"],
            ),
            (
                f"Waydroid {'运行中' if env_info['waydroid_running'] else '已安装'}"
                if env_info["waydroid_installed"]
                else "Waydroid 未安装",
                env_info["waydroid_installed"],
            ),
        ]
        for text, active in badges:
            lbl = Gtk.Label(label=text)
            lbl.add_css_class("env-pill-active" if active else "env-pill-muted")
            self._env_box.append(lbl)

        for row in self._app_rows:
            self._apps_expander.remove(row)
        self._app_rows.clear()

        selected_set = set(self._prefs.get("auto_apps", []))
        apps = list_android_apps()
        for app_info in apps:
            row = Adw.ActionRow(
                title=app_info.name,
                subtitle=f"{app_info.package} · {app_info.source.upper()}",
            )
            chk = Gtk.CheckButton(active=app_info.package in selected_set, valign=Gtk.Align.CENTER)
            chk.connect("toggled", self._on_app_check_toggled, app_info.package)
            row.add_prefix(chk)

            if app_info.source in ("droidloom", "waydroid"):
                launch_btn = Gtk.Button(
                    icon_name="media-playback-start-symbolic",
                    tooltip_text=f"开启旁路并启动 {app_info.name}",
                    valign=Gtk.Align.CENTER,
                )
                launch_btn.add_css_class("flat")
                launch_btn.connect("clicked", self._on_launch_app_with_bypass, app_info)
                row.add_suffix(launch_btn)

            self._apps_expander.add_row(row)
            self._app_rows.append(row)

    def _load_prefs_into_ui(self) -> None:
        self._syncing_ui = True
        try:
            self._prefs = load_prefs()
            self._auto_switch.set_active(bool(self._prefs.get("auto_android_enabled", False)))
            scope = self._prefs.get("auto_android_scope", "all_android")
            self._scope_row.set_selected(0 if scope == "all_android" else 1)
            amode = self._prefs.get("auto_android_mode", "inhibit-charge")
            self._auto_mode_row.set_selected(0 if amode == "inhibit-charge" else 1)
            self._only_usb_switch.set_active(bool(self._prefs.get("only_when_usb_online", True)))
            self._notify_switch.set_active(bool(self._prefs.get("notify_on_switch", True)))
            self._tray_switch.set_active(self._is_tray_service_active())
        finally:
            self._syncing_ui = False

    def _is_tray_service_active(self) -> bool:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", TRAY_SERVICE],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0

    def _on_periodic_refresh(self) -> bool:
        if self.is_visible():
            self.refresh_all()
        return True

    def _on_animation_tick(self) -> bool:
        if self.is_visible() and self.is_active():
            self._flow_canvas.advance_phase()
        return True

    def refresh_all(self) -> None:
        bat_dir, usb_dir, config_path = get_paths()
        st = collect_status(bat_dir, usb_dir, config_path)
        self._last_status = st
        self._apply_status_to_ui(st)

    def _apply_status_to_ui(self, st: dict[str, Any]) -> None:
        self._syncing_ui = True
        try:
            kernel_ok = bool(st.get("kernel_supported"))
            self._unpatched_banner.set_revealed(not kernel_ok)

            vcode = st.get("verdict_code", "DISCHARGING")
            self._status_pill.set_label(f"● {st.get('verdict_label_zh', st.get('verdict', ''))}")
            for cls in (
                "pill-emerald",
                "pill-cyan",
                "pill-amber",
                "pill-orange",
                "pill-red",
                "pill-slate",
            ):
                self._status_pill.remove_css_class(cls)
            pill_cls = {
                "ACTIVE": "pill-emerald",
                "LIMIT_ACTIVE": "pill-cyan",
                "ARMED": "pill-cyan",
                "CHARGING": "pill-amber",
                "SUPPLEMENTING": "pill-orange",
                "INHIBIT_MISMATCH": "pill-red",
                "UNPATCHED": "pill-red",
            }.get(vcode, "pill-slate")
            self._status_pill.add_css_class(pill_cls)

            self._verdict_detail.set_label(st.get("verdict_detail_zh", ""))

            bat = st.get("battery", {})
            usb = st.get("usb", {})

            cap = bat.get("capacity_pct")
            self._soc_label.set_label(f"{cap}%" if cap is not None else "--%")
            temp = bat.get("temp_c")
            self._temp_pill.set_label(f"{temp:.1f}°C" if temp is not None else "--°C")

            bat_ma = bat.get("current_ma")
            bat_w = bat.get("power_w")
            bat_v = bat.get("voltage_v")
            if bat_ma is not None:
                sign = "+" if bat_ma > 0 else ""
                self._metric_bat[1].set_label(f"{sign}{int(round(bat_ma))} mA")
            else:
                self._metric_bat[1].set_label("n/a")
            self._metric_bat[2].set_label(
                f"{bat_w:+.2f} W · {bat_v:.2f}V"
                if (bat_w is not None and bat_v is not None)
                else (bat.get("status") or "n/a")
            )

            if usb.get("online"):
                uw = usb.get("power_w")
                uv = usb.get("voltage_v")
                ua = usb.get("current_ma")
                self._metric_usb[1].set_label(f"{uw:.1f} W" if uw is not None else "已接通")
                self._metric_usb[2].set_label(
                    f"{usb.get('type') or 'USB'} · {uv:.1f}V / {int(round(ua))}mA"
                    if (uv is not None and ua is not None)
                    else str(usb.get("type") or "USB")
                )
            else:
                self._metric_usb[1].set_label("未接入")
                self._metric_usb[2].set_label("仅电池供电")

            thr = st.get("charge_control_end_threshold")
            if thr is None or thr == 0:
                self._metric_cap[1].set_label("n/a")
                self._metric_cap[2].set_label("需内核补丁")
            elif thr >= LIMIT_MAX:
                self._metric_cap[1].set_label("不限")
                self._metric_cap[2].set_label("可充至 100%")
            else:
                self._metric_cap[1].set_label(f"{thr}%")
                self._metric_cap[2].set_label(f"低于 {max(LIMIT_MIN - 5, thr - 5)}% 回充")

            # Controls state
            beh = st.get("charge_behaviour") or "auto"
            is_bypass_on = beh in ("inhibit-charge", "inhibit-charge-awake")
            self._master_switch.set_sensitive(kernel_ok)
            self._master_switch.set_active(is_bypass_on)

            for m_id, btn in self._mode_buttons.items():
                btn.set_sensitive(kernel_ok)
                btn.set_active(m_id == beh)
            self._mode_hint.set_label(MODE_EXPLANATIONS.get(beh, MODE_EXPLANATIONS["auto"]))

            self._limit_scale.set_sensitive(kernel_ok)
            for pct, pbtn in self._preset_buttons.items():
                pbtn.set_sensitive(kernel_ok)
                pbtn.remove_css_class("preset-chip-active")
                if thr == pct:
                    pbtn.add_css_class("preset-chip-active")

            if thr is not None and LIMIT_MIN <= thr <= LIMIT_MAX:
                self._limit_scale.set_value(thr)
                self._limit_value_lbl.set_label("不限 (100%)" if thr == LIMIT_MAX else f"{thr}%")
                if thr < LIMIT_MAX and is_bypass_on:
                    self._limit_hint.set_label(
                        f"已记住 {thr}% 上限：关闭旁路后自动恢复此电量保护（低于 {thr - 5}% 回充）"
                    )
                elif thr < LIMIT_MAX:
                    self._limit_hint.set_label(
                        f"充至 {thr}% 自动转入硬件旁路直供，低于 {thr - 5}% 恢复充电（已同步 UPower）"
                    )
                else:
                    self._limit_hint.set_label("当前未限制充电上限（可充至 100%，随时可一键开启 80% 保护）")

            cfg = st.get("config", {})
            if cfg.get("exists") and "error" not in cfg:
                self._boot_row.set_subtitle(
                    f"MODE={cfg['mode']} · LIMIT={cfg['limit']}% ({cfg['path']})"
                )
            else:
                self._boot_row.set_subtitle(f"未创建配置文件，默认 MODE=auto · LIMIT=100% ({cfg.get('path')})")

            self._flow_canvas.update_status(st)
        finally:
            self._syncing_ui = False

    def _apply_mode_async(self, target_mode: str) -> None:
        bat_dir, _, _ = get_paths()

        def _work() -> str:
            set_mode(bat_dir, target_mode, allow_pkexec=True)
            return target_mode

        def _done(res: str | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"切换失败：{err}")
            elif res is not None:
                if res != "auto":
                    save_prefs({"preferred_bypass_mode": res})
                labels = {
                    "auto": "已切换为自动充电模式",
                    "inhibit-charge": "已开启持续硬件旁路供电 (~0 mA)",
                    "inhibit-charge-awake": "已开启亮屏旁路（休眠自动恢复充电）",
                }
                self._toast(labels.get(res, f"已切换至 {res}"))
            self.refresh_all()

        self._run_async(_work, _done)

    def _apply_limit_async(self, target_limit: int) -> None:
        bat_dir, _, _ = get_paths()

        def _work() -> int:
            set_limit(bat_dir, target_limit, allow_pkexec=True)
            return target_limit

        def _done(res: int | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"设置充电上限失败：{err}")
            elif res is not None:
                msg = "已取消充电上限（可充至 100%）" if res == LIMIT_MAX else f"充电上限已设为 {res}%"
                self._toast(msg)
            self.refresh_all()

        self._run_async(_work, _done)

    def _on_master_switch_toggled(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        if self._syncing_ui:
            return
        if switch.get_active():
            pref = str(load_prefs().get("preferred_bypass_mode", "inhibit-charge"))
            self._apply_mode_async(pref)
        else:
            self._apply_mode_async("auto")

    def _on_mode_btn_toggled(self, btn: Gtk.ToggleButton, mode_id: str) -> None:
        if self._syncing_ui or not btn.get_active():
            return
        self._apply_mode_async(mode_id)

    def _on_limit_preset_clicked(self, _btn: Gtk.Button, pct: int) -> None:
        if self._syncing_ui:
            return
        self._apply_limit_async(pct)

    def _on_limit_scale_changed(self, scale: Gtk.Scale) -> None:
        if self._syncing_ui:
            return
        val = int(round(scale.get_value() / 5.0) * 5)
        val = max(LIMIT_MIN, min(LIMIT_MAX, val))
        self._limit_value_lbl.set_label("不限 (100%)" if val == LIMIT_MAX else f"{val}%")
        if self._limit_debounce_id is not None:
            GLib.source_remove(self._limit_debounce_id)
        self._limit_debounce_id = GLib.timeout_add(260, self._commit_slider_limit, val)

    def _commit_slider_limit(self, val: int) -> bool:
        self._limit_debounce_id = None
        if self._last_status.get("charge_control_end_threshold") != val:
            self._apply_limit_async(val)
        return False

    def _on_pref_changed(self, *_args: Any) -> None:
        if self._syncing_ui:
            return
        auto_on = self._auto_switch.get_active()
        scope = "all_android" if self._scope_row.get_selected() == 0 else "selected"
        amode = "inhibit-charge" if self._auto_mode_row.get_selected() == 0 else "inhibit-charge-awake"
        only_usb = self._only_usb_switch.get_active()
        notify = self._notify_switch.get_active()
        save_prefs(
            {
                "auto_android_enabled": auto_on,
                "auto_android_scope": scope,
                "auto_android_mode": amode,
                "only_when_usb_online": only_usb,
                "notify_on_switch": notify,
            }
        )
        if auto_on and not self._is_tray_service_active():
            self._toast("已保存自动旁路规则（建议开启下方托盘守护使其在后台实时生效）")

    def _on_app_check_toggled(self, chk: Gtk.CheckButton, pkg: str) -> None:
        if self._syncing_ui:
            return
        prefs = load_prefs()
        apps = list(prefs.get("auto_apps", []))
        if chk.get_active():
            if pkg not in apps:
                apps.append(pkg)
        else:
            apps = [p for p in apps if p != pkg]
        save_prefs({"auto_apps": apps})

    def _on_launch_app_with_bypass(self, _btn: Gtk.Button, app_info: AndroidAppInfo) -> None:
        bat_dir, _, _ = get_paths()
        pref_mode = str(load_prefs().get("auto_android_mode", "inhibit-charge"))

        def _work() -> None:
            if self._last_status.get("kernel_supported"):
                set_mode(bat_dir, pref_mode, allow_pkexec=True)
            launch_android_app(app_info)

        def _done(_res: Any, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"旁路启动失败：{err}")
            else:
                self._toast(f"已开启旁路并启动 {app_info.name}")
            self.refresh_all()

        self._run_async(_work, _done)

    def _on_tray_switch_toggled(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        if self._syncing_ui:
            return
        enable = switch.get_active()

        def _work() -> bool:
            unit_exists = (
                Path(f"/usr/lib/systemd/user/{TRAY_SERVICE}").exists()
                or (Path.home() / f".config/systemd/user/{TRAY_SERVICE}").exists()
            )
            if not unit_exists:
                raise BypassError("尚未安装用户托盘服务，请先运行 install-local.sh")
            cmd = (
                ["systemctl", "--user", "enable", "--now", TRAY_SERVICE]
                if enable
                else ["systemctl", "--user", "disable", "--now", TRAY_SERVICE]
            )
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                raise BypassError(res.stderr.strip() or f"systemctl exited {res.returncode}")
            return enable

        def _done(res: bool | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"托盘服务操作失败：{err}")
                self._syncing_ui = True
                self._tray_switch.set_active(self._is_tray_service_active())
                self._syncing_ui = False
            else:
                self._toast("Denial 顶栏托盘与后台守护已启动" if res else "顶栏托盘已停止")

        self._run_async(_work, _done)

    def _on_save_boot_clicked(self, _btn: Gtk.Button) -> None:
        _, _, config_path = get_paths()
        mode = self._last_status.get("charge_behaviour") or "auto"
        thr = self._last_status.get("charge_control_end_threshold")
        limit = thr if (isinstance(thr, int) and LIMIT_MIN <= thr <= LIMIT_MAX) else LIMIT_MAX

        def _work() -> tuple[str, int]:
            save_config(config_path, mode, limit, allow_pkexec=True)
            return mode, limit

        def _done(res: tuple[str, int] | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"保存开机配置失败：{err}")
            elif res is not None:
                self._toast(f"已保存开机默认：MODE={res[0]} · LIMIT={res[1]}%")
            self.refresh_all()

        self._run_async(_work, _done)

    def _on_doctor_clicked(self, *_args: Any) -> None:
        cli = shutil.which("sheng-bypass-charging") or str(
            Path(__file__).resolve().parents[2] / "bin" / "sheng-bypass-charging"
        )
        res = subprocess.run(
            [sys.executable, cli, "doctor"] if not os.access(cli, os.X_OK) else [cli, "doctor"],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "NO_COLOR": "1"},
        )
        output = (res.stdout + "\n" + res.stderr).strip() or "无法获取自检输出"
        dialog = Adw.AlertDialog(
            heading=f"系统与硬件自检 (v{VERSION})",
            body=output,
        )
        dialog.add_response("close", "关闭")
        dialog.set_default_response("close")
        dialog.present(self)


def _install_css(theme: dict[str, Any]) -> None:
    radius = int(theme.get("corner_radius", 14))
    prefer_dark = bool(theme.get("prefer_dark", True))
    accent = str(theme.get("accent_hex", "#34d399"))
    accent_fg = _contrast_fg_for_hex(accent)
    card_bg = "rgba(255, 255, 255, 0.055)" if prefer_dark else "rgba(0, 0, 0, 0.035)"
    card_border = "rgba(255, 255, 255, 0.10)" if prefer_dark else "rgba(0, 0, 0, 0.08)"
    tile_bg = "rgba(255, 255, 255, 0.045)" if prefer_dark else "rgba(0, 0, 0, 0.03)"
    seg_bg = "rgba(255, 255, 255, 0.06)" if prefer_dark else "rgba(0, 0, 0, 0.05)"

    css = f"""
    .bypass-hero-card {{
        background-color: {card_bg};
        border: 1px solid {card_border};
        border-radius: {radius + 4}px;
        padding: 16px;
    }}
    .status-pill {{
        padding: 5px 12px;
        border-radius: 999px;
        font-weight: 700;
        font-size: 13px;
    }}
    .pill-emerald {{ background-color: rgba(52, 211, 153, 0.18); color: #34d399; border: 1px solid rgba(52, 211, 153, 0.45); }}
    .pill-cyan    {{ background-color: rgba(56, 189, 248, 0.18); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.45); }}
    .pill-amber   {{ background-color: rgba(251, 191, 36, 0.18); color: #fbbf24; border: 1px solid rgba(251, 191, 36, 0.45); }}
    .pill-orange  {{ background-color: rgba(251, 146, 60, 0.18); color: #fb923c; border: 1px solid rgba(251, 146, 60, 0.45); }}
    .pill-red     {{ background-color: rgba(248, 113, 113, 0.18); color: #f87171; border: 1px solid rgba(248, 113, 113, 0.45); }}
    .pill-slate   {{ background-color: rgba(148, 163, 184, 0.16); color: #94a3b8; border: 1px solid rgba(148, 163, 184, 0.35); }}

    .soc-big {{
        font-size: 24px;
        font-weight: 800;
        font-feature-settings: "tnum";
    }}
    .metric-chip-sm {{
        padding: 3px 9px;
        border-radius: 999px;
        background-color: {tile_bg};
        font-size: 12px;
        font-feature-settings: "tnum";
    }}
    .metric-tile {{
        background-color: {tile_bg};
        border: 1px solid {card_border};
        border-radius: {radius}px;
        padding: 10px 12px;
    }}
    .metric-val {{
        font-size: 16px;
        font-weight: 700;
        font-feature-settings: "tnum";
    }}
    .mode-segment-box {{
        background-color: {seg_bg};
        border-radius: {radius}px;
        padding: 4px;
    }}
    .mode-segment-btn {{
        border-radius: {max(6, radius - 3)}px;
        min-height: 38px;
        font-weight: 600;
        background: transparent;
        box-shadow: none;
        border: none;
    }}
    .mode-segment-btn:checked {{
        background-color: {accent};
        color: {accent_fg};
    }}
    .preset-chip {{
        border-radius: 999px;
        min-height: 32px;
        font-size: 12px;
        font-weight: 600;
    }}
    .preset-chip-active {{
        background-color: rgba(52, 211, 153, 0.22);
        color: #34d399;
        border: 1px solid rgba(52, 211, 153, 0.55);
    }}
    .accent-badge {{
        font-weight: 700;
        color: #34d399;
        font-feature-settings: "tnum";
    }}
    .env-pill-active {{
        padding: 4px 10px;
        border-radius: 999px;
        font-size: 11.5px;
        font-weight: 600;
        background-color: rgba(52, 211, 153, 0.16);
        color: #34d399;
        border: 1px solid rgba(52, 211, 153, 0.35);
    }}
    .env-pill-muted {{
        padding: 4px 10px;
        border-radius: 999px;
        font-size: 11.5px;
        background-color: {tile_bg};
        opacity: 0.72;
    }}
    """
    provider = Gtk.CssProvider()
    provider.load_from_string(css)
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )


class BypassApp(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self._win: BypassWindow | None = None
        self._theme = read_denial_theme()

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        style_mgr = Adw.StyleManager.get_default()
        if self._theme.get("prefer_dark", True):
            style_mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        else:
            style_mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)
        _install_css(self._theme)

    def do_activate(self) -> None:
        if self._win is None:
            self._win = BypassWindow(self, self._theme)
        self._win.present()
        GLib.idle_add(lambda: (self._win.set_focus(None), False)[1] if self._win else False)


def main(argv: list[str] | None = None) -> int:
    app = BypassApp()
    return app.run(argv if argv is not None else sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
