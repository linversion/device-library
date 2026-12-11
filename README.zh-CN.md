# device-library

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Rust](https://img.shields.io/badge/CLI%20%26%20coordinator-Rust-orange.svg)](rust/README.md)

**并行跑 Android 测试时，让每个任务独占一台设备。** 设备库给任务分配符合条件的空闲设备。都忙时，请求自动排队，有设备归还就接着跑。

[![演示预览：登录和购物车任务分到不同设备，第三个任务排队并接手归还的模拟器](docs/media/device-library-preview.gif)](docs/media/device-library-demo.mp4)

[观看 34 秒完整演示](docs/media/device-library-demo.mp4) · Pixel 7 真机与本地模拟器实录，中文旁白与画面说明。

macOS CLI 和协调器使用 Rust 实现。CLI 可从 macOS 应用安装，也可从源码构建。借用方用租约授予的显式 selector（设备序列号/AVD 名）**直接用自己的 sim-use（默认）或 adb** 操作设备；协调器只负责借出、容量核算、归还交接和受限恢复，永不代理你的操作。

## macOS 图形安装

1. 下载 [macOS 通用预览包](https://github.com/linversion/device-library/releases/download/v0.1.17-preview.1/Device-Library-macOS-universal.dmg)。此版本采用临时签名，**未经 Apple 公证**。如果系统拦截，核对下载来源后，可在「系统设置 → 隐私与安全性」选择「仍要打开」。
2. 打开 DMG，把 **Device Library** 拖入「应用程序」，再打开安装后的应用。首次配置窗口会启动本地协调器，或连接已有设备库。
3. 插入手机并在手机上允许 USB 调试，或先在 Android Studio 的设备管理器中创建 AVD。对要纳管的设备点「添加」，然后点「完成」。以后可以从菜单栏「添加设备」重新进入。

支持 macOS 13 及以上。请通过 Android Studio 的 SDK 管理器安装 Android SDK Platform-Tools；本地模拟器还需要 Android Emulator 和系统镜像。配置窗口可以从 Google 下载 Android CLI。默认 SDK 位置为 `~/Library/Android/sdk`。Agent 可直接调用 `~/.local/bin/device-library`；该路径上已有的 CLI 会保留。

当前源码构建支持图形向导。首次配置可点「添加远程 Mac」或直接点「完成」，以后可从菜单栏的「添加设备」进入。上方链接的 v0.1.17-preview.1 通过 CLI 登记远程设备。[远程 Mac 配置说明](docs/operator.md#adding-a-running-emulator-on-another-mac)

## 工作原理

1. **借用** —— `device-library borrow` 排队或激活一份 30 分钟租约，返回绑定你属主进程的独占操作 selector。
2. **直接操作** —— 拿着 selector 用自己的 sim-use 或 adb 驱动设备，协调器不经过手。
3. **归还** —— `device-library return LEASE_ID --stopped` 声明你的所有操作已停止并关闭租约。健康且在线的模拟器会继续保持可借用 30 分钟，匹配的下一个借用方可直接复用；超时仍空闲时才会关闭模拟器。
4. **故障安全** —— 每台主机一个协调器，SQLite 账本为唯一事实来源，epoch/lease fence 使过期租约失效。可信观测确认模拟器已离线且没有对应进程后，系统可自动解除隔离；`unknown` 操作持续未知超过 24 小时后，才不再阻挡自动解除。正在开机或在线、进程仍在、设备身份变化、来源不明或外来占用以及真机仍需运维确认；`prepared`、`running`、`waiting` 操作仍会阻挡自动解除。

## 从源码构建与使用 CLI

```sh
# 1. 安装
rustup target add aarch64-apple-darwin x86_64-apple-darwin
./rust/build-macos.sh
export PATH="$PWD/rust/target/release:$PATH"

# 2. 启动协调器（首次运行创建账本；设备注册见 docs/operator.md）
device-library serve --init

# 3. 借用（CLI 会从父进程链查找可验证的会话进程）
device-library --credential-file ./my-loan.credential borrow \
  --kind emulator --requires api=35 --borrower alice --session run-42 \
  --task "运行结账流程回归测试。" --request-key checkout-device --wait 60

# …… 用授予的 selector 直接操作设备 ……

# 4. 归还
device-library --credential-file ./my-loan.credential return LEASE_ID --reason done --stopped --wait 60
```

所有返回都是 JSON，含 `ok` 以及 `result` 或 `reason` 和退出码。完整命令列表见 `device-library -h`。

## 诚实的边界

- **合作式协调**：凭据、socket、数据库都是单 OS 用户的 0600 文件；这是协作客户端之间的仲裁，不是对恶意客户端的隔离。
- **单机、单用户**：0.1 版面向一台机器；多主机与多用户强制隔离不在范围内。
- **不是设备农场**：已登记的远程 Mac 可以通过 SSH 和专用 ADB 通道出借已运行的模拟器。
- **不是 UI 操作代理**：没有命令网关、测试执行器、点击/输入/截图封装或借用方进程管理。设备由你自己驱动，协调器只管谁在什么时间可以用哪台设备。

## 文档地图

- **借设备** —— [docs/borrowing.md](docs/borrowing.md)：三步借还流程、凭据文件规则、租约规则、属主绑定、恢复与退出码。
- **运维服务** —— [docs/operator.md](docs/operator.md)：运行 `serve`、注册/停用设备、隔离恢复、备份/还原与留存策略。
- **开发维护** —— [docs/dev.md](docs/dev.md)：测试套件、假运行时、账本/协调器协议、适配层内部与验收状态。

注：详细文档（docs/）目前仅有英文版本。

## 许可证

[MIT](LICENSE) —— Copyright (c) 2026 linversion
