import json
import tempfile
import unittest
from pathlib import Path

from device_library.adapter import FakeAdapter
from device_library.core import Library


class AutoUnquarantineTests(unittest.TestCase):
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

    def online_physical(self, serial='phone'):
        d = self.lib.register('physical', 'phone', {'hardware_serial': serial, 'model': 'Pixel 7', 'serials': [serial]})
        f = self.adapter.read()
        f['devices'] = {d['id']: {'online': True, 'serial': serial, 'identity': serial, 'transport': '1'}}
        self.fixture.write_text(json.dumps(f))
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'available')
        return d

    def quarantine(self, device_id):
        with self.lib.tx():
            self.lib.db.execute("UPDATE devices SET state='quarantined' WHERE id=?", (device_id,))

    def releases(self, device_id):
        return [e for e in self.lib.history(device=device_id) if e['type'] == 'auto_unquarantined']

    def test_clean_online_releases_after_two_ticks_and_emits_event(self):
        d = self.online_physical()
        self.quarantine(d['id'])
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'available')
        events = self.releases(d['id'])
        self.assertEqual(len(events), 1)
        payload = events[0]['payload']
        self.assertEqual(payload['passes'], 2)
        self.assertEqual(payload['serial'], 'phone')
        self.assertEqual(payload['transport'], '1')
        self.assertEqual(payload['identity'], 'phone')
        self.assertIn('evidence', payload)

    def test_single_passing_tick_does_not_release(self):
        d = self.online_physical()
        self.quarantine(d['id'])
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.assertEqual(self.releases(d['id']), [])

    def test_pending_operation_between_ticks_resets_count(self):
        d = self.online_physical()
        self.quarantine(d['id'])
        self.lib.reconcile()
        with self.lib.tx():
            op = self.lib._operation(self.lib.device(d['id']), None, 'prepare')
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        with self.lib.tx():
            self.lib.db.execute("UPDATE operations SET state='succeeded' WHERE id=?", (op,))
        # Count was reset by the pending-operation tick: one clean pass is not enough.
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.assertEqual(self.releases(d['id']), [])
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'available')
        self.assertEqual(len(self.releases(d['id'])), 1)

    def test_identity_change_does_not_release(self):
        d = self.online_physical()
        self.quarantine(d['id'])
        f = self.adapter.read()
        f['devices'][d['id']]['serial'] = 'phone-replugged'
        self.fixture.write_text(json.dumps(f))
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        # The changed tick counts nothing; only one stable tick has passed since.
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.assertEqual(self.releases(d['id']), [])

    def test_open_lease_does_not_release(self):
        d = self.online_physical()
        r = self.lib.borrow('borrower', 'session', 'k', {'kind': 'physical', 'task': 't'}, self.token)
        self.lib.tick()
        self.assertEqual(self.lib.request(r['id'])['state'], 'active')
        self.assertEqual(self.lib.device(d['id'])['state'], 'loaned')
        self.quarantine(d['id'])
        self.lib.reconcile()
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.assertEqual(self.releases(d['id']), [])

    def test_offline_does_not_release(self):
        d = self.online_physical()
        self.quarantine(d['id'])
        f = self.adapter.read()
        f['devices'][d['id']]['online'] = False
        self.fixture.write_text(json.dumps(f))
        self.lib.reconcile()
        self.lib.reconcile()
        self.assertEqual(self.lib.device(d['id'])['state'], 'quarantined')
        self.assertEqual(self.releases(d['id']), [])


if __name__ == '__main__':
    unittest.main()
