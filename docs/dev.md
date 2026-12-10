# Developer guide

Building, testing and understanding the internals of the device library.

## Install and test without devices

```sh
cargo build --manifest-path rust/Cargo.toml --release --locked
cargo test --manifest-path rust/Cargo.toml --locked
python3 rust/tests/socket_contract.py -v
```

Run these commands from the repository root. The socket suite uses Python's standard library to launch the built Rust CLI and coordinator in a temporary directory. It exercises registration, borrowing, renewal, return, owner exit, restart, backup and offline restore with a fixture. The same binary provides both the CLI and the `serve` command.

## Fake runtime (test-runtime)

For an interactive fake-only demo, keep the runtime path short enough for Unix sockets (under 104 bytes including socket filename):

```sh
export PATH="$PWD/rust/target/release:$PATH"
demo=$(mktemp -d /tmp/dl-demo.XXXXXX)
printf '{}\n' > "$demo/fixture.json"
device-library --test-runtime "$demo/run" serve \
  --init --data-dir "$demo/data" --fake-fixture "$demo/fixture.json"
# In another terminal, set demo to the same temporary directory and use the same PATH:
device-library --test-runtime "$demo/run" doctor
device-library --test-runtime "$demo/run" \
  --credential-file "$demo/run/operator.credential" shutdown
```

`serve --test-runtime` requires `--fake-fixture`, and the inverse is also required.
A fake service cannot instantiate the real adapter, and client test endpoints require a fake manifest.
An alternate runtime cannot create another production device pool.
Do not reuse fixture data as a production ledger.

## Ledger and coordinator protocol

Short BEGIN IMMEDIATE transactions and unique request/device-occupancy constraints arbitrate lending.
The in-process state mutex is released around external commands; current operation, reservation and fence are rechecked before completion.
Maintenance is split: a bounded control loop (owner/expiry/queue transitions and durable intents) never invokes device tools, while executor workers run bounded device I/O — serial per device, parallel across devices, with emulator starts still globally serialized.
A failed control or executor loop is visible in doctor and refuses new borrows until restart.
Discovery snapshots are discarded if relevant device/claim/operation topology changed during observation.
Timeout/unknown outcomes preserve occupancy and quarantine instead of replaying an action.
Events carry UTC time and policy, and state transitions share their SQLite transaction.
Identity binding history and operation results preserve routing/recovery facts without full screen or logcat payloads.
Ordinary borrower actions remain unobserved.
Epoch/fence validation protects coordinator APIs and cannot intercept direct sim-use/adb actions.

Queue discipline is FIFO among earliest satisfiable requests; an impossible constraint does not block later compatible requests.
The emulator cap (validated `serve --emulator-capacity`, persisted in the ledger, default 3) includes starting, running, stopping/uncertain and foreign claims.
Unknown global emulator capacity blocks emulator loans and lifecycle verification; a corrupted registration or unreadable device identity quarantines only that device while healthy devices remain schedulable. External lifecycle tools can still violate the cooperative cap.

## Borrower-process ownership

The server captures the owner PID's kernel birth identity (macOS start time including microseconds; Linux boot ID and process
start ticks), so PID reuse counts as owner exit. The recorded `owner_process` is immutable for an idempotent request.
Maintenance checks the owner each cycle: a confirmed exit cancels an unallocated request and starts an emulator return; physical
devices stay quarantined with reason `borrower_process_exited`. Unreadable process information quarantines an active loan with
reason `borrower_process_unknown`. Pre-upgrade records without an owner advertise `automatic_return=unavailable_without_owner`.

## Adapter details

- Process discovery selects emulator executables before reading their AVD arguments; words inside unrelated command arguments do not count as emulator processes.
- Layout JSON is read from Android CLI's `--output` file because stdout can also contain instrumentation installation messages.
  `--no-idle` requests the current full tree without requiring a quiet UI; Android CLI 1.0.16261425 can exit successfully without
  writing output when continuous layout events prevent idle. After a missing output, layout is reobserved at most twice, one
  second apart, using fresh output paths; unreadable or invalid output fails immediately, and three missing outputs fail preparation.
- Emulator lifecycle is delegated to Android CLI: `android emulator start <avd>` blocks until the CLI reports
  the emulator fully ready, and `android emulator stop <serial>` completes shutdown. Starts inherit explicit
  `ANDROID_AVD_HOME` for the registered storage. SDK variables are not injected because they can redirect `android` to another binary.
  The start command has a 900-second timeout and uses the ordinary command runner's process-group cleanup on
  timeout. Startup output is discarded so inherited emulator streams cannot keep a capture pipe open after CLI exit.
  Device-library does not monitor startup logs, retry rendering failures, or issue snapshot-save commands.
  GPU and snapshot behavior belong to Android CLI and the AVD configuration. After the command returns,
  inventory observations wait for a uniquely associated transport, its AVD name and boot readiness before
  preparation and lending. Duplicate emulator transports leave capacity untrusted, even while offline.
- Pixel 7 `no-credential-wake` preparation first reads `dumpsys lock_settings` with a two-second timeout. A reported
  `CredentialType` other than `NONE` (or a nonzero `Quality` on older formats) returns structured
  `screen_credential_policy_conflict` before any wake action; the request fails terminally, its ungranted lease closes,
  and the device becomes available. If the lock-settings dump is unreadable or unrecognized, wake recovery still checks
  window policy for explicit `isKeyguardSecure=true`, `mKeyguardSecure=true` or `keyguardSecure=true` with a two-second
  timeout before WAKEUP or dismiss-keyguard. The remedy is to remove the credential manually and retry with a new request
  key, or change the registration policy. Otherwise wake recovery uses WAKEUP and dismiss-keyguard, then reobserves keyguard
  policy (at most two seconds and 21 reads, 100 ms apart) until explicit unlock evidence appears. Verification requires
  explicit `isStatusBarKeyguard`, `mShowingLockscreen`, `mKeyguardShowing` or `isKeyguardShowing=false` evidence without
  contradictory true/secure fields; on Android 15, absent those legacy fields, both `inputRestricted=false` and
  `dreaming=false` are required.
- Emulator ANR recovery accepts Android CLI JSON elements with package/packageName=`android`, resourceId=`android:id/aerr_close`,
  enabled=true and integer bounds (object or four-item array), plus system-process/System UI ANR text and a system ANR window
  from dumpsys. It clicks the observed bounds once and verifies the dialog cleared and device health responds. Unrecognized or
  localized formats fail closed; app-owned Close buttons and app ANRs are not clicked. No screenshots are collected by default.

## Acceptance status

Version 0.1 targets one host and one OS user.
The Rust unit and socket tests exercise the Unix protocol, lease lifecycle and selected adapter decisions with fixtures.
The real adapter has also passed register/start/borrow/renew/return/stop acceptance on an API 35 emulator and wake/borrow/renew/return
acceptance on a no-credential Android 15 Pixel 7.
Other Android CLI/process formats, locked Pixel 7 behavior, localized system ANR evidence, host resources for three emulators and
suspend behavior need separate live acceptance.
Multi-user/multi-host enforcement, malicious-client isolation, automatic clean baselines, external-process takeover, OS-service
installation and same-lease restart continuation are outside this release.
