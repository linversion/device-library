"""Regression: reject credentials conflicting with no-credential-wake policy."""
import tempfile
import unittest
from pathlib import Path

from device_library.adapter import AndroidAdapter, ObservationError, FakeAdapter
from device_library.core import Fault, Library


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
