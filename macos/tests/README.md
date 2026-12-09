# macOS 发布包验收

这个脚本验收下载到本地的 DMG。它打开真正的首次配置窗口，通过 macOS 辅助功能点「添加」和「完成」，随后通过包内安装的 CLI 借还设备。运行平台为 macOS，使用 Python 3、Command Line Tools、已解锁的图形会话和允许驱动界面的终端。

## 复跑

1. 连接**一台**已授权 USB 调试的安卓真机。准备一个能在这台 Mac 上启动的 API 35 AVD，Android SDK 中应已有它使用的系统镜像、Emulator 和 Platform-Tools。脚本只复制 AVD 的配置文件，在临时目录中创建测试模拟器。
2. 从 [v0.1.17-preview.1 的发布页](https://github.com/linversion/device-library/releases/tag/v0.1.17-preview.1) 下载 DMG。这是未经 Apple 公证的预览包。保持桌面解锁，保证设备池空闲，并在测试期间暂停其他借用入口。脚本检查未关闭租约、排队请求和未解决操作，在空闲时短暂停用已安装的协调器，结束时恢复。请在本地开发机上运行。
3. 在仓库根目录执行以下命令，按实际情况替换手机型号和 AVD 路径。

```sh
caffeinate -diu python3 -u macos/tests/release_acceptance.py \
  "$HOME/Downloads/Device-Library-macOS-universal.dmg" \
  --phone "Pixel 7" \
  --avd-config "$HOME/.android/avd/AOSP_ROOT_API35.avd/config.ini"
```

加上 `--preflight` 可只验证输入文件、DMG 的 SHA-256、磁盘映像和辅助功能工具的编译。SDK 默认位于 `~/Library/Android/sdk`，其他位置用 `--sdk` 指定。脚本默认固定到本页记录的发布包哈希，验收其他版本时用 `--sha256` 指定相应发布值。若需下载 Android CLI，请保持 Google 下载服务可达。若系统提示权限，先在「隐私与安全性 → 辅助功能」授权用于运行验收的终端。

## 通过条件

- 在新的临时 HOME、空应用目录和空账本中安装 DMG，首次配置窗口能发现目标手机和测试 AVD。
- 两次点击「添加」均使界面和账本出现相应记录。点击「完成」一次后，本轮创建 `setup-complete`，配置进程退出。窗口关闭可能使 AXPress 的回执丢失，验收以这两个结果为准。
- 手机和冷启动模拟器各得到可用租约，显式归还后状态为 `closed`。随后通过独立的短租约验证属主退出回收，关闭测试模拟器。
- 从图形登记到最后一次回收，测试协调器的 PID、启动时间和 epoch 相同。结束时没有未关闭的租约或待处理操作。若本轮暂停了原协调器，其 `doctor` 必须再次成功。

脚本会打印独立 HOME 的路径，保留账本供复核。只有测试结束且测试模拟器已退出后，才可清理本轮生成的临时目录。已有用户的 Android SDK、USB 调试授权和 macOS 图形会话在本次验收范围内复用。

## 发布实测记录

2026-12-09 在 Apple Silicon Mac 验收 GitHub 预览包 **v0.1.17-preview.1**，发布提交为 `5ee5e02`。DMG SHA-256 为 `a3fa98b38871457f090ef90aa91d35d9c67cc05e2fb36f42cd45eeac4a1e53eb`。

| 项目 | 实测结果 |
| --- | --- |
| 首次配置 | 从空账本开始，在界面下载 Android CLI，依次添加 Pixel 7 和 SetupPreview_API35。点击「完成」后标记生成，配置进程退出。 |
| Pixel 7 真机 | CLI 借用得到可用租约，归还后为 closed。 |
| 本地 API 35 模拟器 | 冷启动后借用成功，归还后为 closed。测试后的属主退出回收成功。 |
| 协调器连续性 | 开始和结束均为 PID 53645，启动时间 21:39:38（北京时间），epoch 均为 `7e613b4f02387dc5d5a333c7328dee33`。 |
| 清理 | 未关闭租约数为 0，无待处理工作，原协调器恢复并报告 normal。 |

这次实机验收覆盖 Apple Silicon、本地 USB 真机和本地模拟器。Intel Mac 和远程设备需要单独验收。

同日将脚本移入仓库后，从同一 DMG 和另一份空 HOME 完整复跑通过。两台设备均在界面添加并经 CLI 借还，PID `75894`、启动时间 21:57:30 和 epoch `c2c191a27c48e09aa43579310a25e9a2` 在首末检查一致。全部租约关闭，正式协调器恢复。

## 远程 Mac 图形登记与借还

在已解锁的 macOS 图形会话运行以下命令。测试使用一份包含远程向导的 DMG，复用当前用户的 SSH 登录授权和 Android Platform-Tools。如果 macOS 显示设备库的「查找本地网络中的设备」提示，点「允许」。正式库里需要已有一个可借、在线的同名远程 AVD，供脚本独立核对 SSH 指纹和 AVD 身份。脚本在正式协调器空闲时短暂接管，结束后恢复。

```sh
python3 macos/tests/remote_acceptance.py dist/Device-Library-remote-mac-preview.dmg --alias Android_13_Light
```

脚本从空账本启动，跳过首次配置，从菜单栏重新进入向导，核对主机指纹并点击添加。随后通过 DMG 内的 CLI 借还，检查专用 ADB 通道关闭，并等待归还后采集的新观测。仅当远程模拟器仍在线、可借且实例标识与借用前相同，验收才算通过。

2026-12-09 在 Apple Silicon Mac 使用本地未公证通用预览包完成上述流程。DMG SHA-256 为 `135db00b086815e2696cea7390ba1d32cc2187b335a961c470d57140666dc71e`。从菜单栏登记 Android_13_Light 后，CLI 借还成功，账本中一个租约为 closed、两个操作均为 completed。专用转发和本地 ADB server 端口均已关闭。归还后重新通过 SSH 探测，实例标识仍为 `darwin:65726:1796801748:616708`。测试协调器未重启，正式协调器恢复后同样报告该实例在线、可借。本次复用了已有 SSH 授权。
