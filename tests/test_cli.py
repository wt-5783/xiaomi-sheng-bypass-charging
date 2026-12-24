#!/usr/bin/env python3
"""Unit tests for bin/sheng-bypass-charging using a mocked sysfs tree."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "bin" / "sheng-bypass-charging"


class ShengBypassCLITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sysfs = self.root / "sysfs"
        self.bat = self.sysfs / "qcom-battmgr-bat"
        self.usb = self.sysfs / "qcom-battmgr-usb"
        self.xm = self.root / "xiaomi"
        self.bat.mkdir(parents=True)
        self.usb.mkdir(parents=True)
        self.xm.mkdir(parents=True)
        self.cfg = self.root / "etc" / "xiaomi-sheng-bypass-charging.conf"

        # Default mocked patched-kernel state: 85% SOC, USB PD online, charging
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "100\n")
        self._write(self.bat / "status", "Charging\n")
        self._write(self.bat / "capacity", "85\n")
        self._write(self.bat / "current_now", "2500000\n")
        self._write(self.bat / "voltage_now", "4200000\n")
        self._write(self.bat / "temp", "345\n")

        self._write(self.usb / "online", "1\n")
        self._write(self.usb / "usb_type", "Unknown SDP DCP CDP ACA C [PD_PPS] BrickID\n")
        self._write(self.usb / "voltage_now", "9000000\n")
        self._write(self.usb / "voltage_max", "9000000\n")
        self._write(self.usb / "current_now", "1800000\n")
        self._write(self.usb / "current_max", "2000000\n")
        self._write(self.usb / "input_current_limit", "2800000\n")

        self._write(self.xm / "real_type", "PD_PPS\n")
        self._write(self.xm / "pdo2", "0002d12c\n")
        self._write(self.xm / "pd_verifed", "0\n")
        self._write(self.xm / "fastchg_mode", "0\n")
        self._write(self.xm / "verify_process", "0\n")
        self._write(self.xm / "recover_fixed_pd_9v", "idle\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["SHENG_BYPASS_CHARGING_SYSFS_ROOT"] = str(self.sysfs)
        env["SHENG_BYPASS_CHARGING_XIAOMI_DIR"] = str(self.xm)
        env["SHENG_BYPASS_CHARGING_CONFIG"] = str(self.cfg)
        env["SHENG_BYPASS_CHARGING_PREFS"] = str(self.root / "prefs.json")
        env["SHENG_BYPASS_CHARGING_DENIAL_SETTINGS"] = str(self.root / "denial-settings.json")
        return subprocess.run(
            [sys.executable, str(CLI_PATH), *args],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_status_json_charging_and_active_bypass(self) -> None:
        res = self.run_cli("status", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["kernel_supported"])
        self.assertEqual(data["charge_behaviour"], "auto")
        self.assertEqual(data["charge_control_end_threshold"], 100)
        self.assertEqual(data["verdict"], "CHARGING")
        self.assertEqual(data["battery"]["current_ma"], 2500.0)
        self.assertEqual(data["usb"]["type"], "PD_PPS")

        # Simulate hardware bypass: inhibit-charge + 0 mA battery current
        self._write(self.bat / "charge_behaviour", "auto [inhibit-charge] inhibit-charge-awake\n")
        self._write(self.bat / "current_now", "0\n")
        self._write(self.bat / "status", "Not charging\n")
        res2 = self.run_cli("status", "--json")
        self.assertEqual(res2.returncode, 0)
        data2 = json.loads(res2.stdout)
        self.assertIn("ACTIVE", data2["verdict"])

        # Simulate supplementing: bypass active but heavy load draws 600 mA from battery
        self._write(self.bat / "current_now", "-600000\n")
        res3 = self.run_cli("status", "--json")
        self.assertIn("SUPPLEMENTING", json.loads(res3.stdout)["verdict"])

    def test_on_off_and_awake(self) -> None:
        res = self.run_cli("on")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge")

        res = self.run_cli("on", "--awake")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            (self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake"
        )

        res = self.run_cli("off")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "auto")

    def test_toggle(self) -> None:
        res = self.run_cli("toggle")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge")

        res = self.run_cli("toggle")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "auto")

        res = self.run_cli("toggle", "--awake")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            (self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake"
        )

    def test_limit_valid_and_invalid(self) -> None:
        res = self.run_cli("limit", "80")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "80")

        res = self.run_cli("limit", "off")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "100")

        for bad in ("0", "19", "101", "abc"):
            res = self.run_cli("limit", bad)
            self.assertNotEqual(res.returncode, 0, f"expected failure for limit {bad}")

    def test_run_restores_previous_mode_and_propagates_exit_code(self) -> None:
        beh = self.bat / "charge_behaviour"
        self._write(beh, "[auto] inhibit-charge inhibit-charge-awake\n")

        # Child reads charge_behaviour while running and exits with code 42
        py_snippet = (
            "from pathlib import Path; import sys; "
            f"val = Path({str(beh)!r}).read_text().strip(); "
            "assert val == 'inhibit-charge', val; "
            "sys.exit(42)"
        )
        res = self.run_cli("run", "--", sys.executable, "-c", py_snippet)
        self.assertEqual(res.returncode, 42, res.stderr)
        self.assertEqual(beh.read_text().strip(), "auto")

    def test_run_restores_on_sigterm(self) -> None:
        beh = self.bat / "charge_behaviour"
        self._write(beh, "auto inhibit-charge [inhibit-charge-awake]\n")

        env = os.environ.copy()
        env["SHENG_BYPASS_CHARGING_SYSFS_ROOT"] = str(self.sysfs)
        env["SHENG_BYPASS_CHARGING_CONFIG"] = str(self.cfg)
        env["SHENG_BYPASS_CHARGING_PREFS"] = str(self.root / "prefs.json")
        with subprocess.Popen(
            [sys.executable, str(CLI_PATH), "run", "--", sys.executable, "-c", "import time; time.sleep(30)"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            # Wait briefly until charge_behaviour switches to inhibit-charge
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if beh.read_text().strip() == "inhibit-charge":
                    break
                time.sleep(0.05)
            self.assertEqual(beh.read_text().strip(), "inhibit-charge")

            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=5)
        self.assertEqual(beh.read_text().strip(), "inhibit-charge-awake")

    def test_persist_and_apply_config(self) -> None:
        res = self.run_cli("persist", "--mode", "inhibit-charge-awake", "--limit", "80")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.cfg.exists())
        self.assertEqual(
            (self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake"
        )
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "80")

        # Reset sysfs, then verify apply-config restores both
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "100\n")

        res = self.run_cli("apply-config", "--wait", "1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            (self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake"
        )
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "80")

    def test_doctor_and_missing_kernel_patch(self) -> None:
        res = self.run_cli("doctor")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[OK  ] Bypass ABI", res.stdout)

        # Remove charge_behaviour to simulate unpatched kernel
        (self.bat / "charge_behaviour").unlink()
        self._write(self.bat / "charge_control_end_threshold", "0\n")

        res_doc = self.run_cli("doctor")
        self.assertEqual(res_doc.returncode, 1)
        self.assertIn("[FAIL] Bypass ABI", res_doc.stdout)

        res_st = self.run_cli("status", "--json")
        self.assertEqual(res_st.returncode, 0)
        self.assertEqual(json.loads(res_st.stdout)["verdict"], "KERNEL PATCH NOT LOADED")

        # apply-config --ignore-missing exits cleanly for systemd on unpatched kernels
        res_apply = self.run_cli("apply-config", "--ignore-missing")
        self.assertEqual(res_apply.returncode, 0)

    def test_stuck_5v_fixed_pd_detection_and_recover_pd(self) -> None:
        # Simulate CM840 dock stuck at 5V / 1.6A with 9V/3A PDO#2 at 100% SOC + limit 95
        self._write(self.bat / "capacity", "100\n")
        self._write(self.bat / "charge_control_end_threshold", "95\n")
        self._write(self.bat / "status", "Not charging\n")
        self._write(self.bat / "current_now", "-550000\n")
        self._write(self.usb / "usb_type", "Unknown SDP DCP CDP ACA C [PD] PD_DRP PD_PPS BrickID\n")
        self._write(self.usb / "voltage_now", "4615000\n")
        self._write(self.usb / "voltage_max", "5000000\n")
        self._write(self.usb / "current_max", "1600000\n")
        self._write(self.xm / "real_type", "PD\n")
        self._write(self.xm / "pdo2", "0002d12c\n")

        res = self.run_cli("status", "--json")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertTrue(data["pd"]["stuck_5v"])
        self.assertEqual(data["pd"]["pdo2_fixed_mv"], 9000)
        self.assertEqual(data["pd"]["pdo2_fixed_ma"], 3000)
        self.assertEqual(data["verdict_code"], "SUPPLEMENTING")
        self.assertIn("5V", data["verdict_label_zh"])

        res_txt = self.run_cli("status")
        self.assertEqual(res_txt.returncode, 0, res_txt.stderr)
        self.assertIn("PD warning", res_txt.stdout)

        # Trigger recover-pd and verify sysfs node was written with "1"
        res_rec = self.run_cli("recover-pd")
        self.assertEqual(res_rec.returncode, 0, res_rec.stderr)
        self.assertEqual((self.xm / "recover_fixed_pd_9v").read_text().strip(), "1")

        # Once negotiated to healthy 9V/2A (or PPS / pd_verifed=1), stuck_5v must be False
        self._write(self.usb / "voltage_max", "9000000\n")
        self._write(self.usb / "voltage_now", "8800000\n")
        self._write(self.usb / "current_max", "2000000\n")
        data_9v = json.loads(self.run_cli("status", "--json").stdout)
        self.assertFalse(data_9v["pd"]["stuck_5v"])
        self.assertIsNone(data_9v["pd"]["degraded_reason"])

        # Stale 9V voltage_max with VBUS collapsed < 6.0V must flag degraded recovery
        self._write(self.usb / "voltage_now", "4630000\n")
        data_sag = json.loads(self.run_cli("status", "--json").stdout)
        self.assertTrue(data_sag["pd"]["stuck_5v"])
        self.assertEqual(data_sag["pd"]["degraded_reason"], "vbus_collapsed")

        # Stale 9V voltage_max with bSinkPowerStandby=1 (1.5A < 2.0A PDO2) must flag degraded
        self._write(self.usb / "voltage_now", "8900000\n")
        self._write(self.usb / "current_max", "1500000\n")
        data_stby = json.loads(self.run_cli("status", "--json").stdout)
        self.assertTrue(data_stby["pd"]["stuck_5v"])
        self.assertEqual(data_stby["pd"]["degraded_reason"], "standby_1500ma")

        self._write(self.usb / "voltage_max", "5000000\n")
        self._write(self.xm / "real_type", "PD_PPS\n")
        self.assertFalse(json.loads(self.run_cli("status", "--json").stdout)["pd"]["stuck_5v"])

        self._write(self.xm / "real_type", "PD\n")
        self._write(self.xm / "pd_verifed", "1\n")
        self.assertFalse(json.loads(self.run_cli("status", "--json").stdout)["pd"]["stuck_5v"])

    def test_limit_hysteresis_hold_reports_limit_active(self) -> None:
        # LIMIT=95 holding in 5% hysteresis band at 93% with status=Not charging -> LIMIT_ACTIVE
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "95\n")
        self._write(self.bat / "capacity", "93\n")
        self._write(self.bat / "status", "Not charging\n")
        self._write(self.bat / "current_now", "0\n")
        data = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(data["verdict_code"], "LIMIT_ACTIVE")

        # While still actively charging at 93% toward 95%, status=Charging -> CHARGING
        self._write(self.bat / "status", "Charging\n")
        self._write(self.bat / "current_now", "1500000\n")
        data_chg = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(data_chg["verdict_code"], "CHARGING")

    def test_full_charge_auto_bypass_100_and_hysteresis(self) -> None:
        # 1. LIMIT=100 still in CV taper at 100% (bypass_active=0, +450 mA) -> CHARGING
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "100\n")
        self._write(self.bat / "capacity", "100\n")
        self._write(self.bat / "status", "Charging\n")
        self._write(self.bat / "current_now", "450000\n")
        self._write(self.xm / "bypass_active", "0\n")
        d1 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(d1["verdict_code"], "CHARGING")
        self.assertFalse(d1["hardware_bypass_active"])

        # 2. Once tapered to ~0 mA and kernel latches 0xdb=1 (status=Full, bypass_active=1) -> LIMIT_ACTIVE
        self._write(self.bat / "status", "Full\n")
        self._write(self.bat / "current_now", "0\n")
        self._write(self.xm / "bypass_active", "1\n")
        d2 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(d2["verdict_code"], "LIMIT_ACTIVE")
        self.assertTrue(d2["hardware_bypass_active"])
        self.assertIn("充满旁路", d2["verdict_label_zh"])

        # 3. Hysteresis hold band (97%, status=Not charging, bypass_active=1) -> stays LIMIT_ACTIVE
        self._write(self.bat / "capacity", "97\n")
        self._write(self.bat / "status", "Not charging\n")
        d3 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(d3["verdict_code"], "LIMIT_ACTIVE")
        self.assertTrue(d3["hardware_bypass_active"])

        # 4. Naturally full without hardware bypass (bypass_active=0) -> stays FULL (white dot)
        self._write(self.bat / "capacity", "100\n")
        self._write(self.bat / "status", "Full\n")
        self._write(self.xm / "bypass_active", "0\n")
        d4 = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual(d4["verdict_code"], "FULL")
        self.assertFalse(d4["hardware_bypass_active"])

    def test_auto_remember_across_reboot_and_temporary_flag(self) -> None:
        # User sets 95% charge cap and switches to awake bypass -> auto-saved to boot config
        res1 = self.run_cli("limit", "95")
        self.assertEqual(res1.returncode, 0, res1.stderr)
        self.assertTrue(self.cfg.exists())
        self.assertIn("LIMIT=95", self.cfg.read_text(encoding="utf-8"))

        res2 = self.run_cli("on", "--awake")
        self.assertEqual(res2.returncode, 0, res2.stderr)
        cfg_txt = self.cfg.read_text(encoding="utf-8")
        self.assertIn("MODE=inhibit-charge-awake", cfg_txt)
        self.assertIn("LIMIT=95", cfg_txt)

        # --temporary and `run` must NOT overwrite the remembered boot config
        res_tmp = self.run_cli("limit", "80", "--temporary")
        self.assertEqual(res_tmp.returncode, 0, res_tmp.stderr)
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "80")
        self.assertIn("LIMIT=95", self.cfg.read_text(encoding="utf-8"))

        res_run = self.run_cli("run", "--", sys.executable, "-c", "pass")
        self.assertEqual(res_run.returncode, 0, res_run.stderr)
        self.assertIn("MODE=inhibit-charge-awake", self.cfg.read_text(encoding="utf-8"))

        # Simulate reboot (sysfs resets to defaults auto / 100) -> apply-config restores 95% + awake
        self._write(self.bat / "charge_behaviour", "[auto] inhibit-charge inhibit-charge-awake\n")
        self._write(self.bat / "charge_control_end_threshold", "100\n")
        res_boot = self.run_cli("apply-config", "--wait", "1")
        self.assertEqual(res_boot.returncode, 0, res_boot.stderr)
        self.assertEqual((self.bat / "charge_control_end_threshold").read_text().strip(), "95")
        self.assertEqual((self.bat / "charge_behaviour").read_text().strip(), "inhibit-charge-awake")

    def test_denial_bypass_conflict_detection_readonly(self) -> None:
        denial_cfg = self.root / "denial-settings.json"
        original = json.dumps({"charging": {"bypass": True, "bypassForApps": False}}, indent=2) + "\n"
        self._write(denial_cfg, original)

        res_json = self.run_cli("status", "--json")
        self.assertEqual(res_json.returncode, 0, res_json.stderr)
        data = json.loads(res_json.stdout)
        self.assertTrue(data["denial_bypass"]["active"])
        self.assertEqual(data["denial_bypass"]["modes"], ["bypass"])

        res_txt = self.run_cli("status")
        self.assertEqual(res_txt.returncode, 0, res_txt.stderr)
        self.assertIn("Denial warn", res_txt.stdout)

        res_doc = self.run_cli("doctor")
        self.assertEqual(res_doc.returncode, 0, res_doc.stderr)
        self.assertIn("[WARN] Denial bypass", res_doc.stdout)
        # Strictly read-only: Denial settings file must never be altered
        self.assertEqual(denial_cfg.read_text(encoding="utf-8"), original)

        # Turning Denial bypass off clears conflict warning cleanly
        self._write(denial_cfg, json.dumps({"charging": {"bypass": False}}))
        res_doc_off = self.run_cli("doctor")
        self.assertEqual(res_doc_off.returncode, 0, res_doc_off.stderr)
        self.assertIn("[OK  ] Denial bypass", res_doc_off.stdout)


if __name__ == "__main__":
    unittest.main()
