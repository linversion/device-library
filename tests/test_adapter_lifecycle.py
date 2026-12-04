"""Coordinator acceptance through the real adapter and a fake command boundary."""
from pathlib import Path
import os
from unittest.mock import patch
import tempfile
import unittest

from device_library.adapter import AndroidAdapter, ObservationError, avd_identity
from device_library.core import Library, Fault


class AdapterLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.avd = self.root / 'Test.avd'
        self.avd.mkdir()
        (self.avd / 'config.ini').write_text('AvdId=Test\n')
        (self.root / 'Test.ini').write_text(f'path={self.avd}\n')
        self.running = False
        self.launch_token = None
        self.boot_sequence = []
        self.boot_sequence_index = 0
        self.boot_stage = None
        self.boot_values = []
        self.boot_read_stages = []
        self.window_failures = 0
        self.launch_name = 'Test'
        self.command_port_args = '-port 5554'
        self.listener_ports = [5554]
        self.console_recovery = None
        self.duplicate_transport = False
        self.duplicate_offline_transport = False
        self.delayed_stop = False
        self.calls = []
        self.layout = '{"elements":[]}'
        self.layout_stdout = ''
        self.write_layout = True
        self.require_no_idle = False
        self.missing_layouts = 0
        self.lib = Library(self.root / 'ledger', AndroidAdapter(runner=self.run_command),
                           initialize=True)
        self.device = self.lib.register('emulator', 'Test', {
            'avd_name': 'Test', 'avd_path': str(self.avd),
            'avd_identity': avd_identity(self.avd), 'sdk_root': '/sdk'})
        self.token = 'test-token-' * 8

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    def run_command(self, args):
        self.calls.append(args)
        if args[0] == '/usr/bin/env':
            self.running = True
            self.launch_token = next((item.split('=', 1)[1] for item in args
                                      if item.startswith('DEVICE_LIBRARY_LAUNCH_ID=')), None)
            self.boot_sequence_index = 0
            return 'Emulator started successfully\n'
        if args == ['android', 'emulator', 'stop', 'emulator-5554']:
            if not self.delayed_stop:
                self.running = False
            return 'Emulator stopped\n'
        if args == ['adb', '-s', 'emulator-5554', 'emu', 'avd', 'snapshot', 'save', 'default']:
            return 'OK\n'
        if args == ['adb', 'devices', '-l']:
            if self.boot_sequence and self.running:
                self.boot_stage = self.boot_sequence[min(self.boot_sequence_index,
                                                         len(self.boot_sequence) - 1)]
                self.boot_sequence_index += 1
                if self.boot_stage == 'offline':
                    inventory = 'List of devices attached\nemulator-5554 offline transport_id:1\n'
                    if self.duplicate_offline_transport:
                        inventory += 'emulator-5554 offline transport_id:2\n'
                    return inventory
            inventory = 'List of devices attached\n' + (
                'emulator-5554 device transport_id:1\n' if self.running else '')
            if self.running and self.duplicate_transport:
                inventory += 'emulator-5554 device transport_id:2\n'
            return inventory
        if args == ['adb', '-s', 'emulator-5554', 'emu', 'avd', 'name']:
            if self.boot_stage == 'unnamed':
                return '\n'
            return self.launch_name + '\nOK\n'
        if args == ['ps', '-axo', 'pid=,command=']:
            return '123 /sdk/emulator/emulator -avd Test' if self.running else ''
        if args == ['ps', '-axo', 'pid=,comm=']:
            return '123 /sdk/emulator/emulator' if self.running else ''
        if args == ['ps', 'eww', '-p', '123', '-o', 'command=']:
            token = f' DEVICE_LIBRARY_LAUNCH_ID={self.launch_token}' if self.launch_token else ''
            port_args = f' {self.command_port_args}' if self.command_port_args else ''
            return f'/sdk/emulator/emulator -avd {self.launch_name}{port_args} ANDROID_AVD_HOME={self.root}{token}'
        if args[:2] == ['lsof', '-nP']:
            rows = ['COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME']
            rows.extend(f'emulator 123 stan 10u IPv4 0x1 0t0 TCP 127.0.0.1:{port} (LISTEN)'
                        for port in self.listener_ports)
            if self.console_recovery is not None:
                self.listener_ports = self.console_recovery
                self.console_recovery = None
            return '\n'.join(rows) + '\n'
        if args[:5] == ['android', 'layout', '--device', 'emulator-5554', '--full']:
            if '--output' in args:
                if self.missing_layouts:
                    self.missing_layouts -= 1
                elif self.write_layout and (not self.require_no_idle or '--no-idle' in args):
                    Path(args[args.index('--output') + 1]).write_text(self.layout)
                return self.layout_stdout
            return self.layout_stdout + self.layout
        if args == ['adb', '-s', 'emulator-5554', 'shell', 'getprop', 'sys.boot_completed']:
            self.boot_read_stages.append(self.boot_stage)
            if self.boot_values:
                return self.boot_values.pop(0) + '\n'
            return '1\n'
        if args == ['adb', '-s', 'emulator-5554', 'shell', 'dumpsys', 'window', 'windows']:
            if self.window_failures:
                self.window_failures -= 1
                raise ObservationError('window service is not ready')
            return 'mCurrentFocus=Launcher\n'
        self.fail(f'unexpected device command: {args}')

    def borrow(self):
        request = self.lib.borrow('worker', 'session', 'key',
                                  {'kind': 'emulator'}, self.token)
        self.lib.tick()
        return self.lib.request(request['id'])

    def test_full_real_adapter_lifecycle_with_fake_commands(self):
        request = self.borrow()
        lease = request['lease']
        self.assertEqual(request['state'], 'active')
        self.assertEqual(lease['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertEqual(self.lib.count_claims(), 1)
        for command in ('layout', 'sys.boot_completed', 'dumpsys'):
            self.assertTrue(any(command in args for args in self.calls), command)
        starts = [args for args in self.calls if args[0] == '/usr/bin/env']
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][:4], [
            '/usr/bin/env', 'ANDROID_AVD_HOME=' + str(self.root),
            'ANDROID_HOME=/sdk', 'ANDROID_SDK_ROOT=/sdk'])
        self.assertEqual(starts[0][-4:], ['android', 'emulator', 'start', self.launch_name])
        self.assertEqual(next(item.split('=', 1)[1] for item in starts[0]
                              if item.startswith('DEVICE_LIBRARY_LAUNCH_ID=')), self.launch_token)
        self.assertEqual(self.lib.renew(lease['id'], self.token)['state'], 'active')
        handoff = self.lib.return_lease(lease['id'], self.token, 'done')
        self.assertEqual(self.lib.acknowledge(handoff['id'], self.token, 'stopped')['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertTrue(self.running)
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))

    def assert_startup_console_port_unproven(self):
        request = self.borrow()
        self.assertNotEqual(request['state'], 'active')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib._isolated_devices.get(self.device['id']),
                         'startup emulator console port cannot be proven')
        self.assertEqual(self.lib.count_claims(), 1)

    def test_startup_without_port_flag_uses_listener_and_continues_boot_wait(self):
        self.command_port_args = ''
        self.listener_ports = [5554, 5555, 8554, 57131, 57132, 57174]
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertTrue(any(args == ['adb', '-s', 'emulator-5554', 'shell',
                                     'getprop', 'sys.boot_completed']
                            for args in self.calls))

    def test_startup_explicit_port_selects_it_among_multiple_listeners(self):
        self.command_port_args = '-port 5554'
        self.listener_ports = [5554, 8554]
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')

    def test_startup_without_listener_still_waits_for_boot(self):
        self.command_port_args = ''
        self.listener_ports = []
        self.console_recovery = [5554]
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertGreaterEqual(sum(args[:2] == ['lsof', '-nP'] for args in self.calls), 2)

    def test_startup_with_unmatched_even_listeners_still_waits_for_boot(self):
        self.command_port_args = ''
        self.listener_ports = [8554, 8556]
        self.console_recovery = [5554, 8554, 8556]
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertGreaterEqual(sum(args[:2] == ['lsof', '-nP'] for args in self.calls), 2)

    def test_startup_command_port_conflict_still_waits_for_boot(self):
        self.command_port_args = '-port 5554'
        self.listener_ports = [5556]
        self.console_recovery = [5554, 5556]
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertGreaterEqual(sum(args[:2] == ['lsof', '-nP'] for args in self.calls), 2)

    def test_startup_duplicate_transport_does_not_lend(self):
        self.duplicate_transport = True
        request = self.borrow()
        self.assertNotEqual(request['state'], 'active')
        self.assertFalse(self.lib.capacity_trusted)

    def test_startup_duplicate_offline_transport_does_not_lend(self):
        self.boot_sequence = ['offline', 'ready']
        self.duplicate_offline_transport = True
        request = self.borrow()
        self.assertEqual(request['state'], 'revoked')
        self.assertEqual(request['selector'], {})
        self.assertFalse(self.lib.capacity_trusted)
        self.assertEqual(self.lib.count_claims(), 1)

    def test_retention_expiry_stops_and_releases_after_observed_exit(self):
        request = self.borrow()
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped')
        now, wall = self.lib.clock(), self.lib.wall()
        self.lib.clock = lambda: now + 1801
        self.lib.wall = lambda: wall + 1801
        self.lib.tick()
        self.assertFalse(self.running)
        self.assertFalse(any('snapshot' in args for args in self.calls))
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args == ['android', 'emulator', 'stop', 'emulator-5554']
                             for args in self.calls), 1)

    def test_retention_unknown_inventory_keeps_capacity_without_stopping(self):
        request = self.borrow()
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped')
        original = self.lib.adapter.observe
        self.lib.adapter.observe = lambda devices: (_ for _ in ()).throw(ObservationError('incomplete inventory'))
        now, wall = self.lib.clock(), self.lib.wall()
        self.lib.clock = lambda: now + 1801
        self.lib.wall = lambda: wall + 1801
        self.lib.tick()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))
        self.lib.adapter.observe = original
        self.lib.tick()
        self.assertFalse(self.running)
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)

    def test_retention_stop_pending_confirmation_never_replays_stop(self):
        request = self.borrow()
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped')
        self.delayed_stop = True
        now, wall = self.lib.clock(), self.lib.wall()
        self.lib.clock = lambda: now + 1801
        self.lib.wall = lambda: wall + 1801
        self.lib.tick()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'returning')
        self.assertEqual(self.lib.count_claims(), 1)
        self.lib.tick()
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)
        self.assertEqual(self.lib.count_claims(), 1)
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)

    def test_cold_launch_waits_through_offline_unnamed_boot_and_window_failure(self):
        self.boot_sequence = ['offline', 'unnamed', 'booting', 'ready']
        self.boot_values = ['0', '1', '1', '1']
        self.window_failures = 1
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(sum(args[0] == '/usr/bin/env' for args in self.calls), 1)
        self.assertEqual(sum(args[:4] == ['android', 'layout', '--device', 'emulator-5554']
                             for args in self.calls), 1)
        self.assertEqual(self.lib.count_claims(), 1)

    def test_cold_launch_does_not_probe_or_lend_before_avd_name_is_known(self):
        self.boot_sequence = ['unnamed', 'ready']
        self.boot_values = ['1', '1']
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertNotIn('unnamed', self.boot_read_stages)
        self.assertIn('ready', self.boot_read_stages)

    def _launch_observation(self, serial_line, *, process_token='launch-123', process_count=1,
                            name_reply='Test\nOK\n'):
        processes = '\n'.join(f'{pid} /sdk/emulator/emulator' for pid in range(123, 123 + process_count))
        def runner(args):
            if args == ['adb', 'devices', '-l']:
                return 'List of devices attached\n' + (serial_line + '\n' if serial_line else '')
            if args == ['ps', '-axo', 'pid=,comm=']:
                return processes
            if len(args) == 6 and args[:2] == ['ps', 'eww']:
                pid = int(args[3])
                port_args = f' {self.command_port_args}' if self.command_port_args else ''
                return (f'/sdk/emulator/emulator -avd Test{port_args} ANDROID_AVD_HOME={self.root} '
                        f'DEVICE_LIBRARY_LAUNCH_ID={process_token}')
            if args[:2] == ['lsof', '-nP']:
                rows = ['COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME']
                rows.extend(f'emulator {args[4]} stan 10u IPv4 0x1 0t0 TCP 127.0.0.1:{port} (LISTEN)'
                            for port in self.listener_ports)
                return '\n'.join(rows) + '\n'
            if args[:2] == ['adb', '-s'] and args[3:] == ['emu', 'avd', 'name']:
                return name_reply
            self.fail(f'unexpected observation command: {args}')
        d = dict(self.device)
        d['launch_token'] = 'launch-123'
        return AndroidAdapter(runner=runner).observe([d])

    def test_launch_process_and_offline_serial_are_tied_by_unique_token_and_console_port(self):
        observation = self._launch_observation('emulator-5554 offline transport_id:1')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertEqual(target['launch_state'], 'associated')
        self.assertTrue(target['booting'])
        self.assertEqual(target['serial'], 'emulator-5554')
        self.assertEqual(observation['instances'], [])

    def test_launch_without_command_port_uses_local_listener_and_serial(self):
        self.command_port_args = ''
        self.listener_ports = [5554, 5555, 8554, 57131, 57132, 57174]
        observation = self._launch_observation('emulator-5554 offline transport_id:1')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertEqual(target['serial'], 'emulator-5554')
        self.assertTrue(target['booting'])

    def test_launch_without_listener_or_with_unmatched_ports_stays_booting(self):
        self.command_port_args = ''
        for ports in ([], [8554, 8556]):
            with self.subTest(ports=ports):
                self.listener_ports = ports
                observation = self._launch_observation('emulator-5554 offline transport_id:1')
                self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
                target = observation['devices'][self.device['id']]
                self.assertEqual(target['launch_state'], 'associated')
                self.assertTrue(target['booting'])
                self.assertNotIn('serial', target)

    def test_launch_two_listener_ports_with_matching_transports_stays_booting(self):
        self.command_port_args = ''
        self.listener_ports = [5554, 8554]
        observation = self._launch_observation(
            'emulator-5554 offline transport_id:1\n'
            'emulator-8554 offline transport_id:2')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertTrue(target['booting'])
        self.assertNotIn('serial', target)

    def test_launch_without_adb_transport_uses_default_console_port(self):
        self.command_port_args = ''
        self.listener_ports = [5554, 8554]
        observation = self._launch_observation('')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertTrue(target['booting'])

    def test_launch_does_not_treat_odd_adb_port_as_console_port(self):
        self.command_port_args = ''
        self.listener_ports = [5554, 5555, 8554]
        observation = self._launch_observation('emulator-5555 offline transport_id:1')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertTrue(target['booting'])
        self.assertNotIn('serial', target)

    def test_launch_command_port_mismatch_does_not_fail_the_boot(self):
        self.command_port_args = '-port 5556'
        observation = self._launch_observation('emulator-5554 offline transport_id:1')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertTrue(target['booting'])
        self.assertNotIn('serial', target)

    def test_launch_ports_uses_console_port_and_duplicate_transports_fail(self):
        self.command_port_args = '-ports 5554,5555'
        good = self._launch_observation('emulator-5554 offline transport_id:1')
        self.assertTrue(good['capacity_trusted'], good['capacity_errors'])
        duplicated = self._launch_observation(
            'emulator-5554 offline transport_id:1\nemulator-5554 offline transport_id:2')
        self.assertFalse(duplicated['capacity_trusted'])
        self.assertTrue(any('ambiguous' in error for error in duplicated['capacity_errors']))

    def test_unnamed_online_transport_remains_booting(self):
        observation = self._launch_observation('emulator-5554 device transport_id:1',
                                               name_reply='\n')
        self.assertTrue(observation['capacity_trusted'], observation['capacity_errors'])
        target = observation['devices'][self.device['id']]
        self.assertEqual(target['launch_state'], 'associated')
        self.assertTrue(target['booting'])
        self.assertFalse(target['online'])
        self.assertEqual(target['serial'], 'emulator-5554')

    def test_different_online_avd_name_remains_untrusted(self):
        observation = self._launch_observation('emulator-5554 device transport_id:1',
                                               name_reply='Other\nOK\n')
        self.assertFalse(observation['capacity_trusted'])
        self.assertFalse(observation['devices'][self.device['id']]['trusted'])
        self.assertIn('startup emulator transport name disagrees with process',
                      observation['capacity_errors'])

    def test_duplicate_offline_transports_are_untrusted_without_proven_port(self):
        self.command_port_args = ''
        self.listener_ports = []
        observation = self._launch_observation(
            'emulator-5554 offline transport_id:1\n'
            'emulator-5554 offline transport_id:2')
        self.assertFalse(observation['capacity_trusted'])
        self.assertTrue(any('ambiguous' in error for error in observation['capacity_errors']))

    def test_unmatched_launch_process_and_duplicate_instances_stay_untrusted(self):
        mismatched = self._launch_observation('emulator-5554 offline transport_id:1',
                                              process_token='another-launch')
        self.assertFalse(mismatched['capacity_trusted'])
        self.assertIn(self.device['id'], mismatched['device_errors'])
        duplicate = self._launch_observation('emulator-5554 offline transport_id:1',
                                             process_count=2)
        self.assertFalse(duplicate['capacity_trusted'])
        self.assertIn(self.device['id'], duplicate['device_errors'])

    def test_launch_quiescence_checks_processes_that_are_not_emulators(self):
        token = 'launch-123'
        lingering = AndroidAdapter(runner=lambda args: f'123 /bin/sh -c wrapper DEVICE_LIBRARY_LAUNCH_ID={token}')
        self.assertFalse(lingering.launch_quiescent(self.device, token, timeout=1))
        absent = AndroidAdapter(runner=lambda args: '123 /bin/zsh -l')
        self.assertTrue(absent.launch_quiescent(self.device, token, timeout=1))
        failed = AndroidAdapter(runner=lambda args: (_ for _ in ()).throw(ObservationError('ps unreadable')))
        with self.assertRaisesRegex(ObservationError, 'ps unreadable'):
            failed.launch_quiescent(self.device, token, timeout=1)

    def test_owner_exit_waits_for_shutdown_and_unknown_inventory(self):
        r=self.lib.borrow('worker','session','owner',{'kind':'emulator'},self.token,owner_pid=os.getpid())
        self.lib.tick();lid=self.lib.request(r['id'])['lease']['id']
        self.delayed_stop=True
        with patch('device_library.process.state',return_value='exited'):self.lib.tick()
        self.assertEqual(self.lib.lease(lid)['state'],'returning')
        self.assertEqual(self.lib.count_claims(),1)
        self.assertNotEqual(self.lib.device(self.device['id'])['state'],'available')
        # Crossing TTL during an acknowledged owner-exit return must not start expiry reclaim.
        now,wall=self.lib.clock(),self.lib.wall()
        self.lib.clock=lambda:now+1801
        self.lib.wall=lambda:wall+1801
        self.lib.adapter.observe=lambda devices: (_ for _ in ()).throw(ObservationError('incomplete'))
        self.lib.tick()
        self.assertEqual(self.lib.lease(lid)['state'],'returning')
        self.assertEqual(self.lib.count_claims(),1)
        self.lib.adapter.observe=AndroidAdapter(runner=self.run_command).observe
        self.running=False
        self.lib.tick()
        self.assertEqual(self.lib.lease(lid)['state'],'closed')
        self.assertEqual(self.lib.count_claims(),0)
        self.assertEqual(sum(args[:3]==['android','emulator','stop'] for args in self.calls),1)

    def expire(self):
        now, wall = self.lib.clock(), self.lib.wall()
        self.lib.clock = lambda: now + 1801
        self.lib.wall = lambda: wall + 1801
        self.lib.tick()

    def test_expiry_waits_for_real_adapter_process_exit_then_releases_once(self):
        request = self.borrow()
        self.delayed_stop = True
        self.expire()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'expired')
        with self.assertRaisesRegex(Fault, 'auto_reclaim_in_progress'):
            self.lib.return_lease(request['lease']['id'], self.token, 'racing return')
        with self.assertRaisesRegex(Fault, 'device_operation_in_progress'):
            self.lib.operator_reconcile(self.device['id'], 'racing reconcile', stopped=True)
        self.lib.tick()
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)

    def test_expiry_residual_process_or_unknown_inventory_retains_capacity(self):
        # A residual qemu process must retain capacity until exit is proven.
        # Since the inventory-scope fix, a registered AVD's process without an
        # adb transport is attributed to that one device (booting) instead of
        # poisoning global capacity trust; the retention semantics are unchanged.
        request = self.borrow()
        self.delayed_stop = True
        self.expire()
        original = self.lib.adapter.runner
        def residual(args):
            if args == ['adb', 'devices', '-l']:
                return 'List of devices attached\n'
            return original(args)
        self.lib.adapter.runner = residual
        self.lib.tick()
        # The registered AVD's live process with a missing adb transport is
        # attributed to this one device (booting/wedged): global capacity
        # stays trusted, but the reclaim still cannot prove process exit, so
        # occupancy and the claim are retained until the process really dies.
        self.assertTrue(self.lib.complete)
        self.assertTrue(self.lib.capacity_trusted)
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'expired')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertIn('process exit pending', self.lib.devices()[0]['attention']['reclaim']['result']['reason'])
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')

    def test_expiry_stop_failure_is_not_success_even_after_process_exits(self):
        request = self.borrow()
        original = self.lib.adapter.runner
        def failed(args):
            if args[:3] == ['android', 'emulator', 'stop']:
                raise ObservationError('stop command failed')
            return original(args)
        self.lib.adapter.runner = failed
        self.expire()
        self.running = False
        self.lib.tick()
        self.assertNotEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib.count_claims(), 1)

    def test_expiry_already_exited_emulator_still_requires_complete_observation(self):
        request = self.borrow()
        self.running = False
        self.expire()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))

    def test_expiry_unknown_before_stop_never_runs_lifecycle_command(self):
        request = self.borrow()
        original = self.lib.adapter.observe
        def unknown(devices, timeout=None):
            raise ObservationError('unknown inventory before expiry stop')
        self.lib.adapter.observe = unknown
        self.expire()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib.count_claims(), 1)
        self.lib.adapter.observe = original
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'expired')
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))

    def test_expiry_pending_confirmation_restart_does_not_replay_or_release(self):
        request = self.borrow()
        self.delayed_stop = True
        self.expire()
        adapter = self.lib.adapter
        self.lib.db.close()
        self.lib = Library(self.root / 'ledger', adapter)
        self.running = False
        self.lib.tick()
        self.assertNotEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)

    def test_owner_exit_delayed_shutdown_finishes_after_observed_exit_without_second_stop(self):
        request = self.borrow()
        self.delayed_stop = True
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        result = self.lib.acknowledge(handoff['id'], self.token, 'stopped', source='borrower_process_exited')
        self.assertEqual(result['state'], 'returning')
        self.assertEqual(self.lib.count_claims(), 1)
        self.lib.tick()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'returning')
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)

    def test_cancel_delayed_stop_finishes_automatically_and_releases_capacity(self):
        request = self.borrow()
        self.delayed_stop = True
        handoff = self.lib.cancel(request['id'], self.token)
        self.assertEqual(self.lib.lease(request['lease']['id'])['reason'], 'request_cancelled')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped')
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertTrue(self.running)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 0)

    def test_pending_stop_unknown_inventory_never_releases_then_recovers(self):
        request = self.borrow()
        self.delayed_stop = True
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped', source='borrower_process_exited')
        original = self.lib.adapter.observe
        def unknown(devices):
            raise ObservationError('test process/transport disagreement')
        self.lib.adapter.observe = unknown
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'returning')
        self.assertEqual(self.lib.count_claims(), 1)
        self.lib.adapter.observe = original
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertEqual(sum(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls), 1)


    def test_pending_stop_restart_fences_and_requires_operator_attestation(self):
        request = self.borrow()
        self.delayed_stop = True
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.lib.acknowledge(handoff['id'], self.token, 'stopped', source='borrower_process_exited')
        adapter = self.lib.adapter
        self.lib.db.close()
        self.lib = Library(self.root / 'ledger', adapter)
        self.running = False
        self.lib.tick()
        self.assertNotEqual(self.lib.lease(request['lease']['id'])['state'], 'closed')
        op = self.lib.db.execute('SELECT state FROM operations WHERE id=?', (handoff['operation'],)).fetchone()
        self.assertEqual(op['state'], 'unknown')
        self.assertEqual(self.lib.operator_reconcile(self.device['id'], 'verified old operations ended',
                                                   stopped=True, operations_ended=True)['state'], 'closed')
        self.assertEqual(self.lib.retire(self.device['id'], 'retire after closure', stopped=True)['state'], 'retired')

    def test_registration_rejects_descriptor_pointing_to_other_storage(self):
        spec = self.device['spec']
        self.lib.retire(self.device['id'], 'replace fixture', stopped=True)
        other = self.root / 'Other.avd'
        other.mkdir()
        (self.root / 'Test.ini').write_text(f'path={other}\n')
        with self.assertRaisesRegex(Fault, 'does not point'):
            self.lib.register('emulator', 'wrong storage', spec)
        self.assertEqual(len(self.lib.devices()), 1)

    def test_offline_without_stopped_attestation_never_closes_return(self):
        request = self.borrow()
        self.lib.return_lease(request['lease']['id'], self.token, 'done')
        self.running = False
        self.lib.tick()
        self.assertEqual(self.lib.lease(request['lease']['id'])['state'], 'returning')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'returning')
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))

    def test_externally_exited_emulator_return_does_not_issue_stop(self):
        request = self.borrow()
        self.running = False
        self.lib.tick()
        handoff = self.lib.return_lease(request['lease']['id'], self.token, 'externally exited')
        result = self.lib.acknowledge(handoff['id'], self.token, 'stopped')
        self.assertEqual(result['state'], 'closed')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertFalse(any(args[:3] == ['android', 'emulator', 'stop'] for args in self.calls))

    def test_registration_rejects_directory_name_used_as_launch_name(self):
        spec = self.device['spec']
        self.lib.retire(self.device['id'], 'replace fixture', stopped=True)
        (self.root / 'Test.ini').rename(self.root / 'Actual_Launch_Name.ini')
        with self.assertRaisesRegex(Fault, 'AVD launch descriptor'):
            self.lib.register('emulator', 'wrong', spec)
        self.assertEqual(len(self.lib.devices()), 1)
        corrected = self.lib.register('emulator', 'correct', {**spec, 'avd_name': 'Actual_Launch_Name'})
        self.assertEqual(corrected['state'], 'available')
        self.assertEqual(corrected['spec']['avd_path'], str(self.avd))

    def test_different_launch_and_directory_names_complete_lifecycle(self):
        spec = self.device['spec']
        self.lib.retire(self.device['id'], 'replace fixture', stopped=True)
        self.launch_name = 'Medium_Phone_API_36.1'
        (self.root / 'Test.ini').rename(self.root / (self.launch_name + '.ini'))
        self.device = self.lib.register('emulator', 'different names', {
            **spec, 'avd_name': self.launch_name})
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        lease = request['lease']
        self.assertEqual(self.lib.renew(lease['id'], self.token)['state'], 'active')
        handoff = self.lib.return_lease(lease['id'], self.token, 'done')
        self.assertEqual(self.lib.acknowledge(handoff['id'], self.token, 'stopped')['state'], 'closed')
        self.assertTrue(self.running)
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 1)

    def test_observation_rechecks_descriptor_and_storage_identity(self):
        adapter = self.lib.adapter
        descriptor = self.root / 'Test.ini'
        original = descriptor.read_text()
        other = self.root / 'Other.avd'
        other.mkdir()
        (other / 'config.ini').write_text('AvdId=Other\n')
        for target in ('missing', str(other), str(self.root / 'Absent.avd')):
            with self.subTest(target=target):
                if target == 'missing':
                    descriptor.unlink()
                else:
                    descriptor.write_text(f'path={target}\n')
                try:
                    result = adapter.observe([self.device])
                    self.assertFalse(result['complete'])
                    self.assertTrue(result['capacity_trusted'])
                    self.assertIn(self.device['id'], result['device_errors'])
                finally:
                    descriptor.write_text(original)
        (self.avd / 'config.ini').write_text('AvdId=changed\n')
        result = adapter.observe([self.device])
        self.assertRegex(result['device_errors'][self.device['id']], 'storage identity changed')

    def test_observation_fails_when_storage_or_fingerprint_unreadable(self):
        config = self.avd / 'config.ini'
        config.unlink()
        for remove_directory in (False, True):
            with self.subTest(remove_directory=remove_directory):
                if remove_directory:
                    self.avd.rmdir()
                result = self.lib.adapter.observe([self.device])
                self.assertFalse(result['complete'])
                self.assertTrue(result['capacity_trusted'])
                self.assertIn(self.device['id'], result['device_errors'])

    def test_malformed_layout_keeps_device_and_slot_quarantined(self):
        self.layout = 'layout service not ready\n'
        request = self.borrow()
        self.assertEqual(request['lease']['state'], 'revoked')
        self.assertEqual(request['lease']['reason'], 'operation_unknown')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib.count_claims(), 1)
        failures = [e for e in self.lib.history() if e['type'] == 'operation_unknown']
        self.assertEqual(failures[0]['payload']['reason'], 'layout output file contains invalid JSON')
        self.assertEqual(sum(args[:2] == ['android', 'layout'] for args in self.calls), 1)

    def test_layout_install_banner_is_not_json_protocol(self):
        # Captured from Android CLI 1.0.16261425 on first layout after boot.
        self.layout_stdout = 'Installing layout instrumentation server...\n'
        request = self.borrow()
        self.assertEqual(request['lease']['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')

    def test_busy_layout_snapshot_still_grants_real_selector(self):
        # Android CLI 1.0.16261425 exits 0 without writing output if the UI
        # never idles (reproduced with the running system stopwatch).
        self.require_no_idle = True
        self.layout = '{"elements":[{"text":"Pause"}]}'
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        self.assertEqual(request['selector']['serial'], 'emulator-5554')
        self.assertEqual(self.lib.count_claims(), 1)

    def test_transient_missing_layout_reobserved_before_grant(self):
        self.missing_layouts = 2
        request = self.borrow()
        self.assertEqual(request['state'], 'active')
        paths = [args[-1] for args in self.calls if args[:2] == ['android', 'layout']]
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(set(paths)), 3)

    def test_missing_output_file_never_falls_back_to_stdout(self):
        self.write_layout = False
        self.layout_stdout = '{"elements":[]}'
        request = self.borrow()
        self.assertEqual(request['lease']['state'], 'revoked')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'quarantined')
        self.assertEqual(self.lib.count_claims(), 1)
        self.assertEqual(sum(args[:2] == ['android', 'layout'] for args in self.calls), 3)


class CredentialPolicyConflictTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.calls = []
        self.serial = 'pixel-7'

        def run(args):
            self.calls.append(args)
            if args == ['adb', 'devices', '-l']:
                return 'List of devices attached\npixel-7 device transport_id:1\n'
            if args == ['ps', '-axo', 'pid=,comm=']:
                return ''
            if args == ['adb', '-s', self.serial, 'shell', 'getprop', 'ro.serialno']:
                return 'PX7-HARDWARE\n'
            if args == ['adb', '-s', self.serial, 'shell', 'getprop', 'ro.product.model']:
                return 'Pixel 7\n'
            if args == ['adb', '-s', self.serial, 'shell', 'dumpsys', 'lock_settings']:
                return 'User 0\n    Quality: 131072\n    CredentialType: PIN\n'
            if args == ['adb', '-s', self.serial, 'shell', 'dumpsys', 'window', 'policy']:
                return 'mKeyguardSecure=true mKeyguardShowing=true inputRestricted=true'
            if args == ['adb', '-s', self.serial, 'shell', 'getprop', 'sys.boot_completed']:
                return '1\n'
            if args == ['adb', '-s', self.serial, 'shell', 'dumpsys', 'window', 'windows']:
                return 'mCurrentFocus=Keyguard\n'
            if args == ['adb', '-s', self.serial, 'shell', 'input', 'keyevent', 'KEYCODE_WAKEUP']:
                return ''
            if args == ['adb', '-s', self.serial, 'shell', 'wm', 'dismiss-keyguard']:
                return ''
            self.fail(f'unexpected device command: {args}')

        self.adapter = AndroidAdapter(runner=run)
        self.lib = Library(self.root / 'ledger', self.adapter, initialize=True)
        self.device = self.lib.register('physical', 'Pixel 7', {
            'hardware_serial': 'PX7-HARDWARE', 'model': 'Pixel 7',
            'serials': [self.serial], 'lock_policy': 'no-credential-wake'})
        self.token = 'test-token-' * 8

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    def test_locked_credential_conflict_fails_once_with_remedy_and_releases_lease(self):
        with patch('device_library.adapter.time.sleep'):
            queued = self.lib.borrow('worker', 'session', 'credential-conflict',
                                     {'kind': 'physical', 'device': self.device['id']}, self.token)
            self.lib.tick()

        result = self.lib.request(queued['id'])
        self.assertEqual(result['state'], 'failed')
        self.assertEqual(result['effective_state'], 'failed')
        self.assertEqual(result['failure']['code'], 'screen_credential_policy_conflict')
        self.assertIn('lockscreen credential', result['failure']['message'])
        self.assertIn('remove the credential manually', result['failure']['remedy'].lower())
        self.assertIn('change the device registration policy', result['failure']['remedy'].lower())
        self.assertFalse(result['failure']['action_taken'])
        self.assertEqual(result['lease']['state'], 'closed')
        self.assertEqual(result['lease']['reason'], 'screen_credential_policy_conflict')
        self.assertEqual(self.lib.device(self.device['id'])['state'], 'available')
        self.assertEqual(self.lib.count_claims(), 0)
        self.assertFalse(any('KEYCODE_WAKEUP' in args or 'dismiss-keyguard' in args
                             for args in self.calls))
        self.assertFalse(any(event['type'] == 'operation_unknown'
                             for event in self.lib.history()))

        credential_reads = sum('lock_settings' in args for args in self.calls)
        self.assertEqual(credential_reads, 1)
        repeated = self.lib.borrow('worker', 'session', 'credential-conflict',
                                   {'kind': 'physical', 'device': self.device['id']}, self.token)
        self.assertEqual(repeated['id'], queued['id'])
        self.assertEqual(repeated['state'], 'failed')
        self.lib.tick()
        self.assertEqual(sum('lock_settings' in args for args in self.calls), credential_reads)
        self.assertEqual(sum('policy' in args for args in self.calls), 0)
        self.assertEqual(self.lib.count_claims(), 0)


if __name__ == '__main__':
    unittest.main()
