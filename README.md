# xiaomi-sheng-bypass-charging

Hardware bypass charging (`charge_behaviour`) and SOC charge limiting (`charge_control_end_threshold`) for **Xiaomi Pad 6S Pro 12.4 (`sheng` / N81A / SM8550)** on mainline Linux.

> 为运行主线 Linux（Arch Linux ARM / Debian）的小米平板 6S Pro 12.4（`sheng`）提供**原生硬件级旁路供电**与**充电上限保护**，并通过标准 Linux `power_supply` ABI 无缝对接 GNOME / KDE（UPower）以及零依赖命令行工具 `sheng-bypass-charging`。

---

## 1. 硬件与固件原理解析（已通过原厂 ADSP 逆向验证）

小米平板 6S Pro（`sheng`，ADSP `project=8`）的供电架构基于 **PM8550B**（3-level NVDC Buck + 内部 `BATFET`）与双路 **SC8581** 电荷泵。  
原厂 ADSP 充电固件（`adsp.mbn` ChargerPD）**未实现**高通标准 opcode `0x48`（`BATTMGR_CHG_CTRL_LIMIT_EN`）及 `BATT_CHG_CTRL_{START,END}_THR`，因此未打补丁的主线内核里 `charge_control_end_threshold` 恒为 `0`，UPower 无法启用电池保护，也没有旁路供电开关。

但原厂 ADSP 固件通过 `BATTMGR_XM_PROPERTY_SET (0x51)` 原生实现了以下**纯内存态（不写 PMIC SDAM，断电/重启自动安全恢复）**的硬件控制通道：

| 功能 | ADSP Vendor Property | 硬件动作 | 映射的标准 Linux ABI |
|---|---|---|---|
| **即时硬件旁路供电** | `0xdb` (`XM_BATT_CHARGING_SUSPEND_BATTERY`, `project == 8`) | `SmartchgVoterClient` 投 `fcc_0 = 0 mA`、保持 `iusb0_tot` 开放、写 PM8550B SPMI `0x2646 bit 0 = 0`（关闭充电路径，USB 经 Buck 直供 `VPH_PWR`，电池电流归零） | `charge_behaviour` = `inhibit-charge` / `inhibit-charge-awake` |
| **电量上限旁路（电池保护）** | `0x70` (`XM_BATT_SMART_CHG`)，编码 `(SOC << 16) \| 0x3`，退出写 `0x2` | 达到目标电量后通过同一 `fcc_0 = 0` + `0x2646 = 0` 路径切入硬件旁路（固件内置 5% 迟滞） | `charge_control_end_threshold` (`20..100`) |

> **安全设计说明**
> - **不暴露 `force-discharge`**：ADSP `0x2a` (`INPUT_SUSPEND`) 会切断 USBIN 强行消耗电池，并非旁路供电，本补丁刻意禁止该模式。
> - **互斥与防重入**：`0xdb` 与 `0x70` 共用 ADSP 投票器，驱动内部自动互斥管理；退出旁路后若设过电量上限会自动恢复上限。
> - **重插 USB 自动恢复**：ADSP 固件对 `0xdb` 存在同值短路缓存，驱动在检测到 USB 断开再重连时会自动执行 `0 -> 1` 重申，防止重插后恢复充电。
> - **休眠/关机/卸载安全**：`inhibit-charge-awake` 会在系统挂起时恢复充电、唤醒后自动切回旁路；模块卸载或系统关机时自动恢复正常充电状态。
> - **与 `sheng-fixed-pd-boost` 兼容**：固定 PDO 提流服务仅通过 `PMIC_LOGS` 提升 `iusb0_tot`，不修改 `fcc_0`，两者同时开启时可在 9V 固定 PD 下提供约 17W 直供功率（PPS 充电头最高约 25W）。

---

## 2. 仓库结构

```text
xiaomi-sheng-bypass-charging/
├── kernel/
│   └── 0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch
├── bin/
│   └── sheng-bypass-charging                 # 零依赖 Python 3 CLI
├── config/
│   └── xiaomi-sheng-bypass-charging.conf     # 开机默认策略（默认安全：MODE=auto, LIMIT=100）
├── udev/
│   └── 90-xiaomi-sheng-bypass-charging.rules # 允许 wheel/sudo/plugdev 用户免 sudo 切换
├── systemd/
│   └── xiaomi-sheng-bypass-charging.service  # 开机自动应用 /etc/xiaomi-sheng-bypass-charging.conf
├── scripts/
│   ├── build-module.sh                       # 单模块编译 qcom_battmgr.ko（不污染内核源码）
│   ├── install-module-updates.sh             # 安装/卸载到 /usr/lib/modules/$(uname -r)/updates/
│   └── install-local.sh                      # 一键安装/卸载用户态工具、udev、systemd
├── packaging/
│   ├── deb/                                  # Debian / debian-sheng 打包脚本（兼容 archlinux-sheng deb2pkg.sh）
│   └── arch/PKGBUILD                         # Arch Linux ARM 原生 PKGBUILD
└── tests/
    └── test_cli.py                           # CLI 单元测试
```

---

## 3. 快速开始（无需重编整套内核）

### 步骤 A：单模块编译并安装 `qcom_battmgr.ko`

只需已有的 `sm8550-mainline` 源码与构建目录（约 5 秒完成，不修改内核源码树，且完整保留 `qcom_battmgr_set_keyboard_plugin` 符号供官方键盘驱动使用）：

```bash
./scripts/build-module.sh \
  --ksrc /path/to/sm8550-mainline/src \
  --kout /path/to/sm8550-mainline/build/kernel-out

sudo ./scripts/install-module-updates.sh --install
```

安装到 `/usr/lib/modules/$(uname -r)/updates/xiaomi-sheng-bypass-charging/` 后，不会覆盖发行版内核包拥有的原文件；卸载只需：

```bash
sudo ./scripts/install-module-updates.sh --uninstall
```

### 步骤 B：安装用户态工具、udev 规则与 systemd 服务

```bash
sudo ./scripts/install-local.sh --install
```

然后重启设备加载新版 `qcom_battmgr.ko`（或在无依赖阻塞时手动重载）：

```bash
sudo systemctl reboot
```

---

## 4. 日常使用指南

安装 udev 规则后，`wheel`（Arch）或 `sudo`/`plugdev`（Debian/Ubuntu）组用户**无需 `sudo`** 即可控制：

```bash
# 查看当前状态、硬件判定与实时功率/电流遥测
sheng-bypass-charging status
sheng-bypass-charging status --json

# 开启 / 关闭 / 切换硬件旁路供电（电池电流 ~0 mA，USB 直供整机）
sheng-bypass-charging on
sheng-bypass-charging off
sheng-bypass-charging toggle

# 亮屏/使用时旁路供电，合盖休眠后自动允许充电
sheng-bypass-charging on --awake

# 设置充电上限（如 80% 停充转旁路，75% 以下恢复充电）；取消上限写 off 或 100
sheng-bypass-charging limit 80
sheng-bypass-charging limit off

# 仅在运行某个高负载程序或游戏期间开启旁路，退出或 Ctrl-C 后自动还原原状态
sheng-bypass-charging run -- my-heavy-workload
# Steam 游戏启动选项：
# sheng-bypass-charging run -- %command%

# 保存开机默认配置（写入 /etc/xiaomi-sheng-bypass-charging.conf 并立即生效）
sudo sheng-bypass-charging persist --limit 80 --mode auto

# 自检内核补丁、sysfs ABI 与权限状态
sheng-bypass-charging doctor
```

### 桌面环境（GNOME / KDE）原生集成

打入本内核补丁后，`charge_control_end_threshold` 遵循标准 Linux ABI（初始值为 `100`）：
- **GNOME Settings → Power → Preserve Battery Health** 和 **KDE System Settings → Power Management → Charge Limit** 会通过 **UPower 1.91+** 自动识别并直接控制 80% 充停旁路，无需任何第三方插件。
- 直接读写 sysfs 同样有效：
  ```bash
  cat /sys/class/power_supply/qcom-battmgr-bat/charge_behaviour
  # [auto] inhibit-charge inhibit-charge-awake

  echo inhibit-charge > /sys/class/power_supply/qcom-battmgr-bat/charge_behaviour
  echo 80 > /sys/class/power_supply/qcom-battmgr-bat/charge_control_end_threshold
  ```

---

## 5. 上游合入与发行版打包

### 合入 `ianchb/sm8550-mainline` 内核树

本仓库 `kernel/0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch` 可直接以 `git am` 合入 `sm8550-mainline`：

```bash
git -C /path/to/sm8550-mainline am \
  /path/to/xiaomi-sheng-bypass-charging/kernel/0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch
```

### 打包 `.deb`（适用于 `debian-sheng` 与 `code002-2/archlinux-sheng` 的 `deb2pkg.sh`）

```bash
./packaging/deb/build-deb.sh
# 输出 dist/xiaomi-sheng-bypass-charging_0.1.0-1_all.deb
```

### Arch Linux ARM 原生打包

```bash
cd packaging/arch && makepkg -si
```

---

## 6. 验证测试

- 运行用户态 CLI 单元测试：
  ```bash
  python3 -m unittest discover -s tests -v
  ```
- 实机旁路验证建议在**电量低于 95%** 时插上 PD/PPS 充电器，观察 `sheng-bypass-charging on` 前后 `sheng-bypass-charging status` 的变化：
  - 关闭旁路：`Battery: +1500 ~ +4000 mA (Charging)`
  - 开启旁路：`Battery: ~0 mA (Not charging)`，`USB input: online, > 0 W`，`State: ACTIVE (hardware bypass)`

---

## License

[GPL-2.0-only](LICENSE)
