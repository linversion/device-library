"""macOS physical footprint of both coordinators and the devices list command."""
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'prototypes/rust-memory'))
import bench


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
            with bench.running(serve, runtime) as proc:
                admin = (runtime / 'operator.credential').read_text().strip()
                for n in range(5):
                    name = f'measure{n}'
                    spec = dict.fromkeys(['avd_name', 'avd_path', 'avd_identity', 'sdk_root'], name)
                    bench.rpc(runtime, dict(command='register', credential=admin,
                                            args=dict(kind='emulator', alias=name, spec=spec)))
                assert len(bench.rpc(runtime)['result']['devices']) == 5
                steady.append(bench.warm_and_measure(proc, runtime) / 2**20)
                for n in range(4):
                    sample = subprocess.run(['/usr/bin/time', '-l', *args, 'devices', 'list'],
                                            cwd=ROOT, check=True, capture_output=True)
                    if n:
                        match = re.search(rb'(\d+)\s+peak memory footprint', sample.stderr)
                        peaks.append(int(match[1]) / 2**20)
    return statistics.median(steady), statistics.median(peaks)


if __name__ == '__main__':
    for name, command in [('Python', [sys.executable, '-m', 'device_library']),
                          ('Rust', [ROOT / 'rust/target/release/device-library'])]:
        server, client = measure(command)
        print(f'{name}: coordinator {server:.3f} MiB (n=3), CLI peak {client:.3f} MiB (n=9)')
