# device-library

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Rust](https://img.shields.io/badge/CLI%20%26%20coordinator-Rust-orange.svg)](rust/README.md)

English | [中文](README.zh-CN.md)

**Run Android tests in parallel without two jobs driving the same screen.** Each job borrows an available device. When every matching device is busy, the request waits and picks up the next one returned.

[![Demo preview showing two jobs on separate Android devices and a third waiting for the emulator](docs/media/device-library-preview-en.gif)](docs/media/device-library-demo-en.mp4)

[Watch the 36-second demo](docs/media/device-library-demo-en.mp4) · Recorded on a Pixel 7 and a local Android emulator. English narration and captions.

The macOS CLI and coordinator are implemented in Rust. Install the CLI from the macOS app or build it from source.
Borrowers operate devices **directly with sim-use (default) or adb**, using the explicit selector granted by an active lease. The coordinator provides lending, capacity accounting, return handshakes and narrowly scoped recovery.

## Install on macOS

1. Download the [universal macOS preview](https://github.com/linversion/device-library/releases/download/v0.1.17-preview.1/Device-Library-macOS-universal.dmg). This preview is ad-hoc signed and **not notarized**. If Gatekeeper blocks it, review the download and use **System Settings → Privacy & Security → Open Anyway** if you trust it.
2. Open the DMG, drag **Device Library** to Applications, then launch that copy. The setup window starts the local coordinator or connects to your existing library.
3. Connect a USB phone and accept its USB debugging prompt, or create an AVD in Android Studio's Device Manager. Click **Add** beside each device, then **Done**. Reopen **Add devices** from the menu bar at any time.

Requires macOS 13+ and Android SDK Platform-Tools. For local emulators, install the Android Emulator component and a system image in Android Studio. Setup can download Google's Android CLI. The default SDK location is `~/Library/Android/sdk`. Agents can invoke `~/.local/bin/device-library` directly. Setup preserves an existing CLI at that location.

In builds from this checkout, choose **Add devices → Add remote Mac** during setup or later from the menu bar. The linked v0.1.17-preview.1 release supports remote enrollment through the operator CLI. [Remote Mac setup](docs/operator.md#adding-a-running-emulator-on-another-mac)

## How it works

1. **Borrow** — `device-library borrow` queues or activates a 30-minute lease and returns an exclusive operation selector (the device serial/avd name) bound to your owner process.
2. **Work directly** — drive the device with your own sim-use or adb using that selector. The coordinator never proxies your actions.
3. **Return** — `device-library return LEASE_ID --stopped` attests all your actions stopped and closes the lease. A healthy online emulator stays available and warm for 30 minutes so the next matching borrower can reuse it; an idle emulator is stopped after that window.
4. **Fail safe** — one coordinator per host, a SQLite ledger as the source of truth, and epoch/lease fences that invalidate stale loans. A trusted observation can automatically release an offline emulator after confirming no process remains; an `unknown` operation stops blocking this release only after it has remained unknown for more than 24 hours. Booting or online emulators, live processes, identity changes, unknown/foreign occupancy and physical devices still require operator confirmation; `prepared`, `running` and `waiting` operations continue to block automatic release.

## Build from source and use the CLI

```sh
# 1. Install
rustup target add aarch64-apple-darwin x86_64-apple-darwin
./rust/build-macos.sh
export PATH="$PWD/rust/target/release:$PATH"

# 2. Start the coordinator (first run creates the ledger; register devices per docs/operator.md)
device-library serve --init

# 3. Borrow (the CLI finds a verifiable session process in its parent chain)
device-library --credential-file ./my-loan.credential borrow \
  --kind emulator --requires api=35 --borrower alice --session run-42 \
  --task "Run checkout flow regression tests." --request-key checkout-device --wait 60

# ... work on the device directly with sim-use or adb using the granted selector ...

# 4. Return
device-library --credential-file ./my-loan.credential return LEASE_ID --reason done --stopped --wait 60
```

All replies are JSON with `ok`, plus `result` or `reason` and an exit code. Run `device-library -h` for the full command list.

## Honest boundaries

- **Cooperative coordination.** Credentials, socket and DB are mode-0600 files owned by one OS user; this is arbitration among cooperating clients, not isolation against malicious ones.
- **One host, one OS user.** Version 0.1 targets a single machine; multi-host and multi-user enforcement are out of scope.
- **Not a device farm.** The coordinator can also lend an already-running emulator on a registered remote Mac through SSH and a dedicated ADB server.
- **Not a UI-action proxy.** There is no command gateway, test runner, click/input/screenshot wrapper or borrower-process manager. You drive the device yourself; the coordinator only manages who may use which device, and for how long.

## Documentation map

- **Borrowing a device** — [docs/borrowing.md](docs/borrowing.md): the three-command loan flow, credential-file rules, lease rules, owner binding, recovery and exit codes.
- **Operating the service** — [docs/operator.md](docs/operator.md): running `serve`, registering/retiring devices, quarantine reconciliation, backup/restore and retention.
- **Developing or maintaining** — [docs/dev.md](docs/dev.md): test suite, fake runtime, ledger/coordinator protocol, adapter internals and acceptance status.

## License

[MIT](LICENSE) — Copyright (c) 2026 linversion
