#!/usr/bin/env python3
"""Unit tests for Waydroid/Droidloom auto-bypass watcher, Denial theme, and tray D-Bus layout."""

from __future__ import annotations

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
            )
        }
        os.environ["SHENG_BYPASS_CHARGING_SYSFS_ROOT"] = str(self.sysfs)
        os.environ["SHENG_BYPASS_CHARGING_CONFIG"] = str(self.cfg)
        os.environ["SHENG_BYPASS_CHARGING_PREFS"] = str(self.prefs_file)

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


class TrayAndMenuVariantTest(unittest.TestCase):
    def test_cairo_icon_and_dbusmenu_layout(self) -> None:
        try:
            import cairo  # noqa: F401
            import gi

            gi.require_version("GLib", "2.0")
            from gi.repository import GLib
            from sheng_bypass_charging.tray import BypassTrayDaemon, render_tray_icon_argb32
        except Exception as exc:  # noqa: BLE001
            self.skipTest(f"GTK/Cairo/GLib bindings unavailable in CI: {exc}")

        raw = render_tray_icon_argb32("ACTIVE", 85, 48)
        self.assertEqual(len(raw), 48 * 48 * 4)
        self.assertTrue(any(b != 0 for b in raw))

        daemon = BypassTrayDaemon(GLib.MainLoop())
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
