"""Regression: emulator start must outlive cold boots and never orphan qemu.

`android emulator start` returns only when the emulator is fully started and
ready to use, so cold starts exceed the default 90s command timeout. A timed
out start must also kill the whole process group: an orphaned qemu keeps
occupying the host process inventory and makes pool capacity untrustworthy.
"""
import os
import subprocess
import time
from pathlib import Path
import tempfile
import threading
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

    def test_start_waits_for_android_cli_with_extended_timeout(self):
        # Patching the process boundary exercises the production path too.
        captured = {}
        class FakePopen:
            def __init__(self, args, **kwargs):
                captured['args'] = args
                captured.update(kwargs)
                self.returncode = 0
                self.stdout = self.stderr = None
            def communicate(self, timeout=None):
                captured['timeout'] = timeout
                return ('Emulator ready', '')
        with patch('device_library.adapter.subprocess.Popen', FakePopen):
            AndroidAdapter().start(self.device)
        self.assertEqual(captured['timeout'], 900)
        self.assertEqual(captured['stdout'], subprocess.DEVNULL)
        self.assertEqual(captured['stderr'], subprocess.DEVNULL)
        self.assertEqual(captured['args'], [
            '/usr/bin/env', 'ANDROID_AVD_HOME=' + str(self.root),
            'ANDROID_HOME=/sdk', 'ANDROID_SDK_ROOT=/sdk',
            'android', 'emulator', 'start', 'Test'])

    def test_start_returns_only_after_cli_finishes(self):
        entered, release, finished = (threading.Event() for _ in range(3))
        errors = []
        def communicate(timeout):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release CLI')
            return ('Emulator ready', '')
        def start():
            try:
                AndroidAdapter().start(self.device)
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()
        with patch('device_library.adapter.subprocess.Popen') as spawn:
            spawn.return_value.returncode = 0
            spawn.return_value.communicate.side_effect = communicate
            worker = threading.Thread(target=start)
            worker.start()
            try:
                self.assertTrue(entered.wait(5))
                self.assertFalse(finished.is_set())
            finally:
                release.set()
                worker.join(5)
        self.assertTrue(finished.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(spawn.call_count, 1)

    def test_legacy_gpu_metadata_does_not_change_cli_launch(self):
        calls = []
        self.device['spec']['gpu'] = 'host'
        AndroidAdapter(runner=calls.append).start(self.device)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-4:], ['android', 'emulator', 'start', 'Test'])
        self.assertFalse(any(arg.startswith('-gpu') for arg in calls[0]))

    def test_start_cli_failure_is_not_retried(self):
        for code in (1, 2):
            with self.subTest(code=code):
                with patch('device_library.adapter.subprocess.Popen') as spawn:
                    spawn.return_value.returncode = code
                    spawn.return_value.communicate.return_value = ('', 'start failed')
                    with self.assertRaisesRegex(ObservationError, '^command failed: env$'):
                        AndroidAdapter().start(self.device)
                self.assertEqual(spawn.call_count, 1)

    def test_start_timeout_is_unknown_and_not_retried(self):
        with patch('device_library.adapter.subprocess.Popen') as spawn, \
                patch('device_library.adapter.os.killpg') as kill:
            spawn.return_value.pid = 123
            spawn.return_value.communicate.side_effect = subprocess.TimeoutExpired('android', 900)
            with self.assertRaisesRegex(ObservationError, '^command result unknown: env$'):
                AndroidAdapter().start(self.device)
        self.assertEqual(spawn.call_count, 1)
        kill.assert_called_once()
        spawn.return_value.wait.assert_called_once_with(timeout=10)

    def test_cli_output_does_not_trigger_rendering_retry(self):
        with patch('device_library.adapter.subprocess.Popen') as spawn:
            spawn.return_value.returncode = 0
            spawn.return_value.communicate.return_value = ('Selecting Vulkan device: llvmpipe', '')
            AndroidAdapter().start(self.device)
        self.assertEqual(spawn.call_count, 1)

    def test_stop_only_calls_android_cli_with_explicit_serial(self):
        calls = []
        AndroidAdapter(android='/tools/android', runner=calls.append).stop(
            self.device, {'serial': 'emulator-5554'})
        self.assertEqual(calls, [['/tools/android', 'emulator', 'stop', 'emulator-5554']])

    def test_stop_cli_failure_propagates_without_snapshot_or_retry(self):
        with patch('device_library.adapter.subprocess.Popen') as spawn:
            spawn.return_value.returncode = 1
            spawn.return_value.communicate.return_value = ('', 'stop failed')
            with self.assertRaisesRegex(ObservationError, '^command failed: android$'):
                AndroidAdapter().stop(self.device, {'serial': 'emulator-5554'})
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(spawn.call_args.args[0],
                         ['android', 'emulator', 'stop', 'emulator-5554'])

    def test_run_starts_subprocess_in_own_process_group(self):
        captured = {}
        class FakePopen:
            def __init__(self, args, **kwargs):
                captured.update(kwargs)
                self.returncode = 0
                self.stdout = self.stderr = None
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
