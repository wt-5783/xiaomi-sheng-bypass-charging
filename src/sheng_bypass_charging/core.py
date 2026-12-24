"""Core sysfs control, telemetry, config, Polkit/pkexec elevation, and Denial theme reading."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

from . import __version__

VERSION = __version__

VALID_MODES = ("auto", "inhibit-charge", "inhibit-charge-awake")
LIMIT_MIN = 20
LIMIT_MAX = 100

DEFAULT_SYSFS_ROOT = "/sys/class/power_supply"
DEFAULT_CONFIG_PATH = "/etc/xiaomi-sheng-bypass-charging.conf"
DEFAULT_BAT_NAME = "qcom-battmgr-bat"
DEFAULT_USB_NAME = "qcom-battmgr-usb"
DEFAULT_PREFS_PATH = Path.home() / ".config" / "xiaomi-sheng-bypass-charging" / "prefs.json"
DENIAL_SETTINGS_PATH = Path.home() / ".config" / "denial" / "settings.json"


def get_denial_settings_candidates() -> list[Path]:
    """Return Denial settings paths to inspect read-only (runtime effective doc first)."""
    override = os.environ.get("SHENG_BYPASS_CHARGING_DENIAL_SETTINGS")
    if override is not None:
        return [Path(override)] if override.strip() else []
    candidates: list[Path] = []
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        candidates.append(Path(xdg_runtime) / "denial" / "settings.json")
    candidates.append(DENIAL_SETTINGS_PATH)
    return candidates


def read_denial_bypass_state(settings_path: Path | None = None) -> dict[str, Any]:
    """Read-only check for whether Denial's built-in bypass charging is enabled.

    Never modifies Denial's configuration; only inspects effective/user JSON so
    CLI/doctor/GUI can warn about potential write conflicts on `charge_behaviour`.
    """
    state: dict[str, Any] = {
        "present": False,
        "bypass": False,
        "bypass_for_apps": False,
        "active": False,
        "modes": [],
        "source": None,
    }
    candidates = [settings_path] if settings_path is not None else get_denial_settings_candidates()
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        state["present"] = True
        state["source"] = str(path)
        charging = raw.get("charging")
        if isinstance(charging, dict):
            bypass = bool(charging.get("bypass", False))
            for_apps = bool(charging.get("bypassForApps", False))
            modes: list[str] = []
            if bypass:
                modes.append("bypass")
            if for_apps:
                modes.append("bypassForApps")
            state["bypass"] = bypass
            state["bypass_for_apps"] = for_apps
            state["active"] = bypass or for_apps
            state["modes"] = modes
        return state
    return state

DEFAULT_PREFS: dict[str, Any] = {
    "auto_android_enabled": False,
    "auto_android_mode": "inhibit-charge",
    "auto_android_scope": "all_android",  # "all_android" | "selected"
    "auto_apps": [],
    "only_when_usb_online": True,
    "notify_on_switch": True,
    "preferred_bypass_mode": "inhibit-charge",
    "remember_state": True,
    "saved_mode": "",
    "saved_limit": 0,
}


class BypassError(Exception):
    """User-facing operational error."""


def get_paths() -> tuple[Path, Path, Path]:
    sysfs_root = Path(os.environ.get("SHENG_BYPASS_CHARGING_SYSFS_ROOT", DEFAULT_SYSFS_ROOT))
    bat_name = os.environ.get("SHENG_BYPASS_CHARGING_BAT_NAME", DEFAULT_BAT_NAME)
    usb_name = os.environ.get("SHENG_BYPASS_CHARGING_USB_NAME", DEFAULT_USB_NAME)
    config_path = Path(os.environ.get("SHENG_BYPASS_CHARGING_CONFIG", DEFAULT_CONFIG_PATH))
    return sysfs_root / bat_name, sysfs_root / usb_name, config_path


def get_xiaomi_dir(bat_dir: Path) -> Path:
    override = os.environ.get("SHENG_BYPASS_CHARGING_XIAOMI_DIR")
    if override:
        return Path(override)
    return bat_dir / "device" / "xiaomi"


def decode_fixed_pdo(pdo_hex: str | None) -> dict[str, int] | None:
    """Decode a USB-PD Fixed Supply Source PDO (8 hex digits) to voltage_mv and current_ma."""
    if not pdo_hex:
        return None
    raw = pdo_hex.strip()
    if raw.lower().startswith("0x"):
        raw = raw[2:]
    try:
        val = int(raw, 16)
    except ValueError:
        return None
    if val <= 0 or ((val >> 30) & 0x3) != 0:
        return None
    voltage_mv = ((val >> 10) & 0x3FF) * 50
    current_ma = (val & 0x3FF) * 10
    if voltage_mv <= 0:
        return None
    return {"voltage_mv": voltage_mv, "current_ma": current_ma}


def is_fixed_9v_pdo(pdo_hex: str | None) -> bool:
    info = decode_fixed_pdo(pdo_hex)
    return info is not None and info["voltage_mv"] == 9000


def get_prefs_path() -> Path:
    override = os.environ.get("SHENG_BYPASS_CHARGING_PREFS")
    if override:
        return Path(override)
    return DEFAULT_PREFS_PATH


def read_text_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def read_int_optional(path: Path) -> int | None:
    raw = read_text_optional(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def parse_bracketed_enum(raw: str | None) -> tuple[str | None, list[str]]:
    if not raw:
        return None, []
    tokens = raw.split()
    active: str | None = None
    available: list[str] = []
    for tok in tokens:
        if tok.startswith("[") and tok.endswith("]") and len(tok) > 2:
            name = tok[1:-1]
            active = name
            available.append(name)
        else:
            available.append(tok)
    if active is None and len(available) == 1:
        active = available[0]
    return active, available


def parse_limit_arg(raw: str) -> int:
    low = str(raw).strip().lower()
    if low in ("off", "none", "disable", "disabled", "full"):
        return LIMIT_MAX
    try:
        val = int(low)
    except ValueError as exc:
        raise BypassError(
            f"invalid limit {raw!r}: expected an integer {LIMIT_MIN}..{LIMIT_MAX} or 'off'."
        ) from exc
    if val < LIMIT_MIN or val > LIMIT_MAX:
        raise BypassError(
            f"limit {val} out of range: expected {LIMIT_MIN}..{LIMIT_MAX} (or 'off' for 100)."
        )
    return val


def write_sysfs(path: Path, value: str) -> None:
    if not path.exists():
        raise BypassError(
            f"sysfs node not found: {path}\n"
            "The patched qcom_battmgr module does not appear to be loaded.\n"
            "Run `sheng-bypass-charging doctor` for diagnostics."
        )
    try:
        path.write_text(f"{value}\n", encoding="utf-8")
    except PermissionError as exc:
        raise BypassError(
            f"permission denied writing {path}.\n"
            "Either re-run with `--pkexec` / `sudo`, or install the udev rule "
            "`90-xiaomi-sheng-bypass-charging.rules` and ensure your user is in "
            "the `wheel`, `sudo`, or `plugdev` group."
        ) from exc
    except OSError as exc:
        if exc.errno == errno.EAGAIN:
            raise BypassError(
                f"{path} returned EAGAIN (ADSP battery service not ready yet)."
            ) from exc
        if exc.errno == errno.EINVAL:
            raise BypassError(f"kernel rejected value {value!r} for {path}.") from exc
        raise BypassError(f"failed writing {value!r} to {path}: {exc}") from exc


def find_cli_executable() -> str:
    installed = Path("/usr/bin/sheng-bypass-charging")
    if installed.is_file() and os.access(installed, os.X_OK):
        return str(installed)
    found = shutil.which("sheng-bypass-charging")
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[2] / "bin" / "sheng-bypass-charging"
    if repo_bin.is_file():
        return str(repo_bin)
    return "sheng-bypass-charging"


def run_pkexec_cli(args: list[str]) -> None:
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise BypassError("pkexec not found; please run with sudo instead.")
    cli = find_cli_executable()
    proc = subprocess.run([pkexec, cli, *args], text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        if proc.returncode in (126, 127):
            raise BypassError("授权已取消或 pkexec 执行失败。")
        msg = (proc.stderr or proc.stdout).strip() or f"pkexec exited with code {proc.returncode}"
        raise BypassError(msg)


def set_mode(bat_dir: Path, mode: str, *, allow_pkexec: bool = False) -> None:
    if mode not in VALID_MODES:
        raise BypassError(f"unsupported mode {mode!r}")
    node = bat_dir / "charge_behaviour"
    try:
        write_sysfs(node, mode)
    except BypassError:
        if not allow_pkexec or not node.exists() or os.access(node, os.W_OK):
            raise
        if mode == "auto":
            run_pkexec_cli(["off"])
        elif mode == "inhibit-charge-awake":
            run_pkexec_cli(["on", "--awake"])
        else:
            run_pkexec_cli(["on"])


def set_limit(bat_dir: Path, limit: int, *, allow_pkexec: bool = False) -> None:
    if limit < LIMIT_MIN or limit > LIMIT_MAX:
        raise BypassError(f"limit {limit} out of range ({LIMIT_MIN}..{LIMIT_MAX})")
    node = bat_dir / "charge_control_end_threshold"
    try:
        write_sysfs(node, str(limit))
    except BypassError:
        if not allow_pkexec or not node.exists() or os.access(node, os.W_OK):
            raise
        run_pkexec_cli(["limit", str(limit)])


def recover_fixed_pd_9v(bat_dir: Path, *, allow_pkexec: bool = False) -> str:
    """Trigger in-kernel RAM-only Fixed-PD 5V -> 9V contract renegotiation."""
    node = get_xiaomi_dir(bat_dir) / "recover_fixed_pd_9v"
    if not node.exists():
        raise BypassError(
            f"sysfs node not found: {node}\n"
            "当前加载的 qcom_battmgr 模块不包含 Fixed-PD 9V 恢复补丁（0002），请先编译并安装最新模块。"
        )
    try:
        node.write_text("1\n", encoding="utf-8")
    except PermissionError as exc:
        if allow_pkexec:
            run_pkexec_cli(["recover-pd"])
            return read_text_optional(node) or "recovered"
        raise BypassError(
            f"permission denied writing {node}.\n"
            "请加 `--pkexec` / `sudo`，或更新并重载 udev 规则 `90-xiaomi-sheng-bypass-charging.rules`。"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.EOPNOTSUPP:
            raise BypassError(
                "当前电源并非卡在 5V 的 9V Fixed PD 扩展坞/充电器，无需重协商。"
            ) from exc
        if exc.errno == errno.EBUSY:
            raise BypassError(
                "小米 PD 握手认证进行中（verify_process=1），请等待 3 秒后重试。"
            ) from exc
        if exc.errno == errno.ETIMEDOUT:
            raise BypassError(
                "已向 ADSP 下发 9V PD 重协商，但合约仍停留在 5V（请检查线材或扩展坞 PD 供电口）。"
            ) from exc
        if exc.errno == errno.EAGAIN:
            raise BypassError("ADSP 电池管理服务暂未就绪，请稍后重试。") from exc
        raise BypassError(f"触发 9V PD 恢复失败 ({node}): {exc}") from exc
    return read_text_optional(node) or "recovered"


def load_config(config_path: Path) -> dict[str, Any]:
    cfg: dict[str, Any] = {"mode": "auto", "limit": LIMIT_MAX, "exists": False}
    if not config_path.exists():
        return cfg
    cfg["exists"] = True
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BypassError(f"failed reading config {config_path}: {exc}") from exc

    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise BypassError(f"{config_path}:{lineno}: malformed line {raw_line!r}")
        key, val = (part.strip() for part in line.split("=", 1))
        val = val.strip("\"'")
        key_up = key.upper()
        if key_up == "MODE":
            if val not in VALID_MODES:
                raise BypassError(
                    f"{config_path}:{lineno}: invalid MODE={val!r} "
                    f"(expected one of {', '.join(VALID_MODES)})"
                )
            cfg["mode"] = val
        elif key_up == "LIMIT":
            cfg["limit"] = parse_limit_arg(val)
    return cfg


def save_config(config_path: Path, mode: str, limit: int, *, allow_pkexec: bool = False) -> None:
    content = (
        "# Configuration for xiaomi-sheng-bypass-charging (Xiaomi Pad 6S Pro 12.4 / sheng)\n"
        "# Applied at boot by xiaomi-sheng-bypass-charging.service "
        "(or manually via `sheng-bypass-charging apply-config`).\n"
        "#\n"
        "# MODE: auto | inhibit-charge | inhibit-charge-awake\n"
        f"MODE={mode}\n"
        "#\n"
        "# LIMIT: 20..99 (bypass at LIMIT%, 5% hysteresis) | 100 (full-charge bypass after 0 mA, 5% hysteresis)\n"
        f"LIMIT={limit}\n"
    )
    try:
        if not config_path.parent.exists():
            config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(content, encoding="utf-8")
    except PermissionError as exc:
        if allow_pkexec and str(config_path) == DEFAULT_CONFIG_PATH:
            run_pkexec_cli(["persist", "--mode", mode, "--limit", str(limit), "--no-apply"])
            return
        raise BypassError(
            f"permission denied writing {config_path}. Use `--pkexec` or `sudo`."
        ) from exc
    except OSError as exc:
        raise BypassError(f"failed writing {config_path}: {exc}") from exc


def load_prefs(prefs_path: Path | None = None) -> dict[str, Any]:
    path = prefs_path or get_prefs_path()
    prefs = dict(DEFAULT_PREFS)
    prefs["auto_apps"] = list(DEFAULT_PREFS["auto_apps"])
    if not path.exists():
        return prefs
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key, default_val in DEFAULT_PREFS.items():
                if key in raw and isinstance(raw[key], type(default_val)):
                    prefs[key] = raw[key]
            if prefs["auto_android_mode"] not in ("inhibit-charge", "inhibit-charge-awake"):
                prefs["auto_android_mode"] = "inhibit-charge"
            if prefs["preferred_bypass_mode"] not in ("inhibit-charge", "inhibit-charge-awake"):
                prefs["preferred_bypass_mode"] = "inhibit-charge"
            if prefs["auto_android_scope"] not in ("all_android", "selected"):
                prefs["auto_android_scope"] = "all_android"
            if prefs["saved_mode"] not in ("", *VALID_MODES):
                prefs["saved_mode"] = ""
            if not (prefs["saved_limit"] == 0 or LIMIT_MIN <= prefs["saved_limit"] <= LIMIT_MAX):
                prefs["saved_limit"] = 0
            prefs["auto_apps"] = [str(x) for x in prefs.get("auto_apps", []) if str(x).strip()]
    except (OSError, json.JSONDecodeError):
        pass
    return prefs


def save_prefs(prefs: dict[str, Any], prefs_path: Path | None = None) -> None:
    path = prefs_path or get_prefs_path()
    merged = load_prefs(path)
    merged.update(prefs)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def remember_charge_state(
    bat_dir: Path,
    config_path: Path,
    *,
    mode: str | None = None,
    limit: int | None = None,
    prefs_path: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Persist user-chosen mode/limit so reboots automatically restore them.

    Writes user prefs first, then silently updates `/etc/xiaomi-sheng-bypass-charging.conf`
    (group-writable 0664 root:<group> without prompting pkexec). If the system config is
    read-only, user prefs remain as a login-time fallback for the tray daemon.
    """
    prefs = load_prefs(prefs_path)
    if not force and not prefs.get("remember_state", True):
        return {"saved_config": False, "saved_prefs": False, "skipped": True}

    try:
        existing_cfg = load_config(config_path)
    except BypassError:
        existing_cfg = {"mode": "auto", "limit": LIMIT_MAX, "exists": False}

    final_mode = mode
    if final_mode not in VALID_MODES:
        live_mode, _ = parse_bracketed_enum(read_text_optional(bat_dir / "charge_behaviour"))
        if live_mode in VALID_MODES:
            final_mode = live_mode
        elif existing_cfg.get("mode") in VALID_MODES:
            final_mode = str(existing_cfg["mode"])
        else:
            final_mode = "auto"

    final_limit = limit
    if not (isinstance(final_limit, int) and LIMIT_MIN <= final_limit <= LIMIT_MAX):
        live_thr = read_int_optional(bat_dir / "charge_control_end_threshold")
        if isinstance(live_thr, int) and LIMIT_MIN <= live_thr <= LIMIT_MAX:
            final_limit = live_thr
        elif isinstance(existing_cfg.get("limit"), int) and LIMIT_MIN <= existing_cfg["limit"] <= LIMIT_MAX:
            final_limit = int(existing_cfg["limit"])
        else:
            final_limit = LIMIT_MAX

    pref_updates: dict[str, Any] = {
        "saved_mode": final_mode,
        "saved_limit": final_limit,
    }
    if final_mode in ("inhibit-charge", "inhibit-charge-awake"):
        pref_updates["preferred_bypass_mode"] = final_mode

    saved_prefs = False
    try:
        save_prefs(pref_updates, prefs_path)
        saved_prefs = True
    except OSError:
        saved_prefs = False

    saved_config = False
    try:
        save_config(config_path, final_mode, final_limit, allow_pkexec=False)
        saved_config = True
    except BypassError:
        saved_config = False

    return {
        "mode": final_mode,
        "limit": final_limit,
        "saved_config": saved_config,
        "saved_prefs": saved_prefs,
        "skipped": False,
    }


def restore_remembered_state_if_needed(
    bat_dir: Path,
    config_path: Path,
    *,
    prefs_path: Path | None = None,
    denial_settings_path: Path | None = None,
) -> bool:
    """Login-time restore for remembered mode/limit without fighting Denial.

    Handles two cases cleanly:
      1. Read-only `/etc/xiaomi-sheng-bypass-charging.conf` fallback (user prefs
         strictly newer than system config).
      2. Compositors such as Denial 0.7.6+ whose `charge_hold` resets
         `charge_behaviour` to `auto` on session startup even when Denial's own
         bypass switches are off, overwriting a boot-applied `inhibit-charge` or
         `inhibit-charge-awake` mode.

    If Denial's own built-in bypass (`charging.bypass` / `charging.bypassForApps`)
    is explicitly enabled, this function yields without modifying sysfs.
    """
    beh_path = bat_dir / "charge_behaviour"
    if not beh_path.exists():
        return False

    if read_denial_bypass_state(denial_settings_path).get("active"):
        return False

    p_path = prefs_path or get_prefs_path()
    prefs = load_prefs(p_path) if p_path.exists() else dict(DEFAULT_PREFS)
    if not prefs.get("remember_state", True):
        return False

    prefs_mode = str(prefs.get("saved_mode") or "")
    prefs_limit = int(prefs.get("saved_limit") or 0)
    prefs_has_state = prefs_mode in VALID_MODES or (LIMIT_MIN <= prefs_limit <= LIMIT_MAX)

    cfg_data: dict[str, Any] | None = None
    if config_path.exists():
        try:
            cfg_data = load_config(config_path)
        except BypassError:
            cfg_data = None

    use_prefs = False
    if p_path.exists() and prefs_has_state:
        if cfg_data is None:
            use_prefs = True
        else:
            try:
                if p_path.stat().st_mtime > config_path.stat().st_mtime + 0.5:
                    use_prefs = True
            except OSError:
                pass

    if use_prefs:
        target_mode = prefs_mode
        target_limit = prefs_limit
    elif cfg_data is not None:
        target_mode = str(cfg_data.get("mode") or "")
        target_limit = int(cfg_data.get("limit") or 0)
    else:
        return False

    if target_mode not in VALID_MODES and not (LIMIT_MIN <= target_limit <= LIMIT_MAX):
        return False

    applied = False
    live_thr = read_int_optional(bat_dir / "charge_control_end_threshold")
    if LIMIT_MIN <= target_limit <= LIMIT_MAX and live_thr != target_limit:
        try:
            set_limit(bat_dir, target_limit, allow_pkexec=False)
            applied = True
        except BypassError:
            pass

    live_mode, _ = parse_bracketed_enum(read_text_optional(beh_path))
    if target_mode in VALID_MODES and live_mode != target_mode:
        try:
            set_mode(bat_dir, target_mode, allow_pkexec=False)
            applied = True
        except BypassError:
            pass

    return applied


def wait_for_sysfs(beh_path: Path, timeout_sec: float) -> None:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        if beh_path.exists():
            try:
                beh_path.read_text(encoding="utf-8")
                return
            except OSError as exc:
                if exc.errno != errno.EAGAIN:
                    return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.25)


def compute_verdict_details(
    *,
    kernel_supported: bool,
    behaviour: str | None,
    end_threshold: int | None,
    bat_status: str | None,
    bat_capacity: int | None,
    bat_current_ma: float | None,
    usb_online: bool | None,
    pd_stuck_5v: bool = False,
    kernel_bypass_active: bool = False,
) -> dict[str, str]:
    if not kernel_supported:
        return {
            "code": "UNPATCHED",
            "verdict": "KERNEL PATCH NOT LOADED",
            "label_zh": "未加载旁路内核模块",
            "detail_zh": "当前运行内核缺少 charge_behaviour 节点，请先安装补丁模块",
        }

    inhibit_requested = behaviour in ("inhibit-charge", "inhibit-charge-awake")
    limit_enabled = end_threshold is not None and LIMIT_MIN <= end_threshold < LIMIT_MAX
    limit_hysteresis_hold = (
        limit_enabled
        and bat_capacity is not None
        and bat_capacity >= max(0, end_threshold - 5)
        and (kernel_bypass_active or bat_status == "Not charging")
    )
    limit_hit = (
        limit_enabled
        and bat_capacity is not None
        and (bat_capacity >= end_threshold or limit_hysteresis_hold)
    )
    full_bypass_active = (
        not inhibit_requested
        and end_threshold == LIMIT_MAX
        and kernel_bypass_active
    )
    bypass_expected = inhibit_requested or limit_hit or full_bypass_active

    if not usb_online:
        if inhibit_requested:
            return {
                "code": "ARMED",
                "verdict": "ARMED (waiting for USB power; currently on battery)",
                "label_zh": "旁路已待命",
                "detail_zh": "当前使用电池供电，插入 USB-C 电源后将自动切入 0 mA 旁路",
            }
        return {
            "code": "DISCHARGING",
            "verdict": "DISCHARGING (on battery)",
            "label_zh": "电池供电中",
            "detail_zh": "未连接 USB-C 电源",
        }

    if bat_current_ma is None:
        return {
            "code": "USB_ONLINE",
            "verdict": "USB ONLINE (telemetry unavailable)",
            "label_zh": "已接电源",
            "detail_zh": "正在读取实时电流遥测",
        }

    if bypass_expected:
        if abs(bat_current_ma) <= 60.0:
            if inhibit_requested:
                return {
                    "code": "ACTIVE",
                    "verdict": "ACTIVE (hardware bypass: ~0 mA battery, USB powering system)",
                    "label_zh": "硬件旁路直供中",
                    "detail_zh": "电池电流 ~0 mA，USB 经 PM8550B Buck 直供整机",
                }
            if full_bypass_active:
                return {
                    "code": "LIMIT_ACTIVE",
                    "verdict": "ACTIVE (full-charge hardware bypass: ~0 mA battery, USB powering system)",
                    "label_zh": "充满旁路直供中 (100%)",
                    "detail_zh": "电量已充满且电流归零，USB 硬件直供整机（低于 95% 自动回充）",
                }
            return {
                "code": "LIMIT_ACTIVE",
                "verdict": "ACTIVE (hardware bypass: ~0 mA battery, USB powering system)",
                "label_zh": f"上限保护旁路中 ({end_threshold}%)",
                "detail_zh": f"电量已达 {end_threshold}% 上限，USB 直供整机（低于 {max(LIMIT_MIN - 5, end_threshold - 5)}% 回充）",
            }
        if bat_current_ma < -60.0:
            if pd_stuck_5v:
                return {
                    "code": "SUPPLEMENTING",
                    "verdict": "SUPPLEMENTING (Fixed PD stuck at 5V/1.6A; 9V PDO2 available)",
                    "label_zh": "PD 降档 5V · 电池补电",
                    "detail_zh": "Fixed PD 卡在 5V/1.6A（支持 9V），触发 4.6V AICL 限流；可点击「恢复 9V PD」软重协商",
                }
            return {
                "code": "SUPPLEMENTING",
                "verdict": "SUPPLEMENTING (bypass active, load exceeds USB input)",
                "label_zh": "旁路直供 · 电池补电",
                "detail_zh": "整机瞬时负载高于当前 USB 功率，电池正在补足差额",
            }
        return {
            "code": "INHIBIT_MISMATCH",
            "verdict": "INHIBIT REQUESTED BUT CHARGING (run `sheng-bypass-charging on` to re-apply)",
            "label_zh": "旁路未生效（仍在充电）",
            "detail_zh": "可点击重新开启或运行 `sheng-bypass-charging on` 重新下发",
        }

    if bat_current_ma > 60.0:
        return {
            "code": "CHARGING",
            "verdict": "CHARGING",
            "label_zh": "正常充电中",
            "detail_zh": "USB 正在为整机供电并给电池充电",
        }
    if abs(bat_current_ma) <= 60.0:
        if bat_status == "Full":
            return {
                "code": "FULL",
                "verdict": "FULL (idle on USB power)",
                "label_zh": "已充满（USB 维持直供）",
                "detail_zh": "电池满电待机，由 USB 电源维持整机供电",
            }
        return {
            "code": "IDLE",
            "verdict": "IDLE (0 mA on USB power)",
            "label_zh": "USB 直供待机",
            "detail_zh": "当前电池电流接近 0 mA",
        }
    if pd_stuck_5v:
        return {
            "code": "DISCHARGING_USB",
            "verdict": "DISCHARGING (Fixed PD stuck at 5V/1.6A; 9V PDO2 available)",
            "label_zh": "PD 降档 5V · 电池补电",
            "detail_zh": "Fixed PD 卡在 5V/1.6A（支持 9V），触发 AICL 限流导致电池补电；可点击「恢复 9V PD」软重协商",
        }
    return {
        "code": "DISCHARGING_USB",
        "verdict": "DISCHARGING (USB connected, load exceeds USB input)",
        "label_zh": "USB 供电不足 · 电池补电",
        "detail_zh": "整机功耗高于当前 USB 适配器输入功率，电池正在补足差额",
    }


def collect_status(bat_dir: Path, usb_dir: Path, config_path: Path) -> dict[str, Any]:
    beh_path = bat_dir / "charge_behaviour"
    thr_path = bat_dir / "charge_control_end_threshold"

    beh_raw = read_text_optional(beh_path)
    beh_active, beh_available = parse_bracketed_enum(beh_raw)

    bat_status = read_text_optional(bat_dir / "status")
    bat_cap = read_int_optional(bat_dir / "capacity")
    bat_curr_ua = read_int_optional(bat_dir / "current_now")
    bat_volt_uv = read_int_optional(bat_dir / "voltage_now")
    bat_temp_decideg = read_int_optional(bat_dir / "temp")
    end_thr = read_int_optional(thr_path)

    usb_online = read_int_optional(usb_dir / "online")
    usb_curr_ua = read_int_optional(usb_dir / "current_now")
    usb_volt_uv = read_int_optional(usb_dir / "voltage_now")
    usb_vmax_uv = read_int_optional(usb_dir / "voltage_max")
    usb_cmax_ua = read_int_optional(usb_dir / "current_max")
    usb_icl_ua = read_int_optional(usb_dir / "input_current_limit")
    usb_type_active, _ = parse_bracketed_enum(read_text_optional(usb_dir / "usb_type"))

    xm_dir = get_xiaomi_dir(bat_dir)
    xm_real_type = read_text_optional(xm_dir / "real_type")
    xm_pdo2 = read_text_optional(xm_dir / "pdo2")
    xm_pd_verifed = read_int_optional(xm_dir / "pd_verifed")
    xm_fastchg_mode = read_int_optional(xm_dir / "fastchg_mode")
    xm_verify_process = read_int_optional(xm_dir / "verify_process")
    xm_bypass_active = read_int_optional(xm_dir / "bypass_active")
    recover_node = xm_dir / "recover_fixed_pd_9v"
    pdo2_info = decode_fixed_pdo(xm_pdo2)
    eff_pd_type = xm_real_type or usb_type_active
    pd_degraded_reason: str | None = None
    if (
        usb_online
        and eff_pd_type == "PD"
        and pdo2_info is not None
        and pdo2_info["voltage_mv"] == 9000
        and xm_pd_verifed in (None, 0)
        and xm_fastchg_mode in (None, 0)
        and usb_vmax_uv is not None
    ):
        if 0 < usb_vmax_uv <= 5_000_000:
            pd_degraded_reason = "stuck_5v"
        elif usb_vmax_uv >= 9_000_000:
            if usb_volt_uv is not None and 0 < usb_volt_uv < 6_000_000:
                pd_degraded_reason = "vbus_collapsed"
            elif (
                pdo2_info["current_ma"] >= 2000
                and usb_cmax_ua is not None
                and 0 < usb_cmax_ua < 2_000_000
            ):
                pd_degraded_reason = "standby_1500ma"
    pd_stuck_5v = pd_degraded_reason is not None

    bat_curr_ma = round(bat_curr_ua / 1000.0, 1) if bat_curr_ua is not None else None
    bat_volt_v = round(bat_volt_uv / 1_000_000.0, 3) if bat_volt_uv is not None else None
    bat_power_w = (
        round((bat_curr_ua * bat_volt_uv) / 1e12, 2)
        if bat_curr_ua is not None and bat_volt_uv is not None
        else None
    )
    bat_temp_c = round(bat_temp_decideg / 10.0, 1) if bat_temp_decideg is not None else None

    usb_curr_ma = round(usb_curr_ua / 1000.0, 1) if usb_curr_ua is not None else None
    usb_volt_v = round(usb_volt_uv / 1_000_000.0, 3) if usb_volt_uv is not None else None
    usb_vmax_v = round(usb_vmax_uv / 1_000_000.0, 1) if usb_vmax_uv is not None else None
    usb_cmax_ma = round(usb_cmax_ua / 1000.0, 1) if usb_cmax_ua is not None else None
    usb_icl_ma = round(usb_icl_ua / 1000.0, 1) if usb_icl_ua is not None else None
    usb_power_w = (
        round((usb_curr_ua * usb_volt_uv) / 1e12, 2)
        if usb_curr_ua is not None and usb_volt_uv is not None
        else None
    )

    kernel_supported = beh_path.exists()
    verdict_info = compute_verdict_details(
        kernel_supported=kernel_supported,
        behaviour=beh_active,
        end_threshold=end_thr,
        bat_status=bat_status,
        bat_capacity=bat_cap,
        bat_current_ma=bat_curr_ma,
        usb_online=bool(usb_online) if usb_online is not None else None,
        pd_stuck_5v=pd_stuck_5v,
        kernel_bypass_active=bool(xm_bypass_active),
    )

    try:
        config_data = load_config(config_path)
    except BypassError as exc:
        config_data = {"exists": config_path.exists(), "error": str(exc)}

    pd_boost = Path("/etc/systemd/system/multi-user.target.wants/sheng-fixed-pd-boost.service").exists()
    denial_bypass = read_denial_bypass_state()

    return {
        "kernel_supported": kernel_supported,
        "verdict": verdict_info["verdict"],
        "verdict_code": verdict_info["code"],
        "verdict_label_zh": verdict_info["label_zh"],
        "verdict_detail_zh": verdict_info["detail_zh"],
        "charge_behaviour": beh_active,
        "available_behaviours": beh_available,
        "charge_control_end_threshold": end_thr,
        "hardware_bypass_active": bool(xm_bypass_active) if xm_bypass_active is not None else None,
        "writable": {
            "charge_behaviour": beh_path.exists() and os.access(beh_path, os.W_OK),
            "charge_control_end_threshold": thr_path.exists() and os.access(thr_path, os.W_OK),
        },
        "pd_boost_enabled": pd_boost,
        "denial_bypass": denial_bypass,
        "battery": {
            "status": bat_status,
            "capacity_pct": bat_cap,
            "current_ma": bat_curr_ma,
            "voltage_v": bat_volt_v,
            "power_w": bat_power_w,
            "temp_c": bat_temp_c,
        },
        "usb": {
            "online": bool(usb_online) if usb_online is not None else None,
            "type": usb_type_active,
            "voltage_v": usb_volt_v,
            "voltage_max_v": usb_vmax_v,
            "current_ma": usb_curr_ma,
            "current_max_ma": usb_cmax_ma,
            "power_w": usb_power_w,
            "input_current_limit_ma": usb_icl_ma,
        },
        "pd": {
            "real_type": xm_real_type,
            "pdo2_hex": xm_pdo2,
            "pdo2_fixed_mv": pdo2_info["voltage_mv"] if pdo2_info else None,
            "pdo2_fixed_ma": pdo2_info["current_ma"] if pdo2_info else None,
            "stuck_5v": pd_stuck_5v,
            "degraded_reason": pd_degraded_reason,
            "verify_process": xm_verify_process,
            "recover_supported": recover_node.exists(),
            "recover_writable": recover_node.exists() and os.access(recover_node, os.W_OK),
            "recover_state": read_text_optional(recover_node) if recover_node.exists() else None,
        },
        "config": {
            "path": str(config_path),
            **config_data,
        },
    }


def read_denial_theme() -> dict[str, Any]:
    """Read Denial desktop appearance settings if present for seamless visual integration."""
    is_denial = (
        os.environ.get("XDG_CURRENT_DESKTOP", "").lower() == "denial"
        or os.environ.get("DESKTOP_SESSION", "").lower() == "denial"
        or DENIAL_SETTINGS_PATH.exists()
    )
    theme: dict[str, Any] = {
        "is_denial": is_denial,
        "prefer_dark": True,
        "accent_hex": "#34d399",
        "glass": False,
        "corner_radius": 14,
        "font_family": None,
    }
    if not DENIAL_SETTINGS_PATH.exists():
        return theme
    try:
        raw = json.loads(DENIAL_SETTINGS_PATH.read_text(encoding="utf-8"))
        app = raw.get("appearance", {})
        if isinstance(app, dict):
            pref = str(app.get("colorSchemePreference", "preferDark")).lower()
            theme["prefer_dark"] = pref != "preferlight"
            theme["glass"] = str(app.get("transparencyMode", "")).lower() == "glass"
            scale = float(app.get("cornerRadiusScale", 0.5))
            theme["corner_radius"] = max(8, min(22, int(round(12 + scale * 10))))
            font = app.get("fontFamily")
            if isinstance(font, str) and font.strip():
                theme["font_family"] = font.strip()
            custom_argb = app.get("customAccentColor")
            if isinstance(custom_argb, int) and custom_argb > 0:
                r = (custom_argb >> 16) & 0xFF
                g = (custom_argb >> 8) & 0xFF
                b = custom_argb & 0xFF
                theme["accent_hex"] = f"#{r:02x}{g:02x}{b:02x}"
    except (OSError, ValueError, TypeError):
        pass
    return theme


def send_desktop_notification(title: str, body: str, icon: str = "xiaomi-sheng-bypass-charging") -> None:
    """Send a non-blocking desktop notification (Denial / GNOME / KDE)."""
    notify_send = shutil.which("notify-send")
    if not notify_send:
        return
    try:
        subprocess.Popen(
            [
                notify_send,
                "--app-name=旁路供电",
                f"--icon={icon}",
                "--hint=string:x-canonical-private-synchronous:sheng-bypass-charging",
                title,
                body,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass
