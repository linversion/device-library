"""Regression: emulator start must outlive cold boots and never orphan qemu.

`android emulator start` returns only when the emulator is fully started and
ready to use, so cold starts exceed the default 90s command timeout. A timed
out start must also kill the whole process group: an orphaned qemu keeps
occupying the host process inventory and makes pool capacity untrustworthy.
"""
import os
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from device_library.adapter import AndroidAdapter, ObservationError, avd_identity


class EmulatorStartTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.avd = self.root / 'Test.avd'
        self.avd.mkdir()
        (self.avd / 'config.ini').write_text('AvdId=Test\n')
        (self.root / 'Test.ini').write_text(f'path={self.avd}\n')
        self.device = {'id': 'dev1', 'kind': 'emulator', 'spec': {
            'avd_name': 'Test', 'avd_path': str(self.avd),
            'avd_identity': avd_identity(self.avd), 'sdk_root': '/sdk'}}

    def tearDown(self):
        self.temp.cleanup()

    def test_start_passes_extended_timeout_to_real_runner(self):
        calls = []
        def spy(args, timeout=90):
            calls.append((args, timeout))
            return ''
        with patch.object(AndroidAdapter, '_run', staticmethod(spy)):
            AndroidAdapter().start(self.device)
        starts = [timeout for args, timeout in calls
                  if 'emulator' in args and 'start' in args]
        self.assertEqual(len(starts), 1)
        self.assertGreater(starts[0], 90)

    def test_run_starts_subprocess_in_own_process_group(self):
        captured = {}
        class FakePopen:
            def __init__(self, args, **kwargs):
                captured.update(kwargs)
                self.returncode = 0
            def communicate(self, timeout=None):
                captured['timeout'] = timeout
                return ('out', '')
        with patch('device_library.adapter.subprocess.Popen', FakePopen):
            self.assertEqual(AndroidAdapter._run(['true']), 'out')
        self.assertTrue(captured.get('start_new_session'))

    def test_run_timeout_kills_whole_process_group(self):
        # The grandchild stands in for qemu: with plain subprocess.run only the
        # direct child is killed on timeout and the grandchild is orphaned.
        pidfile = self.root / 'grandchild.pid'
        began = time.monotonic()
        with self.assertRaises(ObservationError):
            AndroidAdapter._run(
                ['sh', '-c', f'sleep 30 & echo $! > "{pidfile}"; wait'], timeout=0.5)
        self.assertLess(time.monotonic() - began, 15)
        grandchild = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f'grandchild process {grandchild} orphaned after timeout')


if __name__ == '__main__':
    unittest.main()
