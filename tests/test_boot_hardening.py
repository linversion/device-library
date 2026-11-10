"""Regression: fast failure on emulator software rendering and lockscreen credentials.

Cold starts that silently degrade to llvmpipe (CPU software rendering, log line
`Selecting Vulkan device: llvmpipe`) wedge for minutes and only surface as a
blanket timeout; the start now launches the SDK emulator with an explicit GPU
mode (default swiftshader_indirect), watches the start log, and retries a degraded boot once
before failing with a named reason. A physical device registered with the
no-credential-wake policy cannot be woken past a PIN/pattern/password, so
preparation checks locksettings evidence first and refuses with a pointed
reason instead of retrying the unlock verification until it times out.
"""
import os
import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from device_library.adapter import AndroidAdapter, ObservationError, avd_identity
from device_library.core import Fault, Library
from device_library.adapter import FakeAdapter


class EmulatorGpuStartTests(unittest.TestCase):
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

    def test_llvmpipe_selection_fails_fast_and_kills_process_group(self):
        log = self.root / 'start.log'
        pidfile = self.root / 'grandchild.pid'
        began = time.monotonic()
        with patch.object(AndroidAdapter, '_emulator_ready', lambda self, name: False):
            verdict = AndroidAdapter()._start_watched(
                ['sh', '-c', f'echo "Selecting Vulkan device: llvmpipe"; sleep 30 & echo $! > "{pidfile}"; wait'],
                'Test', log, timeout=30, poll=0.05)
        self.assertEqual(verdict, 'llvmpipe')
        self.assertLess(time.monotonic() - began, 15)
        grandchild = int(pidfile.read_text())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
        self.fail(f'grandchild process {grandchild} orphaned after llvmpipe abort')

    def test_ready_boot_leaves_emulator_process_running(self):
        log = self.root / 'start.log'
        pidfile = self.root / 'emulator.pid'
        with patch.object(AndroidAdapter, '_emulator_ready', lambda self, name: True):
            verdict = AndroidAdapter()._start_watched(
                ['sh', '-c', f'echo $$ > "{pidfile}"; sleep 30'],
                'Test', log, timeout=30, poll=0.05)
        self.assertEqual(verdict, 'ready')
        deadline = time.monotonic() + 5
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        pid = int(pidfile.read_text())
        try:
            os.kill(pid, 0)  # A ready start must not reap the emulator.
        finally:
            os.killpg(pid, 9)

    def test_watched_start_only_reads_its_own_log_tail(self):
        # A marker left by an earlier attempt must not condemn a clean retry.
        log = self.root / 'start.log'
        log.write_text('Selecting Vulkan device: llvmpipe\n')
        with patch.object(AndroidAdapter, '_emulator_ready', lambda self, name: True):
            verdict = AndroidAdapter()._start_watched(['sh', '-c', 'sleep 1'],
                                                      'Test', log, timeout=30, poll=0.05)
        self.assertEqual(verdict, 'ready')

    def test_start_retries_software_rendering_once_with_gpu_host(self):
        with patch.object(AndroidAdapter, '_start_watched', autospec=True,
                          side_effect=['llvmpipe', 'ready']) as watch:
            self.assertIsNone(AndroidAdapter().start(self.device))
        self.assertEqual(watch.call_count, 2)
        for call in watch.call_args_list:
            command = call.args[1]
            self.assertEqual(command[-4:-2], ['-gpu', 'swiftshader_indirect'])
            self.assertEqual(command[-2:], ['-snapshot', 'default'])
            self.assertTrue(command[-7].endswith('/sdk/emulator/emulator'))

    def test_start_software_rendering_twice_fails_with_named_reason(self):
        with patch.object(AndroidAdapter, '_start_watched', autospec=True,
                          return_value='llvmpipe'):
            with self.assertRaisesRegex(ObservationError, r'software rendering \(llvmpipe\)'):
                AndroidAdapter().start(self.device)

    def test_start_retry_timeout_keeps_software_rendering_context(self):
        with patch.object(AndroidAdapter, '_start_watched', autospec=True,
                          side_effect=['llvmpipe', ObservationError('command result unknown: emulator')]):
            with self.assertRaisesRegex(ObservationError, r'llvmpipe.*command result unknown'):
                AndroidAdapter().start(self.device)

    def test_start_plain_timeout_never_retries_and_stays_unknown(self):
        with patch.object(AndroidAdapter, '_start_watched', autospec=True,
                          side_effect=ObservationError('command result unknown: emulator')) as watch:
            with self.assertRaisesRegex(ObservationError, '^command result unknown'):
                AndroidAdapter().start(self.device)
        self.assertEqual(watch.call_count, 1)

    def test_registered_gpu_mode_overrides_default_host(self):
        calls = []
        device = {**self.device, 'spec': {**self.device['spec'], 'gpu': 'swiftshader_indirect'}}
        AndroidAdapter(runner=lambda args: calls.append(args)).start(device)
        self.assertEqual(calls[0][-4:], ['-gpu', 'swiftshader_indirect', '-snapshot', 'default'])

    def test_invalid_gpu_mode_rejected_before_launch(self):
        for gpu in ('-gpu=off', '', 3):
            device = {**self.device, 'spec': {**self.device['spec'], 'gpu': gpu}}
            with self.assertRaisesRegex(ObservationError, 'invalid gpu mode'):
                AndroidAdapter(runner=lambda args: self.fail('launch attempted')).start(device)


class LockscreenCredentialPrecheckTests(unittest.TestCase):
    def device(self):
        return {'kind': 'physical', 'spec': {'model': 'Pixel 7', 'lock_policy': 'no-credential-wake'}}

    def prepare(self, runner):
        calls = []
        def tracking(args):
            calls.append(args)
            return runner(args)
        adapter = AndroidAdapter(runner=tracking)
        result = adapter.prepare(self.device(), {'serial': 'pixel', 'online': True})
        return result, calls

    NO_CREDENTIAL = 'User 0\n    Quality: 0\n    CredentialType: NONE\n    IsLockScreenDisabled: true\n'

    def test_credential_conflicts_with_no_credential_wake_policy(self):
        def runner(args):
            if 'lock_settings' in args:
                return 'User 0\n    Quality: 131072\n    CredentialType: PIN\n    IsLockScreenDisabled: false\n'
            return '1'
        with self.assertRaisesRegex(ObservationError, 'lockscreen credential.*no-credential-wake'):
            self.prepare(runner)

    def test_credential_conflict_never_enters_wake_retry(self):
        calls = []
        def runner(args):
            calls.append(args)
            if 'lock_settings' in args:
                return 'CredentialType: PATTERN\n'
            self.fail(f'wake or health command attempted despite credential: {args}')
        with self.assertRaises(ObservationError):
            AndroidAdapter(runner=runner).prepare(self.device(), {'serial': 'pixel', 'online': True})
        self.assertEqual(sum('KEYCODE_WAKEUP' in c for c in calls), 0)
        self.assertEqual(sum('dismiss-keyguard' in c for c in calls), 0)

    def test_credential_detected_via_quality_without_type_field(self):
        # Older lock_settings dumps may omit CredentialType; a nonzero
        # password quality is the same positive evidence.
        def runner(args):
            if 'lock_settings' in args:
                return 'User 0\n    Quality: 65536\n'
            return '1'
        with self.assertRaisesRegex(ObservationError, 'lockscreen credential'):
            self.prepare(runner)

    def test_no_credential_device_prepares_unchanged(self):
        def runner(args):
            if 'lock_settings' in args:
                return self.NO_CREDENTIAL
            if 'policy' in args:
                return 'inputRestricted=false dreaming=false'
            return '1'
        result, calls = self.prepare(runner)
        self.assertTrue(result['healthy'])
        self.assertEqual([a['kind'] for a in result['recoveries']], ['wake'])
        self.assertEqual(sum('KEYCODE_WAKEUP' in c for c in calls), 1)
        self.assertEqual(sum('dismiss-keyguard' in c for c in calls), 1)

    def test_unreadable_or_unknown_lock_settings_falls_through_to_wake(self):
        for dump in (ObservationError('command failed: adb'), 'unrecognized dump format\n'):
            with self.subTest(dump=dump):
                def runner(args):
                    if 'lock_settings' in args:
                        if isinstance(dump, ObservationError):
                            raise dump
                        return dump
                    if 'policy' in args:
                        return 'inputRestricted=false dreaming=false'
                    return '1'
                result, calls = self.prepare(runner)
                self.assertTrue(result['healthy'])
                self.assertEqual(sum('KEYCODE_WAKEUP' in c for c in calls), 1)


class GpuRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = self.root / 'fixture.json'
        self.fixture.write_text('{}')
        self.lib = Library(self.root / 'data', FakeAdapter(self.fixture), initialize=True,
                           clock=lambda: 1000., wall=lambda: 1_800_000_000.)

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    def spec(self, **extra):
        return {'avd_name': 'AVD', 'avd_path': 'AVD', 'avd_identity': 'AVD',
                'sdk_root': 'fixture', **extra}

    def test_invalid_gpu_mode_rejected_at_registration(self):
        for gpu in ('-gpu=off', '', 3):
            with self.assertRaisesRegex(Fault, 'invalid_gpu_mode'):
                self.lib.register('emulator', 'bad', self.spec(gpu=gpu))

    def test_valid_gpu_mode_registers(self):
        for gpu in ('host', 'auto', 'swiftshader_indirect'):
            d = self.lib.register('emulator', 'ok-' + gpu, self.spec(gpu=gpu))
            self.assertEqual(d['spec']['gpu'], gpu)
            self.lib.retire(d['id'], 'test done', stopped=True)


if __name__ == '__main__':
    unittest.main()
