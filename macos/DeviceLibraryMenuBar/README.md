# DeviceLibraryMenuBar

macOS 菜单栏常驻小应用，用来查看本机 device-library 协调器管理的设备状态，并对异常设备执行一键解除异常（reconcile）。

安装版使用本目录的 `Info.plist`，由 macOS 直接启动 `DeviceLibraryStatusItem`。打包时将它和面板程序 `DeviceLibraryMenuBar` 一起放入 `Contents/MacOS`。从 SwiftPM 开发环境启动时，启动器用 Objective-C/AppKit 图标进程替换自身。首次展开后，图标每 30 秒刷新一次。收起时，图标只请求 Rust 协调器的三态摘要；展开时，SwiftUI 面板读取完整设备列表和健康状态。旧 CLI 或协调器缺少摘要接口时，短时辅助进程兼容原有查询。解除隔离由独立的短时进程执行，面板关闭后操作仍可完成。为支持重开时立即显示上一次的内容，面板在匿名临时文件中保存快照，图标退出时系统回收文件。

## 功能

- 菜单栏图标反映总体状态：正常（叠放设备图标）、有异常设备（红色警告三角）、服务不可达/降级（感叹号圆圈）。
- 点击图标展开设备列表：每台设备显示名称、类型（模拟器/真机）、状态（可用/被借用/被隔离/离线/准备中/归还中）、在线情况与序列号、API level。
- 每台设备旁显示借用时填写的用途标签（`borrow --task`，来自协调器 claims 中透出的 `task` 字段）：正在做啥一眼可见；未填写时显示「未标注」。
- 异常设备（被隔离或租约需要人工介入）高亮显示，并给出最近异常原因（租约 attention 记录或协调器的隔离原因）。
- 异常设备上提供「解除隔离」按钮：点击即调用设备库正式操作员命令，并回读结果显示成功/失败原因；成功后自动刷新列表。
- 手动刷新按钮 + 每 30 秒自动刷新。

## 数据来源

- `device-library menu-status` → `normal`、`attention` 或 `degraded`；连接失败时图标也显示服务降级。
- `device-library devices list` → 设备清单与状态。
- `device-library doctor` → 协调器健康、逐设备隔离原因。
- 解除异常调用：
  `device-library --credential-file <operator> reconcile --device <id> --reason <...> --old-client-stopped --old-operations-ended`

所有调用都是本机 CLI 子进程；应用不直接读写账本、不绕过协调器的任何安全校验，不强制删除或清理任何用户数据。

## 凭据与权限

- 读取设备列表/健康：`device-library` CLI 对本机 OS 用户可读，无需凭据。
- 解除异常：需要操作员凭据文件。默认从 `~/.device-library-runtime/operator.credential` 读取（可用环境变量 `DEVICE_LIBRARY_OPERATOR_CREDENTIAL` 覆盖）。应用只引用路径，凭据内容由 CLI 自行读取，不会硬编码或复制 secret。凭据缺失时按钮置灰并提示。
- 点击「解除隔离」即代表操作员确认：该设备上的旧客户端直接操作已全部停止、旧协调器子进程已全部结束。确认前请人工核实。
- CLI 路径解析顺序：`DEVICE_LIBRARY_CLI` 环境变量 → `~/.local/bin/device-library` → `/opt/homebrew/bin/device-library` → `/usr/local/bin/device-library` → `PATH`。

## 构建与运行

```sh
cd macos/DeviceLibraryMenuBar
swift build                      # 编译（需要 macOS 13+ SDK）
swift run DeviceLibraryMenuBar   # 直接运行（菜单栏出现图标）
# 或运行已构建产物：.build/debug/DeviceLibraryMenuBar
```

在包目录中也可运行启动脚本 `./start.sh`；从其他工作目录可直接调用该脚本的路径。脚本只检查当前用户是否已有菜单栏图标或旧版菜单栏进程；已有实例时会提示并成功退出，不会停止或重建它。此检查不构成并发启动锁，两次同时启动仍可能发生竞态。需要应用代码更新时，先从菜单栏退出现有实例，再运行脚本。

脚本会在包目录前台执行 `swift run --disable-keychain --disable-netrc DeviceLibraryMenuBar`。首次运行或源代码改变后，Swift 可能需要编译；菜单栏应用退出前，启动命令会占用当前终端。如果进程查询失败或找不到 Swift，脚本会报告错误并返回非零状态。

也可以 `swift build -c release` 后把 `.build/release/DeviceLibraryMenuBar`、同目录的 `DeviceLibraryStatusItem` 和 `DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle` 一起拷到 `~/Applications` 之类的位置长期使用；如需开机自启，把它加入「系统设置 → 登录项」。

## 验证

本机只有 Command Line Tools（无 Xcode，缺 XCTest），因此解析与 reconcile 封装的验证放在独立可执行检查里：

```sh
swift run DeviceLibraryCoreChecks   # 20 项检查，全部通过退出码 0
```

覆盖：`devices list` / `doctor` 真实返回形状的 JSON 解析、异常分类、reconcile 的精确命令行构造（凭据文件 + 两项确认标志）、凭据缺失时在调用 CLI 前拒绝、协调器拒绝/CLI 崩溃/观测未完成的错误呈现。

### 双进程原型的内存实测

2026-12-09 在同一台 Mac 上对比 `75b7a60` 与双进程版本。两版使用相同的五设备 CLI 测试数据和 Release 构建，每版启动三个独立实例，分别取三轮物理内存占用（`proc_pid_rusage` 的 `ri_phys_footprint`）中位数。展开时对同一轮的常驻进程和面板进程求和，再取中位数。统计范围为菜单栏应用自身。

| 场景 | 单进程 | 双进程 |
| --- | ---: | ---: |
| 首次打开前 | 14.38 MiB | 14.33 MiB |
| 面板展开 | 25.86 MiB | 38.86 MiB |
| 面板关闭 | 25.28 MiB | 15.00 MiB |

后台验收通过测试 CLI 记录请求。在面板中手动刷新后提交一次解除隔离，随即关闭面板，确认操作完成；随后将测试设备重新标为异常，等下一次 30 秒刷新，确认状态栏图标变化且面板进程没有启动。中英文版五设备面板分别与单进程截图逐像素比较一致。

### 轻量图标和 Rust 协调器的合计内存

2026-12-09 对比 `6364afc` 与状态摘要版本。两边均运行实际的 Release 图标程序、Rust CLI 和 Rust 协调器，使用独立账本及五台模拟注册设备。每版启动三个独立实例，交错启动，打开面板一次再关闭，确认面板子进程消失。等待一次 30 秒后台刷新完成后，用 macOS `proc_pid_rusage` 对两个常驻 PID 同时采样七次。下面列出各轮中位数，单位 MiB。

| 轮次 | 原图标 | 原协调器 | 原合计 | 新图标 | 新协调器 | 新合计 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 14.80 | 2.67 | 17.47 | 14.64 | 2.72 | 17.36 |
| 2 | 15.05 | 2.73 | 17.78 | 14.86 | 2.64 | 17.50 |
| 3 | 14.88 | 2.75 | 17.63 | 14.78 | 2.56 | 17.34 |

三轮合计中位数从 17.63 MiB 降至 17.36 MiB，两组范围部分重叠。收起后的每次轮询从 `devices list` 和 `doctor` 两次调用减为一次 `menu-status`。测量范围为图标和协调器两个常驻进程，临时 CLI、WindowServer、Android/SSH 进程及展开的面板不计入。

停服验收在同一独立账本上执行。面板收起后停止 Rust 协调器，下一轮自动刷新出现圆形叹号；用原账本重启后，下一轮恢复叠方块。随后制造设备异常，图标切换为警告三角。三次切换均未启动面板。中英文五设备面板的窗口尺寸、可访问性文本、控件和相对位置与改前一致；动态毛玻璃截图存在少量颜色差异。另已通过手动刷新、解除隔离后立即收起、重开和退出测试。

## 限制

- 仅管理当前主机的设备库实例；不访问任何远端。
- 只暴露读取与 reconcile；注册、退役、删除等仍走 CLI。
- reconcile 是否成功由协调器决定（例如存在进行中的操作时会被拒绝），应用如实显示拒绝原因。
- 支持 macOS 13 及以上版本。

## 构建 macOS 预览包

从仓库根目录运行 `./macos/package-preview.sh`。需要 Xcode Command Line Tools、SwiftPM，以及已经添加 Apple Silicon 和 Intel Darwin 目标的 Rust 工具链。产物位于 `dist/`，包含通用 DMG 和 SHA-256 校验文件。该脚本使用临时签名；发布的预览包没有 Apple 公证。

首次打开时，如果已有协调器可用，向导直接连接它。新安装会在当前用户的 LaunchAgents 中创建 `org.devicelibrary.coordinator.plist`，使用同一用户的私有运行目录和账本。服务再次启动时沿用清单所记录的数据目录。菜单栏收起或退出后，协调器仍能响应 agent 借还。

发布包的图形验收、复跑命令及实机结果见 [macOS 发布包验收](../tests/README.md)。
