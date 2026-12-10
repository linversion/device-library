#!/bin/bash
# Build a universal macOS preview for Finder installation.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
out=${1:-"$root/dist"}
mkdir -p "$out"
out=$(cd "$out" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app="$work/image/Device Library.app/Contents"
bin="$app/MacOS"
mkdir -p "$bin" "$app/Resources"
cd "$root/rust"
for target in aarch64 x86_64; do
    cargo build --locked --release --target "$target-apple-darwin"
done
for name in device-library device-library-peer; do
    dest=$name
    if [[ $name == device-library-peer ]]; then dest=device-library-peer-universal; fi
    lipo -create "target/aarch64-apple-darwin/release/$name" "target/x86_64-apple-darwin/release/$name" -output "$bin/$dest"
done
cd "$root/macos/DeviceLibraryMenuBar"
for arch in arm64 x86_64; do
    swift build -c release --triple "$arch-apple-macosx13.0" --product DeviceLibraryMenuBar
    path=$(swift build -c release --triple "$arch-apple-macosx13.0" --show-bin-path)
    for name in DeviceLibraryMenuBar DeviceLibraryStatusItem; do
        cp "$path/$name" "$work/$arch-$name"
    done
done
for name in DeviceLibraryMenuBar DeviceLibraryStatusItem; do
    lipo -create "$work/arm64-$name" "$work/x86_64-$name" -output "$bin/$name"
done
ditto "$path/DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle" "$app/Resources/DeviceLibraryMenuBar_DeviceLibraryMenuBar.bundle"
cp Info.plist "$app/"
cp Assets/AppIcon.icns "$app/Resources/"
cp "$root/macos/packaging/"* "$bin/"
for name in device-library device-library-peer-universal DeviceLibraryMenuBar; do
    codesign --force --sign - "$bin/$name"
done
codesign --force --deep --sign - "$app/.."
codesign --verify --deep --strict "$app/.."
ln -s /Applications "$work/image/Applications"
hdiutil create -ov -format UDZO -volname 'Device Library Preview' -srcfolder "$work/image" "$out/Device-Library-macOS-universal.dmg"
(cd "$out" && shasum -a 256 Device-Library-macOS-universal.dmg > SHA256SUMS)
