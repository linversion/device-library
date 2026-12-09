# Native CLI and prototype coordinator

Build from this directory with `cargo build --release --locked`. The executable is `target/release/device-library`. The CLI speaks the existing newline-delimited Unix socket protocol. With no test runtime specified, client commands use the same operator and borrower credential conventions and endpoint as the installed device library.

The coordinator on this branch currently runs with an explicit JSON device fixture. It manages a real SQLite ledger in the original schema. The native production Android adapter, remote emulator SSH connection manager, and complete maintenance and failure handling are still outstanding. Keep the installed coordinator for real device operations.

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
