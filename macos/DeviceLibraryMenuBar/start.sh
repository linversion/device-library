#!/bin/bash
set -u

APP_NAME='DeviceLibraryMenuBar'

if ! command -v pgrep >/dev/null 2>&1; then
    printf '%s\n' '错误：找不到 pgrep，无法检查菜单栏程序是否已运行。' >&2
    exit 127
fi

pgrep -u "$UID" -x "DeviceLibraryStatusItem|DeviceLibraryMenuBar" >/dev/null
process_status=$?
if [ "$process_status" -eq 0 ]; then
    printf '%s\n' "$APP_NAME 已在运行。需要应用代码更新时，请先从菜单栏退出现有进程。"
    exit 0
elif [ "$process_status" -ne 1 ]; then
    printf '错误：检查 %s 进程失败（pgrep 退出码 %s）。\n' "$APP_NAME" "$process_status" >&2
    exit "$process_status"
fi

if ! command -v swift >/dev/null 2>&1; then
    printf '%s\n' '错误：找不到 Swift。请安装支持 macOS 13+ 的 Swift 后重试。' >&2
    exit 127
fi

script_dir=$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd
) || {
    printf '%s\n' '错误：无法定位 DeviceLibraryMenuBar 包目录。' >&2
    exit 1
}

cd -- "$script_dir" || {
    printf '%s\n' '错误：无法进入 DeviceLibraryMenuBar 包目录。' >&2
    exit 1
}

exec swift run --disable-keychain --disable-netrc DeviceLibraryMenuBar
