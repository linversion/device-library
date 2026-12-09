"""macOS only. Run cargo build --release && python3 bench.py from this directory."""
import contextlib
import ctypes
import json
import re
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from python_minimal import read_devices

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BIN = HERE / "target/release"
SQL = (HERE / "devices.sql").read_text()
REQUEST = {"command": "devices", "args": {}, "credential": ""}


def rpc(directory, request=REQUEST):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(5)
        stream.connect(str(directory / "coordinator.sock"))
        stream.sendall(json.dumps(request).encode() + b"\n")
        reply = json.loads(stream.makefile("rb").readline())
    assert reply["ok"], reply.get("reason")
    return reply


@contextlib.contextmanager
def running(command, directory):
    with subprocess.Popen(command, cwd=ROOT) as proc:
        try:
            for _ in range(500):
                if proc.poll() is not None:
                    raise RuntimeError(f"service exited: {proc.returncode}")
                if (directory / "coordinator.sock").exists():
                    break
                time.sleep(.01)
            else:
                raise TimeoutError(command)
            yield proc
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class Usage(ctypes.Structure):
    # Darwin sys/resource.h, rusage_info_v2 (UUID followed by 18 uint64s).
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("counters", ctypes.c_uint64 * 18)]


proc_usage = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pid_rusage
proc_usage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(Usage)]


def footprint(pid):
    usage = Usage()
    if proc_usage(pid, 2, ctypes.byref(usage)) != 0:
        raise OSError(ctypes.get_errno())
    return usage.counters[7]


def warm_and_measure(proc, directory):
    for _ in range(100):
        rpc(directory)
    time.sleep(.2)
    return footprint(proc.pid)


def run_round(root):
    runtime = root / "full"
    data = root / "db"
    fixture = root / "fake.json"
    fixture.write_text("{}")
    cmd = [sys.executable, "-m", "device_library", "--test-runtime", str(runtime)]
    samples = {}
    with running(cmd + ["serve", "--init", "--data-dir", str(data), "--fake-fixture", str(fixture)], runtime) as full:
        token = (runtime / "operator.credential").read_text().strip()
        for i in range(5):
            name = f"sample{i}"
            spec = dict(avd_name=name, avd_path=name, avd_identity=name, sdk_root=name, capabilities={"api":"35"})
            rpc(runtime, dict(command="register", credential=token, args=dict(kind="emulator", alias=name, spec=spec)))
        samples["full Python coordinator"] = [warm_and_measure(full, runtime)]
        expected = rpc(runtime)
        rust_reply = json.loads(subprocess.check_output([BIN / "client", runtime / "coordinator.sock"]))
        assert [d["id"] for d in rust_reply["result"]["devices"]] == [d["id"] for d in expected["result"]["devices"]]
        # Take a consistent SQLite copy matching the live coordinator response.
        snapshot = root / "snapshot.sqlite3"
        for _ in range(10):
            expected = rpc(runtime)
            with sqlite3.connect(data / "ledger.sqlite3") as source, sqlite3.connect(snapshot) as target:
                source.backup(target)
                target.row_factory = sqlite3.Row
                if read_devices(target) == expected["result"]["devices"]:
                    break
        else:
            raise RuntimeError("snapshot changed during capture")
    for name in ("Rust", "Python"):
        directory = root / name
        directory.mkdir(mode=0o700)
        (directory / "ledger.sqlite3").symlink_to(snapshot)
        (directory / "library.json").write_text('{"test":true}')
        (directory / "prototype.json").write_text(json.dumps(dict(
            library_id=expected["library_id"],epoch=expected["epoch"],complete=expected["result"]["inventory_complete"])))
        command = [BIN / "coordinator", directory] if name == "Rust" else [sys.executable, HERE / "python_minimal.py", directory]
        with running(command, directory) as service:
            assert rpc(directory) == expected
            samples[f"minimal {name} coordinator"] = [warm_and_measure(service, directory)]
            if name == "Rust":
                for i in range(8):
                    for label in (("Python","Rust") if i%2 else ("Rust","Python")):
                        client = [BIN / "client", directory / "coordinator.sock"] if label == "Rust" else [
                            sys.executable,"-m","device_library","--test-runtime",directory,"devices","list"]
                        run = subprocess.run(["/usr/bin/time","-l",*client], cwd=ROOT, capture_output=True, check=True)
                        assert json.loads(run.stdout) == expected
                        peak = int(re.search(rb"(\d+)\s+peak memory footprint",run.stderr)[1])
                        if i:  # first invocation warms filesystem caches
                            samples.setdefault(f"{label} CLI peak",[]).append(peak)
    return samples


if __name__ == "__main__":
    combined = {}
    for _ in range(3):
        with tempfile.TemporaryDirectory(dir="/tmp",prefix="dlrs-") as scratch:
            for key, values in run_round(Path(scratch)).items():
                combined.setdefault(key,[]).extend(values)
    for key, values in combined.items():
        mib = [v / 2**20 for v in values]
        print(f"{key}: median {statistics.median(mib):.3f} MiB, range {min(mib):.3f}–{max(mib):.3f}, n={len(mib)}")
