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
        self.bat.mkdir(parents=True)
        self.usb.mkdir(parents=True)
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
        self._write(self.usb / "current_now", "1800000\n")
        self._write(self.usb / "input_current_limit", "2800000\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    @staticmethod
    def _write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["SHENG_BYPASS_CHARGING_SYSFS_ROOT"] = str(self.sysfs)
        env["SHENG_BYPASS_CHARGING_CONFIG"] = str(self.cfg)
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


if __name__ == "__main__":
    unittest.main()
