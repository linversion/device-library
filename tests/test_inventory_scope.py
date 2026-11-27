"""Incident fixes: inventory scope and revoked-lease settlement.

A. One wedged emulator (qemu process alive, adb transport missing/offline)
   is attributed to that one registered device: its observation is marked
   booting and it stays unschedulable, but global emulator capacity remains
   trusted, the inventory stays complete, and every other device keeps
   flowing. Only unattributable mismatches (foreign qemu processes, online
   transports without a process, duplicate instances) degrade capacity.

B. A lease the reconciler itself revoked on observation evidence
   (connection_changed, observation_untrusted) closes mechanically on the
   next tick once its device has no unresolved operation - the same outcome
   as a manual operator reconcile. Restart fencing and clock/operation-doubt
   revocations carry no such per-tick evidence and stay manual.
"""
import json
import tempfile
import unittest
from pathlib import Path

from device_library.adapter import AndroidAdapter, FakeAdapter, avd_identity
from device_library.core import Library


class WedgedEmulatorScopeTests(unittest.TestCase):
    """Real adapter over a fake command boundary; two registered AVDs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        # Scenario flags; setUp registers with a quiet host (nothing running).
        self.adb_online = False
        self.good_process = False
        self.launch_token = None
        self.wedged_process = False
        self.extra_process = None
        self.lib = Library(self.root / 'ledger', AndroidAdapter(runner=self.run_command),
                           initialize=True)
        self.good = self.lib.register('emulator', 'Good', self.spec('Good'))
        self.wedged = self.lib.register('emulator', 'Wedged', self.spec('Wedged'))
        self.token = 'test-token-' * 8

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    def spec(self, name):
        avd = self.root / (name + '.avd')
        avd.mkdir()
        (avd / 'config.ini').write_text('AvdId=' + name + '\n')
        (self.root / (name + '.ini')).write_text(f'path={avd}\n')
        return {'avd_name': name, 'avd_path': str(avd),
                'avd_identity': avd_identity(avd), 'sdk_root': '/sdk'}

    def run_command(self, args):
        if args[0] == '/usr/bin/env':
            self.good_process = True
            self.adb_online = True
            self.launch_token = next((item.split('=', 1)[1] for item in args
                                      if item.startswith('DEVICE_LIBRARY_LAUNCH_ID=')), None)
            return 'Emulator started successfully\n'
        if args == ['android', 'emulator', 'stop', 'emulator-5554']:
            self.good_process = False
            self.adb_online = False
            return 'Emulator stopped\n'
        if args == ['adb', 'devices', '-l']:
            return 'List of devices attached\n' + (
                'emulator-5554 device transport_id:1\n' if self.adb_online else '')
        if args == ['adb', '-s', 'emulator-5554', 'emu', 'avd', 'name']:
            return 'Good\nOK\n'
        if args == ['ps', '-axo', 'pid=,comm=']:
            lines = []
            if self.good_process:
                lines.append('123 /sdk/emulator/emulator')
            if self.wedged_process:
                lines.append('124 /sdk/emulator/emulator')
            if self.extra_process:
                lines.append('125 /sdk/emulator/emulator')
            return '\n'.join(lines)
        if args[:3] == ['ps', 'eww', '-p']:
            name = {'123': 'Good', '124': 'Wedged', '125': self.extra_process}[args[3]]
            token = (f' DEVICE_LIBRARY_LAUNCH_ID={self.launch_token}'
                     if name == 'Good' and self.launch_token else '')
            return f'/sdk/emulator/emulator -avd {name} ANDROID_AVD_HOME={self.root}{token}'
        if args[:2] == ['lsof', '-nP']:
            rows = ['COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME']
            if args[4] == '123' and self.good_process:
                rows.append('emulator 123 stan 10u IPv4 0x1 0t0 TCP 127.0.0.1:5554 (LISTEN)')
            return '\n'.join(rows) + '\n'
        if args[:5] == ['android', 'layout', '--device', 'emulator-5554', '--full']:
            Path(args[args.index('--output') + 1]).write_text('{"elements":[]}')
            return ''
        if args == ['adb', '-s', 'emulator-5554', 'shell', 'getprop', 'sys.boot_completed']:
            return '1\n'
        if args == ['adb', '-s', 'emulator-5554', 'shell', 'dumpsys', 'window', 'windows']:
            return 'mCurrentFocus=Launcher\n'
        self.fail(f'unexpected device command: {args}')

    def borrow(self, key='key'):
        r = self.lib.borrow('worker', 'session', key, {'kind': 'emulator'}, self.token)
        self.lib.tick()
        return self.lib.request(r['id'])

    def test_wedged_registered_emulator_never_freezes_the_pool(self):
        # Good enters service normally first, so its running instance is
        # coordinator-owned rather than foreign.
        loan = self.borrow('first')
        self.assertEqual(loan['state'], 'active')
        self.assertEqual(loan['lease']['device'], self.good['id'])
        # Now Wedged's qemu wedges mid-boot: process alive, adb never sees it.
        self.wedged_process = True
        result = self.lib.reconcile()
        self.assertTrue(result['capacity_trusted'])
        self.assertTrue(result['complete'])
        # The fault is attributed to the wedged device alone.
        wedged = self.lib.device(self.wedged['id'])
        self.assertTrue(wedged['observation']['booting'])
        self.assertFalse(wedged['observation']['online'])
        self.assertEqual(wedged['state'], 'offline')  # unschedulable while wedged
        self.assertEqual(result['isolated_devices'], {})
        # The healthy loan is untouched...
        self.assertEqual(self.lib.lease(loan['lease']['id'])['state'], 'active')
        # ...and the pool completes a full return/re-borrow cycle on Good.
        h = self.lib.return_lease(loan['lease']['id'], self.token, 'done')
        self.assertEqual(self.lib.acknowledge(h['id'], self.token, 'stopped')['state'], 'closed')
        second = self.borrow('second')
        self.assertEqual(second['state'], 'active')
        self.assertEqual(second['lease']['device'], self.good['id'])

    def test_unregistered_process_still_degrades_capacity(self):
        self.good_process = True
        self.adb_online = True
        self.extra_process = 'Stranger'
        result = self.lib.reconcile()
        self.assertFalse(result['capacity_trusted'])
        self.assertFalse(result['complete'])
        self.assertIn('unregistered emulator process: Stranger', self.lib.last_observation_error)
        # Emulator loans are refused while foreign processes are unexplained.
        self.assertEqual(self.borrow()['state'], 'queued')

    def test_online_transport_without_process_still_degrades_capacity(self):
        self.adb_online = True       # Good's transport is online
        self.wedged_process = True   # Wedged: process only, booting-attributed
        self.good_process = False    # but Good's process is gone
        result = self.lib.reconcile()
        self.assertFalse(result['capacity_trusted'])
        self.assertFalse(result['complete'])
        self.assertIn('online transport has no process: Good', self.lib.last_observation_error)

    def test_duplicate_process_instance_still_degrades_capacity(self):
        self.good_process = True
        self.adb_online = True
        self.extra_process = 'Good'  # second qemu for the same registered AVD
        result = self.lib.reconcile()
        self.assertFalse(result['capacity_trusted'])
        self.assertIn('duplicate emulator instance: Good', self.lib.last_observation_error)


class RevokedLeaseSettlementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.fixture = self.root / 'fixture.json'
        self.fixture.write_text('{}')
        self.adapter = FakeAdapter(self.fixture)
        self.mono, self.wall = 1000., 1_800_000_000.
        self.lib = Library(self.root / 'data', self.adapter, initialize=True,
                           clock=lambda: self.mono, wall=lambda: self.wall)
        self.token = 'test-secret-' * 4

    def tearDown(self):
        self.lib.db.close()
        self.temp.cleanup()

    def online_physical(self):
        d = self.lib.register('physical', 'phone', {
            'hardware_serial': 'phone', 'model': 'Pixel 7', 'serials': ['phone']})
        f = self.adapter.read()
        f['devices'] = {d['id']: {'online': True, 'serial': 'phone',
                                  'identity': 'phone', 'transport': '1'}}
        self.fixture.write_text(json.dumps(f))
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'available')
        return d

    def borrow(self):
        r = self.lib.borrow('borrower', 'session', 'k', {'kind': 'physical', 'task': 't'}, self.token)
        self.lib.tick()
        return self.lib.request(r['id'])

    def revoke_by_connection_change(self, d):
        f = self.adapter.read()
        f['devices'][d['id']]['serial'] = 'phone-replugged'
        self.fixture.write_text(json.dumps(f))
        self.lib.reconcile()

    def settled(self, lid):
        return [e for e in self.lib.history(lease=lid) if e['type'] == 'revoked_lease_settled']

    def test_revoked_lease_settles_next_tick_and_unblocks_unquarantine(self):
        d = self.online_physical()
        loan = self.borrow()
        self.assertEqual(loan['state'], 'active')
        lid = loan['lease']['id']
        self.revoke_by_connection_change(d)
        lease = self.lib.lease(lid)
        self.assertEqual(lease['recorded_state'], 'revoked')
        self.assertEqual(lease['reason'], 'connection_changed')
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        # Next tick: the revoked lease has no pending operation, so it closes
        # mechanically with the same outcome as a manual reconcile.
        self.lib.reconcile()
        lease = self.lib.lease(lid)
        self.assertEqual(lease['recorded_state'], 'closed')
        self.assertEqual(lease['reason'], 'revoked_settled')
        self.assertIsNotNone(lease['closed_at'])
        self.assertEqual(self.lib.request(loan['id'])['state'], 'closed')
        events = self.settled(lid)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['device'], d['id'])
        self.assertEqual(events[0]['payload']['previous_reason'], 'connection_changed')
        # Occupancy released: the quarantined device auto-releases on evidence.
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'available')
        releases = [e for e in self.lib.history(device=d['id']) if e['type'] == 'auto_unquarantined']
        self.assertEqual(len(releases), 1)

    def test_revoked_lease_with_pending_operation_is_not_settled(self):
        d = self.online_physical()
        loan = self.borrow()
        lid = loan['lease']['id']
        self.revoke_by_connection_change(d)
        self.assertEqual(self.lib.lease(lid)['recorded_state'], 'revoked')
        with self.lib.tx():
            op = self.lib._operation(self.lib.device(d['id']), None, 'prepare')
        self.lib.reconcile()
        self.assertEqual(self.lib.lease(lid)['recorded_state'], 'revoked')
        self.assertEqual(self.settled(lid), [])
        # Once the operation resolves, the next tick settles the lease.
        with self.lib.tx():
            self.lib.db.execute("UPDATE operations SET state='completed' WHERE id=?", (op,))
        self.lib.reconcile()
        self.assertEqual(self.lib.lease(lid)['recorded_state'], 'closed')
        self.assertEqual(len(self.settled(lid)), 1)

    def test_active_lease_is_never_settled(self):
        self.online_physical()
        loan = self.borrow()
        lid = loan['lease']['id']
        self.lib.reconcile()
        self.lib.reconcile()
        lease = self.lib.lease(lid)
        self.assertEqual(lease['recorded_state'], 'active')
        self.assertEqual(lease['state'], 'active')
        self.assertEqual(self.settled(lid), [])

    def test_restart_revocation_stays_manual(self):
        # Restart fencing carries no fresh per-device evidence: occupancy is
        # retained for the operator even with no pending operation.
        d = self.online_physical()
        loan = self.borrow()
        lid = loan['lease']['id']
        self.lib.db.close()
        self.lib = Library(self.root / 'data', self.adapter,
                           clock=lambda: self.mono, wall=lambda: self.wall)
        lease = self.lib.lease(lid)
        self.assertEqual(lease['recorded_state'], 'revoked')
        self.assertEqual(lease['reason'], 'coordinator_restart')
        self.lib.reconcile()
        self.assertEqual(self.lib.lease(lid)['recorded_state'], 'revoked')
        self.assertEqual(self.settled(lid), [])


if __name__ == '__main__':
    unittest.main()
