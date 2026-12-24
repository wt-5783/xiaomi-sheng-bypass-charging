#!/usr/bin/env python3
"""Unit tests for Waydroid/Droidloom auto-bypass watcher, Denial theme, and tray D-Bus layout."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sheng_bypass_charging.core import (  # noqa: E402
    collect_status,
    decode_fixed_pdo,
    is_fixed_9v_pdo,
    read_denial_bypass_state,
    read_denial_theme,
    remember_charge_state,
    restore_remembered_state_if_needed,
)
from sheng_bypass_charging.watcher import (  # noqa: E402
    AutoBypassController,
    match_auto_bypass_windows,
)


class WatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sysfs = self.root / "sysfs"
        self.bat = self.sysfs / "qcom-battmgr-bat"
        self.usb = self.sysfs / "qcom-battmgr-usb"
        self.bat.mkdir(parents=True)
        self.usb.mkdir(parents=True)
        self.cfg = self.root / "etc" / "xiaomi-sheng-bypass-charging.conf"
        self.prefs_file = self.root / "prefs.json"
        self.denial_settings = self.root / "denial-settings.json"

        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "80\n")
        self._write(self.bat / "status", "Charging\n")
        self._write(self.bat / "capacity", "65\n")
        self._write(self.bat / "current_now", "2200000\n")
        self._write(self.bat / "voltage_now", "4100000\n")
        self._write(self.bat / "temp", "340\n")

        self._write(self.usb / "online", "1\n")
        self._write(self.usb / "usb_type", "[PD_PPS]\n")
        self._write(self.usb / "voltage_now", "9000000\n")
        self._write(self.usb / "current_now", "1500000\n")

        self._old_env = {
            k: os.environ.get(k)
            for k in (
                "SHENG_BYPASS_CHARGING_SYSFS_ROOT",
                "SHENG_BYPASS_CHARGING_CONFIG",
                "SHENG_BYPASS_CHARGING_PREFS",
                "SHENG_BYPASS_CHARGING_DENIAL_SETTINGS",
            )
        }
        os.environ["SHENG_BYPASS_CHARGING_SYSFS_ROOT"] = str(self.sysfs)
        os.environ["SHENG_BYPASS_CHARGING_CONFIG"] = str(self.cfg)
        os.environ["SHENG_BYPASS_CHARGING_PREFS"] = str(self.prefs_file)
        os.environ["SHENG_BYPASS_CHARGING_DENIAL_SETTINGS"] = str(self.denial_settings)

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_window_matching_waydroid_droidloom_and_steam(self) -> None:
        windows = [
            {"app_id": "kitty", "title": "shell"},
            {"app_id": "waydroid.com.miHoYo.Yuanshen", "title": "Genshin"},
            {"app_id": "cn.com.langeasy.LangEasyLexis", "title": "不背单词"},
            {"app_id": "steam_app_1245620", "title": "Elden Ring"},
        ]
        droid_pkgs = {"cn.com.langeasy.LangEasyLexis"}

        all_android = match_auto_bypass_windows(
            windows,
            scope="all_android",
            selected_patterns=["steam_app_*"],
            droidloom_packages=droid_pkgs,
        )
        self.assertEqual(
            all_android,
            ["waydroid.com.miHoYo.Yuanshen", "cn.com.langeasy.LangEasyLexis", "steam_app_1245620"],
        )

        selected_only = match_auto_bypass_windows(
            windows,
            scope="selected",
            selected_patterns=["waydroid*"],
            droidloom_packages=droid_pkgs,
        )
        self.assertEqual(selected_only, ["waydroid.com.miHoYo.Yuanshen"])

        fallback = match_auto_bypass_windows(
            [],
            scope="all_android",
            selected_patterns=[],
            droidloom_packages=set(),
            waydroid_session_active=True,
        )
        self.assertEqual(fallback, ["Waydroid"])

    def test_auto_bypass_lifecycle_and_manual_override(self) -> None:
        ctrl = AutoBypassController(debounce_release_sec=0.05)
        ctrl._droidloom_packages = {"com.example.game"}
        ctrl._last_pkg_refresh = time.monotonic()

        prefs = {
            "auto_android_enabled": True,
            "auto_android_mode": "inhibit-charge",
            "auto_android_scope": "all_android",
            "auto_apps": [],
            "only_when_usb_online": True,
            "notify_on_switch": False,
        }

        # 1. Android window opens while USB online -> engages bypass
        trigger = ctrl.evaluate(
            [{"app_id": "com.example.game", "title": "Game"}],
            prefs=prefs,
        )
        self.assertEqual(trigger, "com.example.game")
        self.assertTrue(ctrl.owned_by_auto)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge")

        # 2. Android window closes -> after debounce, restores auto
        ctrl.evaluate([], prefs=prefs)
        time.sleep(0.08)
        ctrl.evaluate([], prefs=prefs)
        self.assertFalse(ctrl.owned_by_auto)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "auto")

        # 3. If user manually enabled bypass BEFORE opening Android app, closing app must NOT disable it
        self._write(self.bat / "charge_behaviour", "inhibit-charge\n")
        ctrl.evaluate([{"app_id": "com.example.game", "title": "Game"}], prefs=prefs)
        self.assertFalse(ctrl.owned_by_auto)
        ctrl.evaluate([], prefs=prefs)
        time.sleep(0.08)
        ctrl.evaluate([], prefs=prefs)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge")

    def test_verdict_limit_active_and_theme_reader(self) -> None:
        self._write(self.bat / "capacity", "80\n")
        self._write(self.bat / "current_now", "0\n")
        self._write(self.bat / "status", "Not charging\n")
        st = collect_status(self.bat, self.usb, self.cfg)
        self.assertEqual(st["verdict_code"], "LIMIT_ACTIVE")
        theme = read_denial_theme()
        self.assertIn("accent_hex", theme)

        # PDO decoding checks
        self.assertEqual(decode_fixed_pdo("0002d12c"), {"voltage_mv": 9000, "current_ma": 3000})
        self.assertTrue(is_fixed_9v_pdo("0002d12c"))
        self.assertFalse(is_fixed_9v_pdo("0001912c"))  # 5V / 3A
        self.assertIsNone(decode_fixed_pdo("c0000000"))  # PPS APDO
        self.assertIsNone(decode_fixed_pdo("00000000"))

    def test_readonly_config_fallback_restore_on_login(self) -> None:
        # Simulate an older install where /etc/xiaomi-sheng-bypass-charging.conf is read-only
        self._write(self.cfg, "MODE=auto\nLIMIT=100\n")
        os.utime(self.cfg, (time.time() - 30, time.time() - 30))
        self.cfg.chmod(0o444)
        try:
            res = remember_charge_state(self.bat, self.cfg, mode="auto", limit=95, prefs_path=self.prefs_file)
            self.assertFalse(res["saved_config"])
            self.assertTrue(res["saved_prefs"])

            # Simulate reboot with boot config applying LIMIT=100
            self._write(self.bat / "charge_control_end_threshold", "100\n")
            restored = restore_remembered_state_if_needed(self.bat, self.cfg, prefs_path=self.prefs_file)
            self.assertTrue(restored)
            self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "95")
        finally:
            self.cfg.chmod(0o644)

    def test_denial_login_reset_restore_and_yield_when_denial_active(self) -> None:
        # User remembers MODE=inhibit-charge-awake + LIMIT=95 in boot config & prefs
        remember_charge_state(
            self.bat,
            self.cfg,
            mode="inhibit-charge-awake",
            limit=95,
            prefs_path=self.prefs_file,
        )
        self._write(self.bat / "charge_control_end_threshold", "95\n")
        # Simulate deniald startup overwriting charge_behaviour back to auto while Denial bypass is OFF
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.denial_settings, json.dumps({"charging": {"bypass": False}}))

        self.assertFalse(read_denial_bypass_state(self.denial_settings)["active"])
        restored = restore_remembered_state_if_needed(
            self.bat,
            self.cfg,
            prefs_path=self.prefs_file,
            denial_settings_path=self.denial_settings,
        )
        self.assertTrue(restored)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake")

        # When live sysfs already matches MODE=auto + LIMIT=95, restore is a no-op
        remember_charge_state(self.bat, self.cfg, mode="auto", limit=95, prefs_path=self.prefs_file)
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self.assertFalse(
            restore_remembered_state_if_needed(
                self.bat,
                self.cfg,
                prefs_path=self.prefs_file,
                denial_settings_path=self.denial_settings,
            )
        )

        # When Denial's own bypass switch IS enabled, restore yields instead of fighting Denial
        remember_charge_state(
            self.bat,
            self.cfg,
            mode="inhibit-charge-awake",
            limit=95,
            prefs_path=self.prefs_file,
        )
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.denial_settings, json.dumps({"charging": {"bypassForApps": True}}))
        self.assertTrue(read_denial_bypass_state(self.denial_settings)["active"])
        self.assertFalse(
            restore_remembered_state_if_needed(
                self.bat,
                self.cfg,
                prefs_path=self.prefs_file,
                denial_settings_path=self.denial_settings,
            )
        )
        self.assertIn("[auto]", (self.bat / "charge_behaviour").read_text())


class TrayAndMenuVariantTest(unittest.TestCase):
    def test_cairo_icon_and_dbusmenu_layout(self) -> None:
        try:
            import xml.etree.ElementTree as ET

            import cairo  # noqa: F401
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib
            from sheng_bypass_charging.tray import (
                BypassTrayDaemon,
                TRAY_PIXMAP_SIZE,
                render_tray_icon_argb32,
                render_tray_icon_svg,
            )
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"GTK/Cairo/GLib bindings unavailable in CI: {exc}")

        # Verify orthogonal D2 ring-gauge SVG output across all states & dark/light palettes
        svg_active = render_tray_icon_svg("ACTIVE", 55, prefer_dark=True)
        svg_limit = render_tray_icon_svg("LIMIT_ACTIVE", 95, prefer_dark=True)
        self.assertEqual(svg_active, svg_limit)  # D2: unified full emerald ring + plug
        self.assertIn("#34da99", svg_active)
        self.assertIn('x="9.448"', svg_active)  # plug

        # Bypass supplementing -> coral red SOC ring + plug
        svg_supp = render_tray_icon_svg("SUPPLEMENTING", 85, prefer_dark=True)
        self.assertIn("#f7584a", svg_supp)
        self.assertIn('x="9.448"', svg_supp)

        # Weak charger draining while not bypassed -> coral red SOC ring + bolt
        svg_weak = render_tray_icon_svg("DISCHARGING_USB", 35, prefer_dark=True)
        self.assertIn("#f7584a", svg_weak)
        self.assertIn("M 13.116 6.048", svg_weak)  # bolt

        # Unplugged ARMED -> plain white battery ring + dot (no plug when unplugged)
        svg_armed = render_tray_icon_svg("ARMED", 80, prefer_dark=True)
        svg_disch = render_tray_icon_svg("DISCHARGING", 80, prefer_dark=True)
        self.assertEqual(svg_armed, svg_disch)
        self.assertIn("#e0e8f3", svg_armed)
        self.assertIn('r="3.0"', svg_armed)

        # Naturally FULL -> white full ring + dot (never green bypass)
        svg_full = render_tray_icon_svg("FULL", 100, prefer_dark=True)
        self.assertIn("#e0e8f3", svg_full)
        self.assertIn('r="3.0"', svg_full)
        self.assertNotIn("#34da99", svg_full)

        # UNPATCHED -> reflects real battery state (amber bolt if charging, white dot if on battery)
        svg_unp_chg = render_tray_icon_svg(
            "UNPATCHED", 50, prefer_dark=True, usb_online=True, bat_current_ma=1800.0
        )
        self.assertIn("#fcc12a", svg_unp_chg)
        self.assertIn("M 13.116 6.048", svg_unp_chg)
        svg_unp_bat = render_tray_icon_svg(
            "UNPATCHED", 50, prefer_dark=True, usb_online=False, bat_current_ma=-500.0
        )
        self.assertIn("#e0e8f3", svg_unp_bat)
        self.assertIn('r="3.0"', svg_unp_bat)

        # IDLE while Charging must NOT produce a stray white plug icon; keep amber bolt
        svg_idle_chg = render_tray_icon_svg("IDLE", 35, prefer_dark=True, bat_status="Charging")
        self.assertIn("#fcc12a", svg_idle_chg)
        self.assertNotIn("#e0e8f3", svg_idle_chg)

        # Debounce test: transient current oscillation (CHARGING <-> IDLE <-> DISCHARGING_USB)
        # must NOT flicker the tray icon until sustained for 3 consecutive ticks,
        # while a real mode change (charge_behaviour -> inhibit-charge) switches immediately.
        deb = BypassTrayDaemon(GLib.MainLoop())
        base_st = {
            "kernel_supported": True,
            "charge_behaviour": "auto",
            "usb": {"online": True},
            "battery": {"capacity_pct": 35, "status": "Charging", "current_ma": 500.0},
            "verdict_code": "CHARGING",
        }
        _, s1 = deb._stabilize_icon_vcode(base_st, prefer_dark=True)
        self.assertEqual(s1["group"], "charging")
        # 1 tick of IDLE + 2 ticks of DISCHARGING_USB -> must hold charging without flickering
        _, s2 = deb._stabilize_icon_vcode({**base_st, "verdict_code": "IDLE"}, prefer_dark=True)
        self.assertEqual(s2["group"], "charging")
        _, s3 = deb._stabilize_icon_vcode({**base_st, "verdict_code": "DISCHARGING_USB"}, prefer_dark=True)
        self.assertEqual(s3["group"], "charging")
        _, s4 = deb._stabilize_icon_vcode({**base_st, "verdict_code": "DISCHARGING_USB"}, prefer_dark=True)
        self.assertEqual(s4["group"], "charging")
        # 3rd consecutive tick of DISCHARGING_USB -> cleanly switches to charging_drain (coral bolt)
        _, s5 = deb._stabilize_icon_vcode({**base_st, "verdict_code": "DISCHARGING_USB"}, prefer_dark=True)
        self.assertEqual(s5["group"], "charging_drain")
        self.assertEqual(s5["glyph"], "bolt")
        # Hardware mode toggle -> immediate switch (0 debounce delay)
        _, s6 = deb._stabilize_icon_vcode(
            {**base_st, "charge_behaviour": "inhibit-charge", "verdict_code": "ACTIVE"},
            prefer_dark=True,
        )
        self.assertEqual(s6["group"], "bypass")

        # Full-charge kernel hardware bypass latch (MODE=auto, hardware_bypass_active False -> True)
        # must also switch immediately to green full ring + plug with 0 debounce delay.
        deb2 = BypassTrayDaemon(GLib.MainLoop())
        full_chg = {
            **base_st,
            "hardware_bypass_active": False,
            "battery": {"capacity_pct": 100, "status": "Charging", "current_ma": 300.0},
            "verdict_code": "CHARGING",
        }
        _, f1 = deb2._stabilize_icon_vcode(full_chg, prefer_dark=True)
        self.assertEqual(f1["group"], "charging")
        _, f2 = deb2._stabilize_icon_vcode(
            {
                **full_chg,
                "hardware_bypass_active": True,
                "battery": {"capacity_pct": 100, "status": "Full", "current_ma": 0.0},
                "verdict_code": "LIMIT_ACTIVE",
            },
            prefer_dark=True,
        )
        self.assertEqual(f2["group"], "bypass")
        self.assertEqual(f2["glyph"], "plug")

        for vcode in ("ACTIVE", "LIMIT_ACTIVE", "CHARGING", "SUPPLEMENTING", "DISCHARGING_USB", "ARMED", "DISCHARGING", "FULL", "IDLE", "UNPATCHED"):
            for dark in (True, False):
                doc = render_tray_icon_svg(vcode, 65, prefer_dark=dark)
                root_el = ET.fromstring(doc)
                self.assertTrue(root_el.tag.endswith("svg"))

        # Verify 36x36 HiDPI default and custom size Cairo fallback pixmaps
        raw_default = render_tray_icon_argb32("ACTIVE", 85)
        self.assertEqual(len(raw_default), TRAY_PIXMAP_SIZE * TRAY_PIXMAP_SIZE * 4)
        self.assertTrue(any(b != 0 for b in raw_default))
        raw_48 = render_tray_icon_argb32("CHARGING", 45, 48)
        self.assertEqual(len(raw_48), 48 * 48 * 4)

        daemon = BypassTrayDaemon(GLib.MainLoop())
        with tempfile.TemporaryDirectory() as tmp_dir:
            daemon._icon_dir = Path(tmp_dir)
            self.assertTrue(daemon._ensure_svg_icon("sheng-bypass-dark-bypass", svg_active))
            self.assertTrue((Path(tmp_dir) / "sheng-bypass-dark-bypass.svg").is_file())

        daemon._status = {
            "kernel_supported": True,
            "verdict_code": "ACTIVE",
            "verdict_label_zh": "硬件旁路直供中",
            "charge_behaviour": "inhibit-charge",
            "charge_control_end_threshold": 80,
            "battery": {"capacity_pct": 85, "current_ma": 0.0},
            "usb": {"online": True, "power_w": 14.5},
            "pd": {"stuck_5v": True, "recover_supported": True},
        }
        root = daemon._build_menu_root()
        reply = GLib.Variant.new_tuple(GLib.Variant("u", 1), root)
        self.assertEqual(reply.get_type_string(), "(u(ia{sv}av))")
        subtree = daemon._find_subtree(root, 20)  # ID_LIMIT_MENU
        self.assertIsNotNone(subtree)
        rec_item = daemon._find_subtree(root, 35)  # ID_RECOVER_PD
        self.assertIsNotNone(rec_item)
        self.assertTrue(rec_item.get_child_value(1).lookup_value("visible", None).get_boolean())


if __name__ == "__main__":
    unittest.main()
