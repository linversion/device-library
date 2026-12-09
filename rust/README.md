# Native CLI and prototype coordinator

Build from this directory with `cargo build --release --locked`. The executable is `target/release/device-library`. The CLI speaks the existing newline-delimited Unix socket protocol. With no test runtime specified, client commands use the same operator and borrower credential conventions and endpoint as the installed device library.

The native coordinator supports registered physical Android devices, local Android Virtual Devices and running emulators on remote Macs. It persists requests, leases, fences and operations in the existing SQLite ledger. `serve --data-dir DIR` uses the host adapter by default. Supply `--fake-fixture FILE` for deterministic socket tests.

On macOS, use `rust/build-macos.sh` from the repository root to build the CLI/coordinator and a universal SSH peer. Both Apple Darwin Rust targets, Xcode command-line tools, Android SDK platform tools, the Android CLI and OpenSSH are required for the full host setup. Keep `device-library-peer-universal` beside `device-library`. The coordinator streams the peer through a host-key-pinned SSH session and the peer removes its temporary executable after startup. The remote Mac must permit SSH, executable temporary files, process inspection and access to the registered AVD under the SSH account. Borrowing opens one dedicated ADB server and proxy, while returning closes the local endpoints and leaves the remote emulator running.

Use a single owner for the physical pool. For a test handover, wait for the incumbent queue, leases and operations to drain, stop the incumbent, and work on a private SQLite backup and runtime. Restore the incumbent after the test and check its doctor response. A test runtime using a fixture can run alongside the incumbent.

## Isolated coordinator

Run from the repository root in a shell on macOS.

```sh
runtime_root=$(mktemp -d /tmp/dl-native.XXXXXX)
echo '{}' > "$runtime_root/fixture.json"
rust/target/release/device-library --test-runtime "$runtime_root/run" serve \
  --init --data-dir "$runtime_root/data" --fake-fixture "$runtime_root/fixture.json"
```

For a restart use the same directories and fixture and omit `--init`. Client commands against this instance take `--test-runtime "$runtime_root/run"` before the subcommand. Operator commands also require `--credential-file "$runtime_root/run/operator.credential"`.

## Verification

From the repository root after the release build:

```sh
python3 rust/tests/socket_contract.py --native-server -v
python3 rust/tests/socket_contract.py -v
python3 rust/tests/footprint.py
```

The first suite runs the Rust CLI and Rust coordinator with fixtures. The second uses the same CLI with the repository's Python coordinator and exercises offline restore in Rust. Both use disposable ledgers. The footprint comparison uses five registered fixture devices per coordinator, three independent daemon runs, and nine measured CLI invocations per implementation on macOS. These measurements exclude Android and SSH children and the menu bar.

## Real-device acceptance on macOS

On 2026-12-09 the release binaries ran against a private copy of the registered pool after its incumbent coordinator drained. All three devices were borrowed with individual credentials through the Rust CLI and coordinator. The operator restored the installed service after the run.

| Device | Observed through the lease |
| --- | --- |
| Pixel 7 | Borrow, renew, read UI with sim-use, acknowledge the wake handoff, verify permission to resume, return closed. |
| Local AVD | Borrow from offline, cold boot, renew, read UI, terminate the registered borrower process, wait for automatic stop, verify offline and available, confirm closed return. |
| Remote AVD | Borrow the selected device, renew, read UI using the dedicated ADB socket, return, verify both local ports refuse connections and the same remote process birth remains online. In a second lease, kill the coordinator, verify both endpoints close, restart and return the fenced lease. |

System ANR button matching, ambiguity rejection and Android 15 lock-state parsing have unit coverage. A live System UI ANR did not occur in this run. The local emulator's sim-use bridge was updated to match the test client.

| macOS physical footprint (MiB) | Installed Python | Rust release |
| --- | ---: | ---: |
| CLI peak, seven inventory reads, median | 12.375 | 1.453 |
| Coordinator process after returns, seven samples, median | 19.360 | 4.079 |

The steady Rust local process tree with its remote observation SSH session used about 9.5 MiB. During the cooperative remote lease the median was 31.63 MiB across seven samples, including the coordinator, SSH processes, process guards and dedicated ADB. The remote Mac and emulator guest memory are outside these totals. CLI peaks were taken from macOS time -l; long-lived processes were sampled with proc_pid_rusage. The installed menu bar separately measured 24.78 MiB after restoring the original service.
