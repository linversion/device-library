"""macOS physical footprint of the Rust coordinator and the devices list command."""
import contextlib
import ctypes
import re
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from fixture_socket import rpc

ROOT = Path(__file__).resolve().parents[2]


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
        rpc(directory, "devices")
    time.sleep(.2)
    return footprint(proc.pid)


def measure(command):
    steady, peaks = [], []
    for _ in range(3):
        with tempfile.TemporaryDirectory(dir='/tmp', prefix='dl-measure-') as tmp:
            base = Path(tmp)
            runtime = base / 'r'
            fixture = base / 'fixture.json'
            fixture.write_text('{}')
            args = [*command, '--test-runtime', runtime]
            serve = [*args, 'serve', '--init', '--data-dir', base / 'data', '--fake-fixture', fixture]
            with running(serve, runtime) as proc:
                admin = (runtime / 'operator.credential').read_text().strip()
                for n in range(5):
                    name = f'measure{n}'
                    spec = dict.fromkeys(['avd_name', 'avd_path', 'avd_identity', 'sdk_root'], name)
                    reply = rpc(runtime, "register", dict(kind="emulator", alias=name, spec=spec), admin)
                    assert reply["ok"], reply
                assert len(rpc(runtime, 'devices')['result']['devices']) == 5
                steady.append(warm_and_measure(proc, runtime) / 2**20)
                for n in range(4):
                    sample = subprocess.run(['/usr/bin/time', '-l', *args, 'devices', 'list'],
                                            cwd=ROOT, check=True, capture_output=True)
                    if n:
                        match = re.search(rb'(\d+)\s+peak memory footprint', sample.stderr)
                        peaks.append(int(match[1]) / 2**20)
    return statistics.median(steady), statistics.median(peaks)


if __name__ == '__main__':
    server, client = measure([ROOT / 'rust/target/release/device-library'])
    print(f'Rust: coordinator {server:.3f} MiB (n=3), CLI peak {client:.3f} MiB (n=9)')
