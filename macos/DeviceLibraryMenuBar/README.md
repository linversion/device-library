# DeviceLibraryMenuBar

macOS 菜单栏常驻小应用，用来查看本机 device-library 协调器管理的设备状态，并对异常设备执行一键解除异常（reconcile）。

纯原生 Swift + SwiftUI（`MenuBarExtra`），不引入任何第三方依赖，也不维护任何自己的状态——所有数据都来自本机 `device-library` CLI 的 JSON 输出。

## 功能

- 菜单栏图标反映总体状态：正常（叠放设备图标）、有异常设备（红色警告三角）、服务不可达/降级（感叹号圆圈）。
- 点击图标展开设备列表：每台设备显示名称、类型（模拟器/真机）、状态（可用/被借用/被隔离/离线/准备中/归还中）、在线情况与序列号、API level。
- 每台设备旁显示借用时填写的用途标签（`borrow --task`，来自协调器 claims 中透出的 `task` 字段）：正在做啥一眼可见；未填写时显示「未标注」。
- 异常设备（被隔离或租约需要人工介入）高亮显示，并给出最近异常原因（租约 attention 记录或协调器的隔离原因）。
- 异常设备上提供「解除隔离」按钮：点击即调用设备库正式操作员命令，并回读结果显示成功/失败原因；成功后自动刷新列表。
- 手动刷新按钮 + 每 30 秒自动刷新。

## 数据来源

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

在包目录中也可运行启动脚本 `./start.sh`；从其他工作目录可直接调用该脚本的路径。脚本只检查当前用户是否已有 `DeviceLibraryMenuBar` 进程；已有实例时会提示并成功退出，不会停止或重建它。此检查不构成并发启动锁，两次同时启动仍可能发生竞态。需要应用代码更新时，先从菜单栏退出现有实例，再运行脚本。

脚本会在包目录前台执行 `swift run --disable-keychain --disable-netrc DeviceLibraryMenuBar`。首次运行或源代码改变后，Swift 可能需要编译；菜单栏应用退出前，启动命令会占用当前终端。如果进程查询失败或找不到 Swift，脚本会报告错误并返回非零状态。

也可以 `swift build -c release` 后把 `.build/release/DeviceLibraryMenuBar` 和同目录的 `DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle` 一起拷到 `~/Applications` 之类的位置长期使用；如需开机自启，把它加入「系统设置 → 登录项」。

## 验证

本机只有 Command Line Tools（无 Xcode，缺 XCTest），因此解析与 reconcile 封装的验证放在独立可执行检查里：

```sh
swift run DeviceLibraryCoreChecks   # 20 项检查，全部通过退出码 0
```

覆盖：`devices list` / `doctor` 真实返回形状的 JSON 解析、异常分类、reconcile 的精确命令行构造（凭据文件 + 两项确认标志）、凭据缺失时在调用 CLI 前拒绝、协调器拒绝/CLI 崩溃/观测未完成的错误呈现。

## 限制

- 仅管理当前主机的设备库实例；不访问任何远端。
- 只暴露读取与 reconcile；注册、退役、删除等仍走 CLI。
- reconcile 是否成功由协调器决定（例如存在进行中的操作时会被拒绝），应用如实显示拒绝原因。
- `MenuBarExtra` 需要 macOS 13+。
