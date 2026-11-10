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

    def test_start_passes_extended_timeout_and_log_file_to_watched_spawn(self):
        with patch.object(AndroidAdapter, '_start_watched', autospec=True,
                          return_value='ready') as watch:
            AndroidAdapter().start(self.device)
        self.assertEqual(watch.call_count, 1)
        command, avd_name, log = watch.call_args.args[1:4]
        timeout = watch.call_args.kwargs['timeout']
        self.assertGreater(timeout, 90)
        self.assertEqual(avd_name, 'Test')
        self.assertEqual(command[-8:], ['-avd', 'Test', '-gpu', 'swiftshader_indirect', '-snapshot', 'default', '-no-snapshot-save', 'false'])
        self.assertTrue(command[-9].endswith('/sdk/emulator/emulator'))
        # qemu output must not be piped: start redirects it to a log file.
        self.assertEqual(log.name, 'emulator-start-Test.log')
        self.assertEqual(log.parent.name, '.device-library-runtime')

    def test_run_with_log_redirects_output_to_file_not_pipe(self):
        log = self.root / 'out.log'
        AndroidAdapter._run(['sh', '-c', 'echo to-stdout; echo to-stderr >&2'], log=log)
        content = log.read_text()
        self.assertIn('to-stdout', content)
        self.assertIn('to-stderr', content)
        # Append mode: a second run adds to the same file rather than truncating.
        AndroidAdapter._run(['sh', '-c', 'echo second'], log=log)
        self.assertIn('to-stdout', log.read_text())
        self.assertIn('second', log.read_text())

    def test_run_with_log_uses_file_stream_and_keeps_process_group(self):
        captured = {}
        class FakePopen:
            def __init__(self, args, **kwargs):
                captured.update(kwargs)
                self.returncode = 0
            def communicate(self, timeout=None):
                captured['timeout'] = timeout
                return (None, None)
        log = self.root / 'fake.log'
        with patch('device_library.adapter.subprocess.Popen', FakePopen):
            AndroidAdapter._run(['true'], timeout=5, log=log)
        import subprocess
        self.assertNotEqual(captured.get('stdout'), subprocess.PIPE)
        self.assertEqual(captured.get('stderr'), subprocess.STDOUT)
        self.assertTrue(hasattr(captured.get('stdout'), 'write'))
        self.assertTrue(captured.get('start_new_session'))

    def test_run_with_log_timeout_kills_whole_process_group(self):
        pidfile = self.root / 'grandchild-log.pid'
        log = self.root / 'timeout.log'
        with self.assertRaises(ObservationError):
            AndroidAdapter._run(
                ['sh', '-c', f'sleep 30 & echo $! > "{pidfile}"; wait'],
                timeout=0.5, log=log)
        grandchild = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f'grandchild process {grandchild} orphaned after timeout')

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
