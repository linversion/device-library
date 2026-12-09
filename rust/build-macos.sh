#!/bin/sh
# Build the native coordinator and a peer that can run on either macOS architecture.
set -eu
cd "$(dirname "$0")"
cargo build --release --locked
for arch in aarch64 x86_64; do
    target="$arch-apple-darwin"
    cargo build --target "$target" --release --locked --bin device-library-peer
done
lipo -create target/aarch64-apple-darwin/release/device-library-peer \
    target/x86_64-apple-darwin/release/device-library-peer \
    -output target/release/device-library-peer-universal
codesign --force --sign - target/release/device-library-peer-universal
