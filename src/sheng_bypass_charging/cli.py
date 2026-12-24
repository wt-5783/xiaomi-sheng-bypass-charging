"""CLI entry point for xiaomi-sheng-bypass-charging."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any

from .core import (
    BypassError,
    LIMIT_MAX,
    LIMIT_MIN,
    VALID_MODES,
    VERSION,
    collect_status,
    get_paths,
    get_xiaomi_dir,
    load_config,
    load_prefs,
    parse_bracketed_enum,
    parse_limit_arg,
    read_denial_bypass_state,
    read_int_optional,
    read_text_optional,
    recover_fixed_pd_9v,
    remember_charge_state,
    save_config,
    save_prefs,
    set_limit,
    set_mode,
    wait_for_sysfs,
)
from .watcher import detect_environments


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(code: str, text: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def format_opt(value: Any, suffix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value}{suffix}"


def cmd_status(args: argparse.Namespace) -> int:
    bat_dir, usb_dir, config_path = get_paths()
    data = collect_status(bat_dir, usb_dir, config_path)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    bat = data["battery"]
    usb = data["usb"]
    thr = data["charge_control_end_threshold"]
    if thr is None:
        thr_str = "n/a"
    elif thr == LIMIT_MAX:
        thr_str = "100% (full-charge bypass after 0 mA, 5% hysteresis)"
    elif thr == 0:
        thr_str = "0% (unpatched kernel)"
    else:
        thr_str = f"{thr}% (5% hysteresis)"

    vcode = data.get("verdict_code", "")
    vcolor = {
        "ACTIVE": "1;32",
        "LIMIT_ACTIVE": "1;32",
        "ARMED": "1;36",
        "SUPPLEMENTING": "1;33",
        "CHARGING": "1;33",
        "INHIBIT_MISMATCH": "1;31",
        "UNPATCHED": "1;31",
    }.get(vcode, "1;37")

    print(f"State      : {_c(vcolor, data['verdict'])}")
    print(f"Status (ZH): {data['verdict_label_zh']} — {data['verdict_detail_zh']}")
    print(f"Mode       : {format_opt(data['charge_behaviour'])}")
    print(f"Charge cap : {thr_str}")
    print(
        f"Battery    : {format_opt(bat['capacity_pct'], '%')} "
        f"({format_opt(bat['status'])}), "
        f"{format_opt(bat['current_ma'], ' mA')}, "
        f"{format_opt(bat['voltage_v'], ' V')}, "
        f"{format_opt(bat['power_w'], ' W')}, "
        f"{format_opt(bat['temp_c'], ' C')}"
    )
    usb_state = "online" if usb["online"] else ("offline" if usb["online"] is False else "n/a")
    contract_part = ""
    if usb.get("voltage_max_v") is not None:
        cmax = format_opt(usb.get("current_max_ma"), " mA")
        contract_part = f", PD contract {usb['voltage_max_v']} V / {cmax}"
    print(
        f"USB input  : {usb_state} ({format_opt(usb['type'])}), "
        f"{format_opt(usb['voltage_v'], ' V')}, "
        f"{format_opt(usb['current_ma'], ' mA')}, "
        f"{format_opt(usb['power_w'], ' W')} "
        f"(ICL {format_opt(usb['input_current_limit_ma'], ' mA')}{contract_part})"
    )
    pd_info = data.get("pd", {})
    if pd_info.get("stuck_5v"):
        reason = pd_info.get("degraded_reason")
        if reason == "vbus_collapsed":
            pd_msg = "Fixed PD VBUS collapsed < 6V despite 9V contract"
        elif reason == "standby_1500ma":
            pd_msg = "Fixed PD stuck at 9V/1.5A standby while PDO#2 supports >= 2A"
        else:
            pd_msg = "Fixed PD stuck at 5V/1.6A while PDO#2 supports 9V"
        print(
            f"PD warning : {_c('1;33', pd_msg)} "
            "(run `sheng-bypass-charging recover-pd`)"
        )
    cfg = data["config"]
    if cfg.get("exists") and "error" not in cfg:
        print(f"Boot config: MODE={cfg['mode']} LIMIT={cfg['limit']} ({cfg['path']})")
    elif cfg.get("error"):
        print(f"Boot config: ERROR ({cfg['error']})")
    else:
        print(f"Boot config: none ({cfg['path']} not found)")

    prefs = load_prefs()
    auto_str = (
        f"enabled ({prefs['auto_android_scope']} -> {prefs['auto_android_mode']})"
        if prefs.get("auto_android_enabled")
        else "disabled"
    )
    print(f"Auto-bypass: {auto_str}")
    denial_bypass = data.get("denial_bypass", {})
    if denial_bypass.get("active"):
        modes = ", ".join(denial_bypass.get("modes") or ["bypass"])
        print(
            f"Denial warn: {_c('1;33', f'Denial built-in bypass charging is ON ({modes})')} "
            "(turn it off in Denial Settings -> Power -> Battery and charging to avoid conflicts)"
        )
    return 0


def cmd_on(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    mode = "inhibit-charge-awake" if args.awake else "inhibit-charge"
    set_mode(bat_dir, mode, allow_pkexec=bool(getattr(args, "pkexec", False)))
    if not getattr(args, "temporary", False):
        remember_charge_state(bat_dir, config_path, mode=mode)
    print(f"Bypass enabled: charge_behaviour={mode}")
    return 0


def cmd_off(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    set_mode(bat_dir, "auto", allow_pkexec=bool(getattr(args, "pkexec", False)))
    if not getattr(args, "temporary", False):
        remember_charge_state(bat_dir, config_path, mode="auto")
    print("Bypass disabled: charge_behaviour=auto")
    return 0


def cmd_toggle(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    beh_path = bat_dir / "charge_behaviour"
    if not beh_path.exists():
        raise BypassError(
            f"sysfs node not found: {beh_path} (patched qcom_battmgr not loaded)."
        )
    current, _ = parse_bracketed_enum(read_text_optional(beh_path))
    if current == "auto" or current is None:
        target = "inhibit-charge-awake" if args.awake else "inhibit-charge"
    else:
        target = "auto"
    set_mode(bat_dir, target, allow_pkexec=bool(getattr(args, "pkexec", False)))
    if not getattr(args, "temporary", False):
        remember_charge_state(bat_dir, config_path, mode=target)
    print(f"charge_behaviour={target}")
    return 0


def cmd_limit(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    limit = parse_limit_arg(args.percent)
    set_limit(bat_dir, limit, allow_pkexec=bool(getattr(args, "pkexec", False)))
    if not getattr(args, "temporary", False):
        remember_charge_state(bat_dir, config_path, limit=limit)
    if limit == LIMIT_MAX:
        print("Charge cap set to 100% (full-charge hardware bypass after 0 mA, resume below 95%)")
    else:
        print(f"Charge limit set to {limit}% (bypass above {limit}%, resume below {limit - 5}%)")
    return 0


def cmd_recover_pd(args: argparse.Namespace) -> int:
    bat_dir, usb_dir, _ = get_paths()
    state = recover_fixed_pd_9v(bat_dir, allow_pkexec=bool(getattr(args, "pkexec", False)))
    vmax_uv = read_int_optional(usb_dir / "voltage_max")
    cmax_ua = read_int_optional(usb_dir / "current_max")
    vmax_str = f"{vmax_uv / 1_000_000.0:.1f} V" if vmax_uv is not None else "n/a"
    cmax_str = f"{cmax_ua / 1000.0:.0f} mA" if cmax_ua is not None else "n/a"
    if state == "already_9v":
        print(f"Fixed PD already negotiated at {vmax_str} / {cmax_str} (no recovery needed).")
    else:
        print(f"Fixed PD 9V recovery complete ({state}): contract={vmax_str} / {cmax_str}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise BypassError(
            "no command specified. Usage: sheng-bypass-charging run [--awake] -- <command...>"
        )

    bat_dir, _, _ = get_paths()
    beh_path = bat_dir / "charge_behaviour"
    if not beh_path.exists():
        raise BypassError(
            f"sysfs node not found: {beh_path} (patched qcom_battmgr not loaded)."
        )
    prev_mode, _ = parse_bracketed_enum(read_text_optional(beh_path))
    if prev_mode not in VALID_MODES:
        prev_mode = "auto"

    target = "inhibit-charge-awake" if args.awake else "inhibit-charge"
    set_mode(bat_dir, target)

    proc: subprocess.Popen[bytes] | None = None
    received_sig: int | None = None

    def _forward_signal(signum: int, _frame: Any) -> None:
        nonlocal received_sig
        received_sig = signum
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signum)
            except OSError:
                pass

    old_sigint = signal.signal(signal.SIGINT, _forward_signal)
    old_sigterm = signal.signal(signal.SIGTERM, _forward_signal)
    rc = 1
    try:
        proc = subprocess.Popen(cmd)
        rc = proc.wait()
    except FileNotFoundError as exc:
        raise BypassError(f"command not found: {cmd[0]}") from exc
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        try:
            set_mode(bat_dir, prev_mode)
        except BypassError as restore_err:
            print(
                f"sheng-bypass-charging: warning: failed to restore mode {prev_mode}: {restore_err}",
                file=sys.stderr,
            )

    if rc < 0:
        return 128 + (-rc)
    if received_sig is not None and rc == 0:
        return 128 + received_sig
    return rc


def cmd_persist(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    cfg = load_config(config_path) if config_path.exists() else {"mode": "auto", "limit": LIMIT_MAX}

    if args.mode is None and args.limit is None:
        raise BypassError("specify at least one of --mode or --limit.")

    mode = args.mode if args.mode is not None else cfg["mode"]
    limit = parse_limit_arg(args.limit) if args.limit is not None else cfg["limit"]
    allow_pkexec = bool(getattr(args, "pkexec", False))

    save_config(config_path, mode, limit, allow_pkexec=allow_pkexec)
    try:
        save_prefs({"saved_mode": mode, "saved_limit": limit})
    except OSError:
        pass
    print(f"Saved {config_path}: MODE={mode} LIMIT={limit}")

    if not args.no_apply and (bat_dir / "charge_behaviour").exists():
        set_limit(bat_dir, limit, allow_pkexec=allow_pkexec)
        set_mode(bat_dir, mode, allow_pkexec=allow_pkexec)
        print(f"Applied immediately: mode={mode}, limit={limit}")
    return 0


def cmd_apply_config(args: argparse.Namespace) -> int:
    bat_dir, _, config_path = get_paths()
    cfg = load_config(config_path)

    beh_path = bat_dir / "charge_behaviour"
    if args.wait > 0:
        wait_for_sysfs(beh_path, args.wait)

    if not beh_path.exists():
        if args.ignore_missing:
            print(
                f"sheng-bypass-charging: {beh_path} not present; skipping boot config apply.",
                file=sys.stderr,
            )
            return 0
        raise BypassError(
            f"{beh_path} not found after waiting {args.wait}s "
            "(patched qcom_battmgr module not loaded)."
        )

    set_limit(bat_dir, cfg["limit"])
    set_mode(bat_dir, cfg["mode"])
    print(f"Applied config from {config_path}: MODE={cfg['mode']} LIMIT={cfg['limit']}")
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    bat_dir, usb_dir, config_path = get_paths()
    ok = True

    def report(level: str, title: str, detail: str) -> None:
        tag = f"[{level:4s}]"
        if _use_color():
            color = {"OK": "1;32", "WARN": "1;33", "FAIL": "1;31", "INFO": "1;36"}.get(level, "")
            if color:
                tag = _c(color, tag)
        print(f"{tag} {title}: {detail}")

    dt_compat = read_text_optional(Path("/proc/device-tree/compatible"))
    if dt_compat:
        compat_list = [c for c in dt_compat.split("\x00") if c]
        if any("xiaomi,sheng" in c for c in compat_list):
            report("OK", "Device", ", ".join(compat_list[:3]))
        else:
            report("WARN", "Device", f"unexpected compatible: {', '.join(compat_list[:3])}")
    else:
        report("INFO", "Device", "/proc/device-tree/compatible not available")

    if bat_dir.exists():
        report("OK", "Battery sysfs", str(bat_dir))
    else:
        ok = False
        report("FAIL", "Battery sysfs", f"{bat_dir} not found (is qcom_battmgr loaded?)")

    if usb_dir.exists():
        report("OK", "USB sysfs", str(usb_dir))
    else:
        report("WARN", "USB sysfs", f"{usb_dir} not found")

    beh_path = bat_dir / "charge_behaviour"
    thr_path = bat_dir / "charge_control_end_threshold"

    if beh_path.exists():
        active, avail = parse_bracketed_enum(read_text_optional(beh_path))
        if "inhibit-charge" in avail:
            report("OK", "Bypass ABI", f"active={active}, available={' '.join(avail)}")
        else:
            ok = False
            report("FAIL", "Bypass ABI", f"inhibit-charge missing (available: {avail})")
    else:
        ok = False
        report(
            "FAIL",
            "Bypass ABI",
            f"{beh_path} missing -> install patched qcom_battmgr.ko or updated kernel",
        )

    if thr_path.exists():
        thr_val = read_int_optional(thr_path)
        if thr_val is not None and thr_val >= LIMIT_MIN:
            report("OK", "Charge limit ABI", f"charge_control_end_threshold={thr_val}")
        else:
            report(
                "WARN",
                "Charge limit ABI",
                f"charge_control_end_threshold={thr_val} (unpatched kernel reports 0)",
            )
    else:
        report("WARN", "Charge limit ABI", f"{thr_path} not found")

    for label, node in (("charge_behaviour", beh_path), ("charge_control_end_threshold", thr_path)):
        if not node.exists():
            continue
        if os.access(node, os.W_OK):
            report("OK", f"Write access ({label})", "writable by current user")
        else:
            report(
                "WARN",
                f"Write access ({label})",
                "not writable without sudo/pkexec (install udev rule 90-xiaomi-sheng-bypass-charging.rules)",
            )

    recover_node = get_xiaomi_dir(bat_dir) / "recover_fixed_pd_9v"
    if recover_node.exists():
        rstate = read_text_optional(recover_node) or "unknown"
        access_str = "writable" if os.access(recover_node, os.W_OK) else "root-only"
        report("OK", "Fixed-PD 9V recovery ABI", f"state={rstate} ({access_str})")
    else:
        report(
            "INFO",
            "Fixed-PD 9V recovery ABI",
            "not present (install kernel patch 0002 to auto-recover stuck 5V Fixed PD docks)",
        )

    if config_path.exists():
        try:
            cfg = load_config(config_path)
            report("OK", "Config", f"{config_path} (MODE={cfg['mode']} LIMIT={cfg['limit']})")
        except BypassError as exc:
            ok = False
            report("FAIL", "Config", str(exc))
    else:
        report("INFO", "Config", f"{config_path} not present (defaults: MODE=auto LIMIT=100)")

    env_info = detect_environments()
    report(
        "INFO",
        "Desktop",
        f"{env_info['desktop']} (Wayland={'yes' if env_info['wayland_available'] else 'no'})",
    )
    denial_bypass = read_denial_bypass_state()
    if denial_bypass.get("active"):
        modes = ", ".join(denial_bypass.get("modes") or ["bypass"])
        report(
            "WARN",
            "Denial bypass",
            f"built-in bypass is enabled ({modes}); turn it off in Denial Settings -> Power -> "
            "Battery and charging when using sheng-bypass-charging as primary",
        )
    elif denial_bypass.get("present") or env_info["is_denial"]:
        report("OK", "Denial bypass", "built-in bypass is off (no conflict)")
    android_parts = []
    if env_info["droidloom_installed"]:
        android_parts.append(f"Droidloom ({'running' if env_info['droidloom_running'] else 'stopped'})")
    if env_info["waydroid_installed"]:
        android_parts.append(f"Waydroid ({'running' if env_info['waydroid_running'] else 'stopped'})")
    report("INFO", "Android runtime", ", ".join(android_parts) if android_parts else "none detected")

    pd_boost = Path("/etc/systemd/system/multi-user.target.wants/sheng-fixed-pd-boost.service")
    if pd_boost.exists():
        report(
            "INFO",
            "PD boost",
            "sheng-fixed-pd-boost.service enabled (compatible: lifts USB ICL without touching FCC)",
        )

    return 0 if ok else 1


def cmd_gui(_args: argparse.Namespace) -> int:
    from .gui import main as gui_main

    return gui_main([])


def cmd_tray(_args: argparse.Namespace) -> int:
    from .tray import main as tray_main

    return tray_main([])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sheng-bypass-charging",
        description="Hardware bypass charging & charge-limit toolkit for Xiaomi Pad 6S Pro 12.4 (sheng).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_status = sub.add_parser("status", help="Show current bypass state, charge cap, and power telemetry.")
    p_status.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    p_status.set_defaults(func=cmd_status)

    p_on = sub.add_parser("on", help="Enable hardware bypass charging (0 mA battery).")
    p_on.add_argument(
        "--awake",
        action="store_true",
        help="Use inhibit-charge-awake (bypass while awake, allow charging during suspend).",
    )
    p_on.add_argument("--temporary", action="store_true", help="Do not save this change across reboots.")
    p_on.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if sysfs is not writable.")
    p_on.set_defaults(func=cmd_on)

    p_off = sub.add_parser("off", help="Disable bypass charging and return to normal charging (auto).")
    p_off.add_argument("--temporary", action="store_true", help="Do not save this change across reboots.")
    p_off.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if sysfs is not writable.")
    p_off.set_defaults(func=cmd_off)

    p_toggle = sub.add_parser("toggle", help="Toggle between bypass and auto mode.")
    p_toggle.add_argument(
        "--awake",
        action="store_true",
        help="When enabling, use inhibit-charge-awake instead of inhibit-charge.",
    )
    p_toggle.add_argument("--temporary", action="store_true", help="Do not save this change across reboots.")
    p_toggle.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if sysfs is not writable.")
    p_toggle.set_defaults(func=cmd_toggle)

    p_limit = sub.add_parser(
        "limit",
        help="Set SOC charge cap (20..99, 5%% hysteresis) or 100/'off' for full-charge auto-bypass.",
    )
    p_limit.add_argument("percent", help="Target percentage (20..100) or 'off'.")
    p_limit.add_argument("--temporary", action="store_true", help="Do not save this change across reboots.")
    p_limit.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if sysfs is not writable.")
    p_limit.set_defaults(func=cmd_limit)

    p_rec = sub.add_parser(
        "recover-pd",
        help="Soft-recover Fixed PD stuck at 5V/1.6A back to 9V/2A without unplugging USB/DP.",
    )
    p_rec.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if sysfs is not writable.")
    p_rec.set_defaults(func=cmd_recover_pd)

    p_run = sub.add_parser(
        "run",
        help="Enable bypass while running a command (e.g. Steam game), then restore previous mode.",
    )
    p_run.add_argument(
        "--awake",
        action="store_true",
        help="Use inhibit-charge-awake during command execution.",
    )
    p_run.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="Command to execute (separate with `--`).",
    )
    p_run.set_defaults(func=cmd_run)

    p_persist = sub.add_parser(
        "persist",
        help="Save boot-time default MODE/LIMIT to /etc/xiaomi-sheng-bypass-charging.conf.",
    )
    p_persist.add_argument("--mode", choices=VALID_MODES, help="Default charge_behaviour mode.")
    p_persist.add_argument("--limit", help="Default charge cap (20..100 or 'off').")
    p_persist.add_argument(
        "--no-apply",
        action="store_true",
        help="Only write config file; do not apply to sysfs right now.",
    )
    p_persist.add_argument("--pkexec", action="store_true", help="Prompt via pkexec if root is required.")
    p_persist.set_defaults(func=cmd_persist)

    p_apply = sub.add_parser(
        "apply-config",
        help="Apply /etc/xiaomi-sheng-bypass-charging.conf (used by xiaomi-sheng-bypass-charging.service).",
    )
    p_apply.add_argument(
        "--wait",
        type=float,
        default=0.0,
        help="Wait up to N seconds for qcom-battmgr-bat sysfs to become ready.",
    )
    p_apply.add_argument(
        "--ignore-missing",
        action="store_true",
        help="Exit 0 instead of failing if the patched kernel sysfs node is absent.",
    )
    p_apply.set_defaults(func=cmd_apply_config)

    p_doctor = sub.add_parser("doctor", help="Check kernel patch, sysfs ABI, permissions, and desktop/Android env.")
    p_doctor.set_defaults(func=cmd_doctor)

    p_gui = sub.add_parser("gui", help="Launch the GTK4 / Libadwaita graphical control center.")
    p_gui.set_defaults(func=cmd_gui)

    p_tray = sub.add_parser("tray", help="Run the Denial/Wayland top-bar tray & Android auto-bypass daemon.")
    p_tray.set_defaults(func=cmd_tray)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BypassError as exc:
        print(f"sheng-bypass-charging: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
