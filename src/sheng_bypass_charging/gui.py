"""Denial-native GTK4 + Libadwaita graphical control center for Xiaomi Pad 6S Pro bypass charging."""

from __future__ import annotations

from collections import deque
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from typing import Any

# Set deterministic Cairo renderer default if invoked via `sheng-bypass-charging gui` before GTK loads.
os.environ.setdefault("GSK_RENDERER", "cairo")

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
    recover_fixed_pd_9v,
    remember_charge_state,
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
    "auto": "自动充电模式：充至设定上限后自动切入硬件旁路（默认 100% 充满且电流归零后旁路，低于 95% 回充）。",
    "inhibit-charge": "持续硬件旁路：接通 USB-C 时电池电流保持 ~0 mA；重插充电器或休眠唤醒后仍保持旁路。",
    "inhibit-charge-awake": "亮屏旁路模式：使用期间 USB 直供不充电（~0 mA），合盖/休眠自动恢复充电，唤醒切回旁路。",
}


def _draw_rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2.0, 0.0)
    cr.arc(x + w - r, y + h - r, r, 0.0, math.pi / 2.0)
    cr.arc(x + r, y + h - r, r, math.pi / 2.0, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3.0 * math.pi / 2.0)
    cr.close_path()


def _cubic_bezier(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    u = 1.0 - t
    tt = t * t
    uu = u * u
    uuu = uu * u
    ttt = tt * t
    x = uuu * p0[0] + 3 * uu * t * p1[0] + 3 * u * tt * p2[0] + ttt * p3[0]
    y = uuu * p0[1] + 3 * uu * t * p1[1] + 3 * u * tt * p2[1] + ttt * p3[1]
    return x, y


def _draw_pango(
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
    cr.move_to(round(x), round(y))
    PangoCairo.show_layout(cr, layout)


class PowerFlowCanvas(Gtk.DrawingArea):
    """Crisp Bezier hardware power-path diagram (USB-C -> PM8550B Buck -> System / Battery)."""

    def __init__(self, prefer_dark: bool) -> None:
        super().__init__()
        self.prefer_dark = prefer_dark
        self.phase = 0.0
        self.status: dict[str, Any] = {}
        self.smooth_usb_w: float | None = None
        self.smooth_bat_ma: float | None = None
        self.set_content_height(154)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)

    def update_status(
        self,
        status: dict[str, Any],
        smooth_usb_w: float | None,
        smooth_bat_ma: float | None,
    ) -> None:
        self.status = status
        self.smooth_usb_w = smooth_usb_w
        self.smooth_bat_ma = smooth_bat_ma
        self.queue_draw()

    def advance_phase(self) -> None:
        self.phase = (self.phase + 0.045) % 1.0
        self.queue_draw()

    def _draw_micro_icon(
        self,
        cr: cairo.Context,
        kind: str,
        x: float,
        y: float,
        rgb: tuple[float, float, float],
    ) -> None:
        cr.save()
        cr.set_source_rgba(*rgb, 0.95)
        cr.set_line_width(1.3)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        if kind == "usb":
            _draw_rounded_rect(cr, x, y + 1.5, 9, 6, 2.0)
            cr.stroke()
            cr.move_to(x + 9, y + 4.5)
            cr.line_to(x + 12, y + 4.5)
            cr.stroke()
        elif kind == "chip":
            _draw_rounded_rect(cr, x + 1.5, y + 1, 7, 7, 1.5)
            cr.stroke()
            for dy in (3, 6):
                cr.move_to(x, y + dy)
                cr.line_to(x + 1.5, y + dy)
                cr.move_to(x + 8.5, y + dy)
                cr.line_to(x + 10, y + dy)
            cr.stroke()
        elif kind == "sys":
            _draw_rounded_rect(cr, x, y + 1, 10.5, 7, 1.5)
            cr.stroke()
            cr.move_to(x + 3, y + 9.5)
            cr.line_to(x + 7.5, y + 9.5)
            cr.stroke()
        elif kind == "bat":
            _draw_rounded_rect(cr, x, y + 1.5, 9.5, 6, 1.5)
            cr.stroke()
            cr.rectangle(x + 10.2, y + 3.2, 1.4, 2.6)
            cr.fill()
        cr.restore()

    def _draw_bezier_rail(
        self,
        cr: cairo.Context,
        p0: tuple[float, float],
        p3: tuple[float, float],
        color: tuple[float, float, float],
        active: bool,
        reverse: bool = False,
        dashed: bool = False,
    ) -> tuple[tuple[float, float], tuple[float, float]]:
        dx = (p3[0] - p0[0]) * 0.52
        p1 = (p0[0] + dx, p0[1])
        p2 = (p3[0] - dx, p3[1])
        r, g, b = color

        cr.save()
        cr.set_line_width(2.2 if active else 1.5)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        if dashed:
            cr.set_dash([4.0, 4.0])
        cr.set_source_rgba(r, g, b, 0.45 if active else 0.24)
        cr.move_to(*p0)
        cr.curve_to(p1[0], p1[1], p2[0], p2[1], p3[0], p3[1])
        cr.stroke()

        if active and not dashed:
            # Crisp solid beads (zero translucent alpha halo bleed)
            for i in range(3):
                t = (self.phase + i / 3.0) % 1.0
                if reverse:
                    t = 1.0 - t
                px, py = _cubic_bezier(p0, p1, p2, p3, t)
                cr.set_source_rgba(r, g, b, 1.0)
                cr.arc(round(px) + 0.5, round(py) + 0.5, 2.8, 0, 2 * math.pi)
                cr.fill()
        cr.restore()
        return p1, p2

    def _draw_node(
        self,
        cr: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        icon_kind: str,
        title: str,
        value: str,
        subtitle: str,
        accent_rgb: tuple[float, float, float],
        highlight: bool,
    ) -> None:
        x, y, w, h = round(x), round(y), round(w), round(h)
        cr.save()
        _draw_rounded_rect(cr, x + 0.5, y + 0.5, w - 1, h - 1, 11.0)
        if self.prefer_dark:
            fill = (0.125, 0.157, 0.212) if highlight else (0.102, 0.125, 0.173)
        else:
            fill = (0.975, 0.985, 0.995) if highlight else (0.945, 0.958, 0.975)
        cr.set_source_rgb(*fill)
        cr.fill_preserve()

        r, g, b = accent_rgb
        cr.set_line_width(1.4 if highlight else 1.0)
        border_a = 0.78 if highlight else (0.28 if self.prefer_dark else 0.22)
        cr.set_source_rgba(r, g, b, border_a)
        cr.stroke()

        text_primary = (0.94, 0.96, 0.99) if self.prefer_dark else (0.09, 0.12, 0.18)
        text_muted = (0.62, 0.68, 0.78) if self.prefer_dark else (0.38, 0.44, 0.52)
        inner_w = max(40.0, w - 20.0)

        self._draw_micro_icon(cr, icon_kind, x + 10, y + 9, accent_rgb if highlight else text_muted)
        _draw_pango(cr, x + 26, y + 7, title, "Sans Bold 8.2", (*text_muted, 0.96), inner_w - 16)
        val_rgb = accent_rgb if highlight else text_primary
        _draw_pango(cr, x + 10, y + 24, value, "Sans Bold 11", (*val_rgb, 1.0), inner_w)
        _draw_pango(cr, x + 10, y + 45, subtitle, "Sans 7.8", (*text_muted, 0.88), inner_w)
        cr.restore()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        # Explicit full clear + clean opaque canvas container to eliminate residual alpha artifacts
        cr.save()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.restore()

        if width < 220 or height < 100:
            return

        _draw_rounded_rect(cr, 0.5, 0.5, width - 1, height - 1, 12.0)
        if self.prefer_dark:
            cr.set_source_rgb(0.082, 0.102, 0.141)
        else:
            cr.set_source_rgb(0.922, 0.941, 0.965)
        cr.fill_preserve()
        cr.set_line_width(1.0)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.06) if self.prefer_dark else cr.set_source_rgba(0, 0, 0, 0.07)
        cr.stroke()

        st = self.status
        vcode = st.get("verdict_code", "DISCHARGING")
        bat = st.get("battery", {})
        usb = st.get("usb", {})

        usb_online = bool(usb.get("online"))
        usb_w = self.smooth_usb_w if self.smooth_usb_w is not None else usb.get("power_w")
        usb_v = usb.get("voltage_v")
        usb_type = usb.get("type") or "USB"
        bat_pct = bat.get("capacity_pct")
        bat_ma = self.smooth_bat_ma if self.smooth_bat_ma is not None else bat.get("current_ma")
        bat_temp = bat.get("temp_c")

        emerald = (0.204, 0.827, 0.600)
        cyan = (0.220, 0.741, 0.973)
        amber = (0.984, 0.749, 0.141)
        orange = (0.984, 0.573, 0.235)
        slate = (0.553, 0.620, 0.714)
        red = (0.973, 0.443, 0.443)

        is_bypass = vcode in ("ACTIVE", "LIMIT_ACTIVE")
        is_supp = vcode == "SUPPLEMENTING"
        is_chg = vcode in ("CHARGING", "INHIBIT_MISMATCH")

        pad = 10.0
        node_h = 64.0
        node_w = max(112.0, min(148.0, (width - 116.0) / 3.0))

        left_x = pad
        mid_x = round((width - node_w) / 2.0)
        right_x = round(width - pad - node_w)

        top_y = 9.0
        mid_y = round((height - node_h) / 2.0)
        bot_y = round(height - node_h - 9.0)

        # USB -> Buck rail
        usb_flow_color = emerald if is_bypass else (orange if is_supp else (amber if is_chg else cyan))
        self._draw_bezier_rail(
            cr,
            (left_x + node_w, mid_y + node_h / 2.0),
            (mid_x, mid_y + node_h / 2.0),
            usb_flow_color if usb_online else slate,
            active=usb_online,
        )

        # Buck -> System rail (upper smooth curve)
        sys_color = emerald if is_bypass else (orange if is_supp else (cyan if usb_online else emerald))
        self._draw_bezier_rail(
            cr,
            (mid_x + node_w, mid_y + node_h * 0.34),
            (right_x, top_y + node_h * 0.52),
            sys_color,
            active=True,
        )

        # Buck <-> Battery rail (lower smooth curve)
        bat_charging = usb_online and bat_ma is not None and bat_ma > 60.0
        bat_discharging = bat_ma is not None and bat_ma < -60.0
        p0_bat = (mid_x + node_w, mid_y + node_h * 0.66)
        p3_bat = (right_x, bot_y + node_h * 0.48)
        if is_bypass:
            p1_b, p2_b = self._draw_bezier_rail(cr, p0_bat, p3_bat, emerald, active=False, dashed=True)
            bx, by = _cubic_bezier(p0_bat, p1_b, p2_b, p3_bat, 0.5)
            gap = max(36.0, right_x - (mid_x + node_w))
            bw = min(56.0, gap - 8.0)
            cr.save()
            _draw_rounded_rect(cr, round(bx - bw / 2.0) + 0.5, round(by - 9.5) + 0.5, round(bw), 19.0, 9.5)
            cr.set_source_rgb(0.055, 0.200, 0.165) if self.prefer_dark else cr.set_source_rgb(0.86, 0.97, 0.93)
            cr.fill_preserve()
            cr.set_source_rgba(*emerald, 0.92)
            cr.set_line_width(1.1)
            cr.stroke()
            badge_lbl = "0 mA" if bw < 50.0 else "旁路隔离"
            _draw_pango(cr, bx, by, badge_lbl, "Sans Bold 7.2", (*emerald, 1.0), center=True)
            cr.restore()
        elif bat_charging:
            self._draw_bezier_rail(cr, p0_bat, p3_bat, amber, active=True, reverse=False)
        elif bat_discharging:
            self._draw_bezier_rail(
                cr,
                p0_bat,
                p3_bat,
                orange if usb_online else cyan,
                active=True,
                reverse=True,
            )
        else:
            self._draw_bezier_rail(cr, p0_bat, p3_bat, slate, active=False, dashed=True)

        # Nodes
        pd_stuck_5v = bool(st.get("pd", {}).get("stuck_5v"))
        usb_val = f"{usb_w:.1f} W" if (usb_online and usb_w is not None) else ("已接入" if usb_online else "未接电源")
        if usb_online and usb_v is not None:
            usb_sub = f"{usb_type} · {usb_v:.1f}V (降档5V)" if pd_stuck_5v else f"{usb_type} · {usb_v:.1f}V"
        else:
            usb_sub = "USB-C PD / PPS"
        self._draw_node(
            cr, left_x, mid_y, node_w, node_h, "usb", "USB-C 输入", usb_val, usb_sub,
            usb_flow_color if usb_online else slate, highlight=usb_online,
        )

        buck_val = "硬件直供" if is_bypass else ("协同供电" if is_supp else ("充电管理" if usb_online else "电池通路"))
        buck_color = emerald if is_bypass else (orange if is_supp else (red if vcode == "UNPATCHED" else cyan))
        self._draw_node(
            cr, mid_x, mid_y, node_w, node_h, "chip", "PM8550B", buck_val, "NVDC · BATFET",
            buck_color, highlight=is_bypass or is_supp,
        )

        sys_val = (
            "USB 直供"
            if (usb_online and (is_bypass or vcode in ("FULL", "IDLE")))
            else ("双源供电" if is_supp else ("外部供电" if usb_online else "电池供电"))
        )
        self._draw_node(
            cr, right_x, top_y, node_w, node_h, "sys", "整机系统", sys_val, "VPH_PWR 主轨",
            sys_color, highlight=True,
        )

        if bat_ma is None:
            bat_val = f"{bat_pct}%" if bat_pct is not None else "n/a"
        elif abs(bat_ma) < 1.0:
            bat_val = "0 mA"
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
            cr, right_x, bot_y, node_w, node_h, "bat", "电池组", bat_val, bat_sub,
            bat_color, highlight=is_bypass or bat_charging,
        )


class PowerSparkline(Gtk.DrawingArea):
    """Compact 45-second live USB power waveform showing steady baseline vs brief CPU bursts."""

    def __init__(self, prefer_dark: bool) -> None:
        super().__init__()
        self.prefer_dark = prefer_dark
        self.samples: deque[float] = deque(maxlen=30)
        self.color: tuple[float, float, float] = (0.204, 0.827, 0.600)
        self.set_content_height(32)
        self.set_hexpand(True)
        self.set_draw_func(self._on_draw)

    def push(self, watts: float, color: tuple[float, float, float]) -> None:
        self.samples.append(max(0.0, watts))
        self.color = color
        self.queue_draw()

    def clear(self) -> None:
        self.samples.clear()
        self.queue_draw()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        cr.save()
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.restore()

        if width < 40 or height < 16 or len(self.samples) < 2:
            return

        vals = list(self.samples)
        vmax = max(12.0, max(vals) * 1.15)
        pad_y = 3.0
        usable_h = height - pad_y * 2.0
        step_x = (width - 2.0) / max(1, self.samples.maxlen - 1)
        offset_x = width - 1.0 - step_x * (len(vals) - 1)

        pts = [
            (offset_x + i * step_x, height - pad_y - (v / vmax) * usable_h)
            for i, v in enumerate(vals)
        ]

        r, g, b = self.color
        # Subtle baseline guide
        cr.set_line_width(1.0)
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.06) if self.prefer_dark else cr.set_source_rgba(0, 0, 0, 0.07)
        cr.move_to(0, round(height - pad_y) + 0.5)
        cr.line_to(width, round(height - pad_y) + 0.5)
        cr.stroke()

        # Soft fill under curve
        cr.new_path()
        cr.move_to(pts[0][0], height - pad_y)
        for px, py in pts:
            cr.line_to(px, py)
        cr.line_to(pts[-1][0], height - pad_y)
        cr.close_path()
        grad = cairo.LinearGradient(0, pad_y, 0, height - pad_y)
        grad.add_color_stop_rgba(0.0, r, g, b, 0.24)
        grad.add_color_stop_rgba(1.0, r, g, b, 0.02)
        cr.set_source(grad)
        cr.fill()

        # Crisp waveform line
        cr.new_path()
        cr.move_to(*pts[0])
        for px, py in pts[1:]:
            cr.line_to(px, py)
        cr.set_source_rgba(r, g, b, 0.92)
        cr.set_line_width(1.6)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()

        # Current sample dot
        cr.set_source_rgba(r, g, b, 1.0)
        cr.arc(pts[-1][0], pts[-1][1], 2.5, 0, 2 * math.pi)
        cr.fill()


class BypassWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, theme: dict[str, Any]) -> None:
        super().__init__(application=app, title="旁路供电")
        self.theme = theme
        self.set_default_size(560, 840)
        self.set_size_request(420, 620)

        self._syncing_ui = False
        self._last_status: dict[str, Any] = {}
        self._prefs: dict[str, Any] = load_prefs()
        self._limit_debounce_id: int | None = None
        self._app_rows: list[Gtk.Widget] = []

        # 3-sample (~4.5s) rolling buffers for smooth power display (reset on state change)
        self._usb_w_buf: deque[float] = deque(maxlen=3)
        self._usb_ma_buf: deque[float] = deque(maxlen=3)
        self._bat_ma_buf: deque[float] = deque(maxlen=3)
        self._bat_w_buf: deque[float] = deque(maxlen=3)
        self._last_beh_key: tuple[str | None, bool | None] = (None, None)

        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        toolbar_view = Adw.ToolbarView()
        self._toast_overlay.set_child(toolbar_view)

        # Header Bar
        header = Adw.HeaderBar()
        title_box = Adw.WindowTitle(title="旁路供电", subtitle="Xiaomi Pad 6S Pro · PM8550B 硬件直供")
        header.set_title_widget(title_box)

        self._doctor_btn = Gtk.Button(icon_name="dialog-information-symbolic", tooltip_text="环境与内核自检 (Doctor)")
        self._doctor_btn.connect("clicked", self._on_doctor_clicked)
        header.pack_end(self._doctor_btn)

        self._refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="立即刷新状态")
        self._refresh_btn.connect("clicked", lambda _b: self.refresh_all())
        header.pack_end(self._refresh_btn)

        toolbar_view.add_top_bar(header)

        # Kernel patch warning banner (hidden when patched)
        self._unpatched_banner = Adw.Banner(
            title="未检测到旁路供电内核补丁（qcom_battmgr）",
            button_label="查看自检详情",
        )
        self._unpatched_banner.connect("button-clicked", self._on_doctor_clicked)
        self._unpatched_banner.set_revealed(False)
        toolbar_view.add_top_bar(self._unpatched_banner)

        # Stuck 5V Fixed-PD recovery banner (only revealed when PD downgraded to 5V/1.6A)
        self._pd_5v_banner = Adw.Banner(
            title="检测到 USB-C PD 降档至 5V/1.6A（支持 9V），可能导致电池补电",
            button_label="恢复 9V PD",
        )
        self._pd_5v_banner.connect("button-clicked", self._on_recover_pd_clicked)
        self._pd_5v_banner.set_revealed(False)
        toolbar_view.add_top_bar(self._pd_5v_banner)
        self._pd_recovering = False

        # Read-only warning banner when Denial's built-in bypass charging is also enabled
        self._denial_conflict_banner = Adw.Banner(
            title="检测到 Denial 内置旁路供电已开启，建议关闭以避免与本工具冲突",
            button_label="打开 Denial 设置" if shutil.which("denial-settings") else "查看自检",
        )
        self._denial_conflict_banner.connect("button-clicked", self._on_denial_conflict_clicked)
        self._denial_conflict_banner.set_revealed(False)
        toolbar_view.add_top_bar(self._denial_conflict_banner)

        # Scrollable main body
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=640, tightening_threshold=460)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        body.set_margin_top(12)
        body.set_margin_bottom(24)
        body.set_margin_start(16)
        body.set_margin_end(16)
        clamp.set_child(body)

        # 1. Hero Live Power Flow Card
        self._hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self._hero_card.add_css_class("bypass-hero-card")
        body.append(self._hero_card)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self._hero_card.append(top_row)

        self._status_pill = Gtk.Label(label="正在读取硬件状态...")
        self._status_pill.add_css_class("status-pill")
        self._status_pill.set_halign(Gtk.Align.START)
        top_row.append(self._status_pill)

        top_row.append(Gtk.Box(hexpand=True))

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
        self._hero_card.append(self._verdict_detail)

        prefer_dark = bool(theme.get("prefer_dark", True))
        self._flow_canvas = PowerFlowCanvas(prefer_dark=prefer_dark)
        self._hero_card.append(self._flow_canvas)

        # Bottom 3 metric tiles
        metrics_grid = Gtk.Grid(column_spacing=8, row_spacing=8, column_homogeneous=True)
        self._hero_card.append(metrics_grid)
        self._metric_bat = self._make_metric_tile("电池电流 / 功率", "-- mA", "-- W")
        self._metric_usb = self._make_metric_tile("USB 输入（均值）", "-- W", "未连接")
        self._metric_cap = self._make_metric_tile("充电上限", "100%", "未限制")
        metrics_grid.attach(self._metric_bat[0], 0, 0, 1, 1)
        metrics_grid.attach(self._metric_usb[0], 1, 0, 1, 1)
        metrics_grid.attach(self._metric_cap[0], 2, 0, 1, 1)

        # Compact 45s USB power sparkline strip
        self._spark_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self._spark_box.add_css_class("spark-strip")
        spark_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        spark_title = Gtk.Label(label="USB 输入功率趋势（45秒）", xalign=0, hexpand=True)
        spark_title.add_css_class("dim-label")
        spark_title.add_css_class("caption")
        self._spark_stats = Gtk.Label(label="--")
        self._spark_stats.add_css_class("dim-label")
        self._spark_stats.add_css_class("caption")
        self._spark_stats.add_css_class("tnum")
        spark_hdr.append(spark_title)
        spark_hdr.append(self._spark_stats)
        self._spark_box.append(spark_hdr)

        self._sparkline = PowerSparkline(prefer_dark=prefer_dark)
        self._spark_box.append(self._sparkline)
        self._hero_card.append(self._spark_box)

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

        # 3-segment mode selector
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

        # Charge limit row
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
        self._limit_value_lbl = Gtk.Label(label="100% (充满旁路)")
        self._limit_value_lbl.add_css_class("accent-badge")
        limit_hdr.append(limit_title)
        limit_hdr.append(self._limit_value_lbl)
        limit_box.append(limit_hdr)

        preset_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, homogeneous=True)
        self._preset_buttons: dict[int, Gtk.Button] = {}
        for pct, text in ((60, "60% 插电"), (80, "80% 推荐"), (90, "90% 均衡"), (100, "100% 旁路")):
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
        boot_group = Adw.PreferencesGroup(title="记忆与开机默认策略")
        body.append(boot_group)

        self._remember_switch = Adw.SwitchRow(
            title="自动记忆模式与充电上限",
            subtitle="手动调整充电上限或切换旁路模式后自动保存，重启自动恢复",
        )
        self._remember_switch.connect("notify::active", self._on_remember_toggled)
        boot_group.add(self._remember_switch)

        self._boot_row = Adw.ActionRow(
            title="当前开机配置",
            subtitle="/etc/xiaomi-sheng-bypass-charging.conf",
        )
        save_boot_btn = Gtk.Button(label="保存当前为开机默认", valign=Gtk.Align.CENTER)
        save_boot_btn.add_css_class("suggested-action")
        save_boot_btn.connect("clicked", self._on_save_boot_clicked)
        self._boot_row.add_suffix(save_boot_btn)
        boot_group.add(self._boot_row)

        self._populate_environment_and_apps()
        self._load_prefs_into_ui()
        self.refresh_all()

        # 1.5s telemetry refresh + low-power gentle flow animation (only while focused)
        GLib.timeout_add(1500, self._on_periodic_refresh)
        GLib.timeout_add(140, self._on_animation_tick)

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
        lbl_s.set_ellipsize(Pango.EllipsizeMode.END)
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

    def _reset_smoothing(self) -> None:
        self._usb_w_buf.clear()
        self._usb_ma_buf.clear()
        self._bat_ma_buf.clear()
        self._bat_w_buf.clear()

    def _populate_environment_and_apps(self) -> None:
        while child := self._env_box.get_first_child():
            self._env_box.remove(child)

        env_info = detect_environments()
        badges = [
            ("Denial 桌面" if env_info["is_denial"] else f"桌面: {env_info['desktop']}", env_info["is_denial"]),
            ("Wayland 窗口感知" if env_info["wayland_available"] else "无 Wayland", env_info["wayland_available"]),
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
        for app_info in list_android_apps():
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
            self._remember_switch.set_active(bool(self._prefs.get("remember_state", True)))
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

            pd_info = st.get("pd", {})
            pd_stuck_5v = bool(pd_info.get("stuck_5v"))
            self._pd_5v_banner.set_revealed(kernel_ok and pd_stuck_5v)
            if not self._pd_recovering:
                self._pd_5v_banner.set_button_label(
                    "恢复 9V PD" if pd_info.get("recover_supported") else "查看自检"
                )

            denial_bypass = st.get("denial_bypass", {})
            self._denial_conflict_banner.set_revealed(kernel_ok and bool(denial_bypass.get("active")))

            beh = st.get("charge_behaviour") or "auto"
            usb_online = bool(st.get("usb", {}).get("online"))
            beh_key = (beh, usb_online, bool(st.get("hardware_bypass_active")))
            if beh_key != self._last_beh_key:
                self._reset_smoothing()
                if not usb_online:
                    self._sparkline.clear()
                self._last_beh_key = beh_key

            vcode = st.get("verdict_code", "DISCHARGING")
            self._status_pill.set_label(f"● {st.get('verdict_label_zh', st.get('verdict', ''))}")
            for cls in ("pill-emerald", "pill-cyan", "pill-amber", "pill-orange", "pill-red", "pill-slate"):
                self._status_pill.remove_css_class(cls)
            pill_cls = {
                "ACTIVE": "pill-emerald",
                "LIMIT_ACTIVE": "pill-emerald",
                "ARMED": "pill-cyan",
                "CHARGING": "pill-amber",
                "SUPPLEMENTING": "pill-orange",
                "INHIBIT_MISMATCH": "pill-red",
                "UNPATCHED": "pill-red",
            }.get(vcode, "pill-slate")
            self._status_pill.add_css_class(pill_cls)

            # Subtle semantic border highlight on hero card
            for cls in ("hero-bypass", "hero-charging", "hero-warn"):
                self._hero_card.remove_css_class(cls)
            if vcode in ("ACTIVE", "LIMIT_ACTIVE"):
                self._hero_card.add_css_class("hero-bypass")
            elif vcode == "CHARGING":
                self._hero_card.add_css_class("hero-charging")
            elif vcode in ("SUPPLEMENTING", "INHIBIT_MISMATCH", "UNPATCHED"):
                self._hero_card.add_css_class("hero-warn")

            self._verdict_detail.set_label(st.get("verdict_detail_zh", ""))

            bat = st.get("battery", {})
            usb = st.get("usb", {})

            cap = bat.get("capacity_pct")
            self._soc_label.set_label(f"{cap}%" if cap is not None else "--%")
            temp = bat.get("temp_c")
            self._temp_pill.set_label(f"{temp:.1f}°C" if temp is not None else "--°C")

            # Rolling average updates
            bat_ma_raw = bat.get("current_ma")
            bat_w_raw = bat.get("power_w")
            bat_v = bat.get("voltage_v")
            if bat_ma_raw is not None:
                self._bat_ma_buf.append(bat_ma_raw)
            if bat_w_raw is not None:
                self._bat_w_buf.append(bat_w_raw)

            smooth_bat_ma = sum(self._bat_ma_buf) / len(self._bat_ma_buf) if self._bat_ma_buf else None
            smooth_bat_w = sum(self._bat_w_buf) / len(self._bat_w_buf) if self._bat_w_buf else None

            if smooth_bat_ma is not None:
                if abs(smooth_bat_ma) < 1.0:
                    self._metric_bat[1].set_label("0 mA")
                else:
                    sign = "+" if smooth_bat_ma > 0 else ""
                    self._metric_bat[1].set_label(f"{sign}{int(round(smooth_bat_ma))} mA")
            else:
                self._metric_bat[1].set_label("n/a")
            self._metric_bat[2].set_label(
                f"{smooth_bat_w:+.2f} W · {bat_v:.2f}V"
                if (smooth_bat_w is not None and bat_v is not None)
                else (bat.get("status") or "n/a")
            )

            uw_raw = usb.get("power_w")
            uv = usb.get("voltage_v")
            ua_raw = usb.get("current_ma")
            smooth_usb_w: float | None = None
            if usb_online:
                if uw_raw is not None:
                    self._usb_w_buf.append(uw_raw)
                if ua_raw is not None:
                    self._usb_ma_buf.append(ua_raw)
                smooth_usb_w = sum(self._usb_w_buf) / len(self._usb_w_buf) if self._usb_w_buf else uw_raw
                smooth_usb_ma = sum(self._usb_ma_buf) / len(self._usb_ma_buf) if self._usb_ma_buf else ua_raw

                self._metric_usb[1].set_label(f"{smooth_usb_w:.1f} W" if smooth_usb_w is not None else "已接通")
                self._metric_usb[2].set_label(
                    f"{usb.get('type') or 'USB'} · {uv:.1f}V / {int(round(smooth_usb_ma))}mA"
                    if (uv is not None and smooth_usb_ma is not None)
                    else str(usb.get("type") or "USB")
                )

                self._spark_box.set_visible(True)
                if uw_raw is not None:
                    spark_rgb = (
                        (0.204, 0.827, 0.600)
                        if vcode in ("ACTIVE", "LIMIT_ACTIVE")
                        else ((0.984, 0.749, 0.141) if vcode == "CHARGING" else (0.220, 0.741, 0.973))
                    )
                    self._sparkline.push(uw_raw, spark_rgb)
                    peak = max(self._sparkline.samples)
                    avg_all = sum(self._sparkline.samples) / len(self._sparkline.samples)
                    self._spark_stats.set_label(f"均值 {avg_all:.1f}W · 瞬时 {uw_raw:.1f}W · 峰值 {peak:.1f}W")
            else:
                self._metric_usb[1].set_label("未接入")
                self._metric_usb[2].set_label("仅电池供电")
                self._spark_box.set_visible(False)

            thr = st.get("charge_control_end_threshold")
            if thr is None or thr == 0:
                self._metric_cap[1].set_label("n/a")
                self._metric_cap[2].set_label("需内核补丁")
            elif thr >= LIMIT_MAX:
                self._metric_cap[1].set_label("100%")
                self._metric_cap[2].set_label("充满归零旁路 · 95% 回充")
            else:
                self._metric_cap[1].set_label(f"{thr}%")
                self._metric_cap[2].set_label(f"低于 {max(LIMIT_MIN - 5, thr - 5)}% 回充")

            # Controls state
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
                self._limit_value_lbl.set_label("100% (充满旁路)" if thr == LIMIT_MAX else f"{thr}%")
                if thr < LIMIT_MAX and is_bypass_on:
                    self._limit_hint.set_label(
                        f"已记住 {thr}% 上限：关闭旁路后自动恢复此电量保护（低于 {thr - 5}% 回充）"
                    )
                elif thr < LIMIT_MAX:
                    self._limit_hint.set_label(
                        f"充至 {thr}% 自动转入硬件旁路直供，低于 {thr - 5}% 恢复充电（已同步 UPower）"
                    )
                else:
                    self._limit_hint.set_label(
                        "默认策略：充至 100% 且电流归零后自动转入硬件旁路直供，低于 95% 自动回充"
                    )

            cfg = st.get("config", {})
            if cfg.get("exists") and "error" not in cfg:
                self._boot_row.set_subtitle(f"MODE={cfg['mode']} · LIMIT={cfg['limit']}% ({cfg['path']})")
            else:
                self._boot_row.set_subtitle(f"未创建配置文件，默认 MODE=auto · LIMIT=100% ({cfg.get('path')})")

            self._flow_canvas.update_status(st, smooth_usb_w, smooth_bat_ma)
        finally:
            self._syncing_ui = False

    def _apply_mode_async(self, target_mode: str) -> None:
        bat_dir, _, config_path = get_paths()

        def _work() -> tuple[str, dict[str, Any]]:
            set_mode(bat_dir, target_mode, allow_pkexec=True)
            saved = remember_charge_state(bat_dir, config_path, mode=target_mode)
            return target_mode, saved

        def _done(res: tuple[str, dict[str, Any]] | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"切换失败：{err}")
            elif res is not None:
                mode_val, saved = res
                self._reset_smoothing()
                if mode_val != "auto" and saved.get("skipped"):
                    save_prefs({"preferred_bypass_mode": mode_val})
                suffix = "（已记忆）" if (saved.get("saved_config") or saved.get("saved_prefs")) else ""
                labels = {
                    "auto": f"已切换为自动充电模式{suffix}",
                    "inhibit-charge": f"已开启持续硬件旁路供电 (~0 mA){suffix}",
                    "inhibit-charge-awake": f"已开启亮屏旁路（休眠自动恢复充电）{suffix}",
                }
                self._toast(labels.get(mode_val, f"已切换至 {mode_val}{suffix}"))
            self.refresh_all()

        self._run_async(_work, _done)

    def _apply_limit_async(self, target_limit: int) -> None:
        bat_dir, _, config_path = get_paths()

        def _work() -> tuple[int, dict[str, Any]]:
            set_limit(bat_dir, target_limit, allow_pkexec=True)
            saved = remember_charge_state(bat_dir, config_path, limit=target_limit)
            return target_limit, saved

        def _done(res: tuple[int, dict[str, Any]] | None, err: Exception | None) -> None:
            if err is not None:
                self._toast(f"设置充电上限失败：{err}")
            elif res is not None:
                lim_val, saved = res
                self._reset_smoothing()
                suffix = "（已记忆，重启保留）" if (saved.get("saved_config") or saved.get("saved_prefs")) else ""
                msg = (
                    f"充电上限已设为 100%（充满归零后自动旁路，低于 95% 回充）{suffix}"
                    if lim_val == LIMIT_MAX
                    else f"充电上限已设为 {lim_val}%{suffix}"
                )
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
        self._limit_value_lbl.set_label("100% (充满旁路)" if val == LIMIT_MAX else f"{val}%")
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

    def _on_denial_conflict_clicked(self, _banner: Adw.Banner) -> None:
        denial_settings = shutil.which("denial-settings")
        if denial_settings:
            try:
                subprocess.Popen(
                    [denial_settings, "--page=power"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except OSError:
                pass
        self._on_doctor_clicked()

    def _on_recover_pd_clicked(self, _banner: Adw.Banner) -> None:
        pd_info = self._last_status.get("pd", {})
        if not pd_info.get("recover_supported"):
            self._on_doctor_clicked()
            return
        if self._pd_recovering:
            return
        self._pd_recovering = True
        self._pd_5v_banner.set_button_label("正在协商 9V...")
        bat_dir, _, _ = get_paths()

        def _work() -> str:
            return recover_fixed_pd_9v(bat_dir, allow_pkexec=True)

        def _done(res: str | None, err: Exception | None) -> None:
            self._pd_recovering = False
            if err is not None:
                self._toast(f"9V PD 恢复失败：{err}")
            elif res == "already_9v":
                self._toast("当前已是 9V PD 供电，无需恢复")
            else:
                self._reset_smoothing()
                self._toast("已软恢复 9V / 2A PD 供电（USB 与显示未断开）")
            self.refresh_all()

        self._run_async(_work, _done)

    def _on_remember_toggled(self, switch: Adw.SwitchRow, _pspec: Any) -> None:
        if self._syncing_ui:
            return
        enabled = switch.get_active()
        save_prefs({"remember_state": enabled})
        if enabled:
            bat_dir, _, config_path = get_paths()
            saved = remember_charge_state(bat_dir, config_path, force=True)
            self._toast(f"已开启自动记忆（当前：MODE={saved['mode']} · LIMIT={saved['limit']}%）")
            self.refresh_all()
        else:
            self._toast("已关闭自动记忆（仅在手动点击保存时更新开机配置）")

    def _on_save_boot_clicked(self, _btn: Gtk.Button) -> None:
        _, _, config_path = get_paths()
        mode = self._last_status.get("charge_behaviour") or "auto"
        thr = self._last_status.get("charge_control_end_threshold")
        limit = thr if (isinstance(thr, int) and LIMIT_MIN <= thr <= LIMIT_MAX) else LIMIT_MAX

        def _work() -> tuple[str, int]:
            save_config(config_path, mode, limit, allow_pkexec=True)
            try:
                save_prefs({"saved_mode": mode, "saved_limit": limit})
            except OSError:
                pass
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

    # Solid, crisp layered tones (avoids translucent stacking artifacts under Denial's glass shader)
    if prefer_dark:
        win_bg = "#131720"
        hdr_bg = "#131720"
        card_bg = "#1a202c"
        tile_bg = "#202837"
        seg_bg = "#141923"
        border = "#2a3346"
        muted_pill_bg = "#202837"
        muted_pill_fg = "#94a3b8"
        preset_bg = "#222b3b"
        preset_hover = "#2a3548"
        trough_bg = "#273145"
        thumb_bg = "#f8fafc"
        accent_bg = "#10b981"
        accent_fg = "#041610"
        accent_text = "#34d399"
    else:
        win_bg = "#f3f5f9"
        hdr_bg = "#f3f5f9"
        card_bg = "#ffffff"
        tile_bg = "#f6f8fb"
        seg_bg = "#e9eef5"
        border = "#dce3ee"
        muted_pill_bg = "#e9eef5"
        muted_pill_fg = "#475569"
        preset_bg = "#eef2f7"
        preset_hover = "#e2e8f0"
        trough_bg = "#dbe3ee"
        thumb_bg = "#ffffff"
        accent_bg = "#059669"
        accent_fg = "#ffffff"
        accent_text = "#059669"

    css = f"""
    :root {{
        --accent-bg-color: {accent_bg};
        --accent-fg-color: {accent_fg};
        --accent-color: {accent_text};
        --window-bg-color: {win_bg};
        --view-bg-color: {win_bg};
        --headerbar-bg-color: {hdr_bg};
        --card-bg-color: {card_bg};
        --shade-color: transparent;
    }}
    window.background {{
        background-color: {win_bg};
        box-shadow: none;
    }}
    headerbar {{
        background-color: {hdr_bg};
        box-shadow: none;
    }}
    list.boxed-list,
    list.boxed-list > row,
    .card,
    button,
    togglebutton,
    toast {{
        box-shadow: none;
    }}
    list.boxed-list {{
        border: 1px solid {border};
        border-radius: {radius}px;
    }}
    /* Crisp, zero-shadow Gtk.Scale ("充电条"): fixed trough height, only thumb scales gently */
    scale {{
        padding-top: 9px;
        padding-bottom: 9px;
    }}
    scale > trough,
    scale:hover > trough,
    scale:active > trough,
    scale.horizontal.fine-tune > trough {{
        min-height: 6px;
        margin: 0;
        border-radius: 999px;
        background-color: {trough_bg};
        background-image: none;
        border: none;
        box-shadow: none;
    }}
    scale > trough > highlight,
    scale:hover > trough > highlight,
    scale:active > trough > highlight,
    scale.horizontal.fine-tune > trough > highlight {{
        min-height: 6px;
        margin: 0;
        border-radius: 999px;
        background-color: {accent_bg};
        background-image: none;
        border: none;
        box-shadow: none;
    }}
    scale > trough > slider,
    scale.horizontal.fine-tune > trough > slider,
    scale > trough > slider:focus,
    scale > trough > slider:backdrop,
    scale > trough > slider:disabled {{
        min-width: 18px;
        min-height: 18px;
        margin: -6px;
        border-radius: 999px;
        background-color: {thumb_bg};
        border: 2px solid {accent_bg};
        box-shadow: none;
        outline: none;
        transform: scale(1.0);
        transition: transform 120ms ease;
    }}
    scale:hover > trough > slider,
    scale > trough > slider:hover {{
        min-width: 18px;
        min-height: 18px;
        margin: -6px;
        background-color: {thumb_bg};
        border: 2px solid {accent_bg};
        box-shadow: none;
        transform: scale(1.12);
    }}
    scale:active > trough > slider,
    scale > trough > slider:active,
    scale.horizontal.fine-tune:active > trough > slider {{
        min-width: 18px;
        min-height: 18px;
        margin: -6px;
        background-color: {thumb_bg};
        border: 2px solid {accent_bg};
        box-shadow: none;
        transform: scale(1.18);
    }}
    /* Crisp, zero-shadow Gtk.Switch styling */
    switch,
    switch > slider,
    switch:checked > slider {{
        box-shadow: none;
    }}
    switch > slider {{
        background-color: {thumb_bg};
        border: 1px solid {border};
    }}
    switch:checked > slider {{
        border-color: {accent_bg};
    }}
    .tnum {{
        font-feature-settings: "tnum";
    }}
    .bypass-hero-card {{
        background-color: {card_bg};
        border: 1px solid {border};
        border-radius: {radius + 4}px;
        padding: 15px;
    }}
    .hero-bypass {{
        border-color: #1f5c4a;
    }}
    .hero-charging {{
        border-color: #5c491f;
    }}
    .hero-warn {{
        border-color: #6b3b1f;
    }}
    .status-pill {{
        padding: 5px 12px;
        border-radius: 999px;
        font-weight: 700;
        font-size: 13px;
    }}
    .pill-emerald {{ background-color: #11352b; color: #34d399; border: 1px solid #1f6b53; }}
    .pill-cyan    {{ background-color: #103144; color: #38bdf8; border: 1px solid #1d6285; }}
    .pill-amber   {{ background-color: #3a2d10; color: #fbbf24; border: 1px solid #745819; }}
    .pill-orange  {{ background-color: #3f2412; color: #fb923c; border: 1px solid #804720; }}
    .pill-red     {{ background-color: #3e191e; color: #f87171; border: 1px solid #7f2b35; }}
    .pill-slate   {{ background-color: #202837; color: #94a3b8; border: 1px solid #334155; }}

    .soc-big {{
        font-size: 24px;
        font-weight: 800;
        font-feature-settings: "tnum";
    }}
    .metric-chip-sm {{
        padding: 3px 9px;
        border-radius: 999px;
        background-color: {tile_bg};
        border: 1px solid {border};
        font-size: 12px;
        font-feature-settings: "tnum";
    }}
    .metric-tile {{
        background-color: {tile_bg};
        border: 1px solid {border};
        border-radius: {radius - 2}px;
        padding: 9px 11px;
    }}
    .metric-val {{
        font-size: 16px;
        font-weight: 700;
        font-feature-settings: "tnum";
    }}
    .spark-strip {{
        background-color: {tile_bg};
        border: 1px solid {border};
        border-radius: {radius - 2}px;
        padding: 8px 11px 6px 11px;
    }}
    .mode-segment-box {{
        background-color: {seg_bg};
        border: 1px solid {border};
        border-radius: {radius - 1}px;
        padding: 4px;
    }}
    .mode-segment-btn {{
        border-radius: {max(6, radius - 4)}px;
        min-height: 38px;
        font-weight: 600;
        background: transparent;
        box-shadow: none;
        border: none;
    }}
    .mode-segment-btn:checked {{
        background-color: {accent_bg};
        color: {accent_fg};
    }}
    .preset-chip {{
        border-radius: 999px;
        min-height: 32px;
        font-size: 12px;
        font-weight: 600;
        background-color: {preset_bg};
        border: 1px solid {border};
        box-shadow: none;
    }}
    .preset-chip:hover {{
        background-color: {preset_hover};
    }}
    .preset-chip-active {{
        background-color: #11352b;
        color: #34d399;
        border: 1px solid #1f6b53;
    }}
    .accent-badge {{
        font-weight: 700;
        color: {accent_text};
        font-feature-settings: "tnum";
    }}
    .env-pill-active {{
        padding: 4px 10px;
        border-radius: 999px;
        font-size: 11.5px;
        font-weight: 600;
        background-color: #11352b;
        color: #34d399;
        border: 1px solid #1f6b53;
    }}
    .env-pill-muted {{
        padding: 4px 10px;
        border-radius: 999px;
        font-size: 11.5px;
        background-color: {muted_pill_bg};
        color: {muted_pill_fg};
        border: 1px solid {border};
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
