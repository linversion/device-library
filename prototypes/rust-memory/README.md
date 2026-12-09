# Rust memory prototype

Question: how much physical memory does the device-list path need on this Mac? This experiment is isolated from the installed CLI, live coordinator and Android devices.

## Reproduce

On macOS with Rust, the macOS SDK, and Python 3.10+:

```sh
cargo build --release --locked && python3 bench.py
```

The benchmark launches the checkout's full Python coordinator against the fake adapter and registers five devices. It backs up the disposable SQLite ledger and compares the full device-list response against two read-only servers using the same snapshot, SQL, protocol and response fields. The Python CLI and Rust CLI both connect to the Rust server, parse the reply, and emit JSON. The benchmark checks every timed reply for equality, and checks the Rust client against the full Python server as well.

## Measured on Apple M1 Pro

macOS 26.6.2 arm64, Python 3.14.0, Rust 1.100.1 Release, system SQLite. CLI uses Darwin time's peak physical footprint (21 invocations per client, first invocation in each of three rounds discarded). Each coordinator handles 100 sequential list requests before sampling its process physical footprint via proc_pid_rusage (three independent process starts). Values in MiB.

| Process | Median | Range |
|---|---:|---:|
| Current Python CLI, devices list | 12.375 | 12.282–12.516 |
| Rust CLI, devices list only | 0.985 | 0.969–1.000 |
| Current Python coordinator, fake adapter | 16.313 | 16.188–16.407 |
| Minimal Python read-only coordinator | 8.938 | 8.625–9.016 |
| Minimal Rust read-only coordinator | 1.610 | 1.594–1.610 |

The matched server implementations are single-threaded and read only. The fixture has no claims or active leases. The full Python coordinator also runs its control and executor loops. A full Rust coordinator would still need scheduling, owner checks, lease transactions, fencing and crash recovery, concurrent requests, device I/O and remote operations. No full-featured Rust memory figure follows from this experiment.

Verdict: a native read-only client is a viable incremental option if frequent CLI peaks matter. At a single-host deployment scale the resident savings alone do not justify replacing the full coordinator. The minimal implementations already exceed a 100-fold reduction target relative to the current Python processes.
