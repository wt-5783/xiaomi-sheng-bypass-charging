# xiaomi-sheng-bypass-charging

Hardware bypass charging (`charge_behaviour`), SOC charge limiting (`charge_control_end_threshold`), Denial-native GTK4/Libadwaita control center, top-bar system tray, and real-time Waydroid/Droidloom auto-bypass for **Xiaomi Pad 6S Pro 12.4 (`sheng` / N81A / SM8550)** on mainline Linux.

> 为运行主线 Linux（Arch Linux ARM / Debian + **Denial 桌面** / GNOME / KDE）的小米平板 6S Pro 12.4（`sheng`）提供**原生硬件级旁路供电**、**充电上限保护**、**可视化控制中心**、**Denial 顶栏托盘**以及 **Waydroid / Droidloom Android 应用与游戏自动旁路联动**。

---

## 1. 硬件与固件原理解析（已通过原厂 ADSP 逆向验证）

小米平板 6S Pro（`sheng`，ADSP `project=8`）的供电架构基于 **PM8550B**（3-level NVDC Buck + 内部 `BATFET`）与双路 **SC8581** 电荷泵。  
原厂 ADSP 充电固件（`adsp.mbn` ChargerPD）**未实现**高通标准 opcode `0x48`（`BATTMGR_CHG_CTRL_LIMIT_EN`）及 `BATT_CHG_CTRL_{START,END}_THR`，因此未打补丁的主线内核里 `charge_control_end_threshold` 恒为 `0`，UPower 无法启用电池保护，也没有旁路供电开关。

但原厂 ADSP 固件通过 `BATTMGR_XM_PROPERTY_SET (0x51)` 原生实现了以下**纯内存态（不写 PMIC SDAM，断电/重启自动安全恢复）**的硬件控制通道：

| 功能 | ADSP Vendor Property | 硬件动作 | 映射的标准 Linux ABI |
|---|---|---|---|
| **即时硬件旁路供电** | `0xdb` (`XM_BATT_CHARGING_SUSPEND_BATTERY`, `project == 8`) | `SmartchgVoterClient` 投 `fcc_0 = 0 mA`、保持 `iusb0_tot` 开放、写 PM8550B SPMI `0x2646 bit 0 = 0`（关闭充电路径，USB 经 Buck 直供 `VPH_PWR`，电池电流归零） | `charge_behaviour` = `inhibit-charge` / `inhibit-charge-awake` |
| **电量上限旁路 & 充满自动旁路** | `0xdb`（实时基于 Linux 电量计控制，`20..100`）+ `0x70`（`<100` 休眠兜底） | 设 `20..99%` 时达到目标电量即切入 `0xdb` 硬件旁路（5% 迟滞回充）；默认 `100%` 时先充至 `100%` 且电流自然归零（`~0 mA`），随后自动锁入 `0xdb` 硬件旁路直供整机，跌至 `≤ 95%` 再回充 | `charge_control_end_threshold` (`20..100`) + `xiaomi/bypass_active` |
| **Fixed PD 5V 降档自动恢复 9V** | `0x18` (`XM_BATT_PD_VERIFED = 0`) + `0x13` (`XM_BATT_VDM_CMD_REMOVE_COMPENSATION = 0`) 两阶段恢复 | 绕过 ADSP `icm_ncp_stby` 98% SOC / 停充死锁、`icm_scp_inov_main` 漏重试缺陷以及 `pe_vdm_cust_cmd_ack_init` 状态 152（非小米扩展坞回显单对象 VDM 导致的 PD Policy Engine 死锁），在不拔线、不断 VBUS/USB/DP 的前提下 50 ms 解锁 PE 并将卡在 `5V/1.6A` 的 Fixed PD 扩展坞恢复至 `9V/2A` | 内核自动守护 + `xiaomi/recover_fixed_pd_9v` / `recover-pd` |

> **安全设计说明**
> - **不暴露 `force-discharge`**：ADSP `0x2a` (`INPUT_SUSPEND`) 会切断 USBIN 强行消耗电池，并非旁路供电，本补丁刻意禁止该模式。
> - **互斥与防重入**：`0xdb` 与 `0x70` 共用 ADSP 投票器，驱动内部自动互斥管理；退出旁路后若设过电量上限会自动恢复上限。
> - **重插 USB 自动恢复**：ADSP 固件对 `0xdb` 存在同值短路缓存，驱动在检测到 USB 断开再重连时会自动执行 `0 -> 1` 重申，防止重插后恢复充电。
> - **休眠/关机/卸载安全**：`inhibit-charge-awake` 会在系统挂起时恢复充电、唤醒后自动切回旁路；模块卸载或系统关机时自动恢复正常充电状态。
> - **与 `sheng-fixed-pd-boost` 兼容**：固定 PDO 提流服务仅通过 `PMIC_LOGS` 提升 `iusb0_tot`，不修改 `fcc_0`，两者同时开启时可在 9V 固定 PD 下提供约 17W 直供功率（PPS 充电头最高约 25W）。

---

## 2. Denial 桌面与 Waydroid / Droidloom 深度适配

- **Denial 原生视觉控制中心（`sheng-bypass-charging-gui`）**
  - 基于 **GTK4 + Libadwaita + Cairo**，自动读取 `~/.config/denial/settings.json` 中的暗色主题、强调色与圆角配置，适配平板 HiDPI 触控操作与侧边分屏尺寸。
  - 内置**实时硬件供电路径动画图**（USB-C → PM8550B Buck → 整机 / 电池组），一眼区分「硬件旁路直供（~0 mA）」「充电中」「上限保护旁路」「旁路补电」状态。
  - 默认开启**自动记忆模式与充电上限**：通过 GUI、顶栏托盘或 CLI 调整电量上限或切换旁路模式后自动写入 `/etc/xiaomi-sheng-bypass-charging.conf`（`wheel`/`sudo`/`plugdev` 组免弹窗）与用户偏好，重启自动恢复；临时运行（`run`、`--temporary` 与游戏自动旁路）不会覆盖记忆值。
- **Denial 顶栏原生托盘与后台守护（`sheng-bypass-charging-tray`）**
  - 纯 `Gio.DBus` + **纯矢量 SVG**（`IconName` / `IconThemePath` 自适应 Denial 深浅色主题，无 HiDPI 缩放模糊，并附 `36×36` Cairo 位图后备）实现 `StatusNotifierItem` 与 `com.canonical.dbusmenu`（无 GTK3 依赖），原生融入 Denial 顶栏磨砂玻璃菜单：
    - **正交环形状态图标（形状 = 供电模式，红/黄/绿/白 = 能量流向）**：
      - **翡翠绿满环 + 插头**：硬件旁路直供中（手动旁路、上限旁路及默认 100% 充满归零旁路统一，~0 mA）
      - **琥珀黄进度环 + 闪电**：正常充电中
      - **珊瑚红进度环 + 插头 / 闪电**：电池正在掉电（旁路电池补电 / 充电器功率不足）
      - **灰白进度环 + 圆点**：电池供电、自然充满（满圈圆点）及模块未加载时的真实电量兜底
    - **左键**：打开/置顶控制中心
    - **中键**：一键开关硬件旁路并弹出 Denial 桌面通知
    - **右键**：查看实时电流/功率、切换三种模式、调整 60%/80%/90%/95%/100% 充电上限、开关 Android 自动旁路
- **Waydroid & Droidloom 零轮询自动旁路**
  - 原生接入 Denial / Wayland 标准 `ext_foreign_toplevel_list_v1` 窗口协议（0% 空闲 CPU），精准识别正在打开的 **Waydroid** 与 **Droidloom** Android 窗口（不误判后台常驻的 `droidloomd`），同时支持 Steam (`steam_app_*`) / Gamescope 与自定义应用列表。
  - 打开游戏/Android 应用窗口自动切入硬件旁路降温；退出 3 秒后自动恢复原充电策略（若用户已手动开启旁路则不强行关闭）。
  - 在控制中心内置「一键旁路启动」按钮，可直接为 Droidloom / Waydroid 应用开启旁路并启动。
- **与 Denial 0.7.6+ 内置「旁路供电」共存说明（无需修改 Denial）**
  - Denial 0.7.6+ 在「设置 → 电源 → 电池与充电」中加入了纯用户态的「旁路供电」和 UPower「限制电池充电（固定 80%）」入口；在 `sheng` 上，它们底层仍依赖本项目提供的 `qcom_battmgr` 补丁（`0xdb` / `0x70`）和 udev 权限规则。
  - **推荐以本项目作为主力控制**（支持 20%–99% 自由充电上限如 95% 停充转旁路、`inhibit-charge-awake` 休眠自动充电、Fixed-PD 9V 恢复以及 Waydroid/Droidloom 全量自动旁路）：只需在 Denial 设置中保持「旁路供电（立即 / 按应用）」与「限制电池充电」关闭，两者即可零冲突共存。
  - 本项目**不会修改 Denial 的任何文件或配置**，仅以只读方式检测 Denial 旁路开关状态：若检测到 Denial 内置旁路同时开启，会在 `status`、`doctor` 与控制中心顶部给出提示；若 Denial 旁路处于关闭状态，托盘守护会在登录后自动确保记忆模式不被 `deniald` 启动重置覆盖。

---

## 3. 仓库结构

```text
xiaomi-sheng-bypass-charging/
├── kernel/
│   ├── 0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch
│   └── 0002-power-supply-qcom_battmgr-xiaomi-sm8550-fixed-pd-9v-recovery.patch
├── src/sheng_bypass_charging/
│   ├── core.py                               # sysfs 控制、遥测判定、pkexec 提权与 Denial 主题读取
│   ├── watcher.py                            # Wayland ext-foreign-toplevel + Waydroid/Droidloom 自动旁路引擎
│   ├── cli.py                                # 命令行主逻辑
│   ├── gui.py                                # Denial 适配 GTK4 + Libadwaita + Cairo 图形控制中心
│   └── tray.py                               # Denial 顶栏 StatusNotifierItem + DBusMenu 托盘守护
├── bin/
│   ├── sheng-bypass-charging                 # 命令行工具
│   ├── sheng-bypass-charging-gui             # 图形控制中心入口
│   └── sheng-bypass-charging-tray            # 顶栏托盘与后台自动旁路守护入口
├── desktop/
│   ├── org.xiaomi.ShengBypassCharging.desktop
│   └── xiaomi-sheng-bypass-charging.svg
├── polkit/
│   └── org.xiaomi.sheng-bypass-charging.policy
├── config/
│   └── xiaomi-sheng-bypass-charging.conf     # 开机默认策略（MODE=auto, LIMIT=100 充满归零后自动旁路）
├── udev/
│   └── 90-xiaomi-sheng-bypass-charging.rules # 允许 wheel/sudo/plugdev 用户免 sudo 切换
├── systemd/
│   ├── xiaomi-sheng-bypass-charging-module.service # 开机早期自动从 updates/ 替换 initramfs 原版 qcom_battmgr
│   ├── xiaomi-sheng-bypass-charging.service        # 开机自动应用系统默认策略
│   └── xiaomi-sheng-bypass-charging-tray.service   # 用户级顶栏托盘与自动旁路守护
├── scripts/
│   ├── build-module.sh                             # 单模块编译 qcom_battmgr.ko（不污染内核源码）
│   ├── ensure-module-loaded                        # 早期启动自动替换 initramfs 原版模块辅助脚本
│   ├── install-module-updates.sh                   # 安装/卸载到 updates/ 并支持安全热重载
│   ├── install-local.sh                            # 安装/卸载 CLI、GUI、托盘、Polkit、udev 与桌面入口
│   └── udev-set-perms                              # udev 权限辅助脚本（wheel/sudo/plugdev 免 sudo 控制）
├── packaging/
│   ├── deb/                                  # Debian / debian-sheng 打包脚本（兼容 archlinux-sheng deb2pkg.sh）
│   └── arch/PKGBUILD                         # Arch Linux ARM 原生 PKGBUILD
└── tests/
    ├── test_cli.py                           # CLI 单元测试
    └── test_watcher_and_tray.py              # 自动旁路引擎与托盘 D-Bus 布局单元测试
```

---

## 4. 快速开始（支持热重载，无需重编整套内核）

### 步骤 A：单模块编译 `qcom_battmgr.ko`

只需已有的 `sm8550-mainline` 源码与构建目录（约 5 秒完成，不修改内核源码树，且完整保留 `qcom_battmgr_set_keyboard_plugin` 符号供官方键盘驱动使用）：

```bash
./scripts/build-module.sh \
  --ksrc /path/to/sm8550-mainline/src \
  --kout /path/to/sm8550-mainline/build/kernel-out
```

### 步骤 B：通过 `pkexec`（或 `sudo`）安装并热重载生效

```bash
# 安装内核模块覆盖（若 initramfs 打包了原版 qcom_battmgr，安装后重启即由早期启动服务安全替换）
pkexec ./scripts/install-module-updates.sh --install

# 安装 CLI、GTK4 控制中心、Denial 顶栏托盘、早期模块加载服务、Polkit 规则、udev 规则与 systemd 服务
pkexec ./scripts/install-local.sh --install

# 开启 Denial 顶栏托盘与 Waydroid/Droidloom 自动旁路守护（开机自启）
systemctl --user enable --now xiaomi-sheng-bypass-charging-tray.service
```

卸载回退同样一键完成：

```bash
systemctl --user disable --now xiaomi-sheng-bypass-charging-tray.service
pkexec ./scripts/install-module-updates.sh --uninstall --reload
pkexec ./scripts/install-local.sh --uninstall
```

---

## 5. 日常使用指南

- **桌面入口**：在 Denial 启动器搜索 **“旁路供电”** 或点击顶栏托盘图标即可打开控制中心。
- **命令行控制**（安装 udev 规则后 `wheel` / `sudo` / `plugdev` 组用户免 `sudo`）：

```bash
sheng-bypass-charging status               # 查看当前状态、实时功率与遥测
sheng-bypass-charging status --json        # JSON 机器可读输出
sheng-bypass-charging on                   # 开启持续硬件旁路（电池 ~0 mA）
sheng-bypass-charging on --awake           # 亮屏旁路，休眠自动恢复充电
sheng-bypass-charging off                  # 关闭旁路，恢复正常充电（或已设电量上限）
sheng-bypass-charging toggle               # 快捷切换
sheng-bypass-charging limit 80             # 80% 停充转旁路（75% 以下回充）
sheng-bypass-charging limit off            # 恢复默认 100%（充满且电流归零后自动旁路，95% 以下回充）
sheng-bypass-charging recover-pd           # 软恢复卡在 5V/1.6A 的 Fixed PD 至 9V/2A（不断 USB/DP）
sheng-bypass-charging run -- <cmd...>      # 运行高负载/Steam 游戏期间自动旁路，退出还原
sheng-bypass-charging persist --pkexec --limit 80 --mode auto
sheng-bypass-charging gui                  # 启动图形控制中心
sheng-bypass-charging doctor               # 完整自检
```

---

## 6. 上游合入与发行版打包

- **合入 `ianchb/sm8550-mainline`**：
  ```bash
  git -C /path/to/sm8550-mainline am \
    /path/to/xiaomi-sheng-bypass-charging/kernel/0001-power-supply-qcom_battmgr-xiaomi-sm8550-bypass-charging-and-threshold.patch \
    /path/to/xiaomi-sheng-bypass-charging/kernel/0002-power-supply-qcom_battmgr-xiaomi-sm8550-fixed-pd-9v-recovery.patch
  ```
- **打包 `.deb`**（适用于 `debian-sheng` 与 `code002-2/archlinux-sheng` 的 `deb2pkg.sh`）：
  ```bash
  ./packaging/deb/build-deb.sh
  # 输出 dist/xiaomi-sheng-bypass-charging_0.3.0-1_all.deb
  ```
- **Arch Linux ARM 原生打包**：
  ```bash
  cd packaging/arch && makepkg -si
  ```

---

## License

[GPL-2.0-only](LICENSE)
