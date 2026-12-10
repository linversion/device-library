"""Exercise the Rust CLI and coordinator through their public interfaces."""
import json
import os
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fixture_socket import rpc

ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("DEVICE_LIBRARY_TEST_BIN", ROOT / "rust/target/release/device-library")).resolve()


class SocketContract(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="dl-", dir="/tmp")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.runtime = self.root / "r"
        self.data = self.root / "data"
        self.fixture = self.root / "fixture.json"
        self.fixture.write_text("{}")
        self.proc = None
        self.addCleanup(self.stop)
        self.start(True)

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.proc:
            self.proc.communicate()
            self.proc = None

    def rpc(self, command, args=None, token=""):
        return rpc(self.runtime, command, args, token)

    def restore(self, source):
        code, reply = self.cli("restore", source, "--data-dir", self.data,
                               credential=self.runtime / "operator.credential")
        self.assertEqual(code, 0, reply)
        return reply["result"]

    def start(self, init=False, *, capacity=None):
        if self.proc and self.proc.poll() is not None:
            self.proc.communicate()
        args = [BIN, '--test-runtime', self.runtime, 'serve', '--data-dir', self.data,
                '--fake-fixture', self.fixture]
        if init:
            args.append('--init')
        if capacity is not None:
            args.extend(['--emulator-capacity', str(capacity)])
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if self.proc.poll() is not None:
                self.fail(self.proc.communicate())
            if (self.runtime / 'coordinator.sock').is_socket():
                try:
                    if self.rpc('doctor')['ok']:
                        return
                except (FileNotFoundError, ConnectionRefusedError):
                    pass
            time.sleep(.05)
        self.fail('native socket not ready')

    def cli(self, *args, credential=None):
        cmd = [BIN, '--test-runtime', self.runtime]
        if credential:
            cmd.extend(['--credential-file', credential])
        p = subprocess.run([*cmd, *args], capture_output=True, text=True, timeout=10)
        self.assertTrue(p.stdout, p.stderr)
        return p.returncode, json.loads(p.stdout)

    def test_capacity_persists_across_restart(self):
        self.assertEqual(self.rpc("doctor")["result"]["emulator_capacity"], 3)
        self.stop()
        self.start(capacity=1)
        self.assertEqual(self.rpc("doctor")["result"]["emulator_capacity"], 1)
        self.stop()
        self.start()
        self.assertEqual(self.rpc("doctor")["result"]["emulator_capacity"], 1)

    def test_invalid_capacity_refused_on_startup(self):
        self.stop()
        for invalid in (0, 65):
            with self.subTest(capacity=invalid):
                code, reply = self.cli("serve", "--data-dir", self.data, "--fake-fixture",
                                       self.fixture, "--emulator-capacity", str(invalid))
                self.assertNotEqual(code, 0)
                self.assertEqual(reply["reason"], "invalid_emulator_capacity")

    def test_cli_devices_list_claims_carry_task_label(self):
        admin=(self.runtime/'operator.credential').read_text()
        spec={'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)
        credential=self.root/'borrower.token'
        code,out=self.cli('borrow','--kind','emulator','--borrower','b','--session','s',
                          '--request-key','k','--owner-pid',str(os.getpid()),'--wait','3',
                          '--task','Verify the menu bar task label.',credential=credential)
        self.assertEqual(code,0,out)
        lease=out['result']['lease']
        for _ in range(60):
            inventory=self.rpc('devices')['result']
            if inventory['claims']:break
            time.sleep(.1)
        self.assertTrue(inventory['claims'],'no claim appeared')
        for claim in inventory['claims']:
            self.assertIn('task',claim)
        by_device={c['device']:c['task'] for c in inventory['claims']}
        self.assertEqual(by_device.get(lease['device']),'Verify the menu bar task label.')
        shown=self.cli('lease','show',lease['id'],credential=credential)[1]['result']
        self.assertEqual(shown['task'],'Verify the menu bar task label.')

    def test_cli_devices_list_exposes_physical_lease_task_on_device(self):
        admin=(self.runtime/'operator.credential').read_text()
        task='Play Mahjong original mode through the end of level 6 on Pixel 7'
        spec={'hardware_serial':'pixel','model':'Pixel 7','serials':['pixel']}
        device=self.rpc('register',{'kind':'physical','alias':'Pixel 7','spec':spec},admin)['result']
        self.fixture.write_text(json.dumps({'devices':{device['id']:{
            'online':True,'serial':'pixel','transport':'1','identity':'pixel'}}}))
        self.rpc('reconcile',token=admin)
        inventory=self.rpc('devices')['result']
        listed=next(d for d in inventory['devices'] if d['id']==device['id'])
        self.assertNotIn('task',listed)

        credential=self.root/'physical-borrower.token'
        code,out=self.cli('borrow','--kind','physical','--borrower','b','--session','s',
                          '--request-key','physical-task','--owner-pid',str(os.getpid()),
                          '--wait','3','--task',task,credential=credential)
        self.assertEqual(code,0,out)
        for _ in range(60):
            inventory=self.rpc('devices')['result']
            listed=next(d for d in inventory['devices'] if d['id']==device['id'])
            if listed.get('task')==task:break
            time.sleep(.1)
        self.assertEqual(listed.get('task'),task)
        self.assertEqual(inventory['claims'],[])

    def test_cli_real_owner_exit_automatically_returns_emulator(self):
        admin=(self.runtime/'operator.credential').read_text()
        spec={'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)
        owner=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
        try:
            credential=self.root/'owner.token'
            code,out=self.cli('borrow','--kind','emulator','--borrower','b','--session','s',
                              '--request-key','owned','--task','Run the checkout flow regression tests.',
                              '--owner-pid',str(owner.pid),'--wait','3',credential=credential)
            self.assertEqual(code,0,out)
            lease=out['result']['lease'];lid=lease['id']
            self.assertGreater(lease['remaining_seconds'],1795)
            self.assertEqual(lease['owner_process']['pid'],owner.pid)
            owner.terminate();owner.wait(5)
            for _ in range(60):
                result=self.cli('lease','show',lid,credential=credential)[1]['result']
                if result['state']=='closed':break
                time.sleep(.1)
            self.assertEqual(result['state'],'closed',result)
            inventory=self.rpc('devices')['result']
            self.assertEqual(inventory['devices'][0]['state'],'available')
            self.assertEqual(inventory['claims'],[])
        finally:
            if owner.poll() is None:owner.terminate();owner.wait(5)

    def test_cli_lifecycle_restart_backup_restore(self):
        admin=(self.runtime/'operator.credential').read_text()
        spec={'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.assertTrue(self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)['ok'])
        credential=self.root/'borrower.token'
        command=('borrow','--kind','emulator','--borrower','independent','--session','s','--request-key','key',
                 '--task','Run the checkout flow regression tests.','--owner-pid',str(os.getpid()),'--wait','3')
        code,out=self.cli(*command,credential=credential)
        self.assertEqual(code,0,out);lid=out['result']['lease']['id']
        self.assertEqual(out['result']['lease']['owner_process']['pid'],os.getpid())
        self.assertEqual(credential.stat().st_mode&0o777,0o600)
        again=self.cli(*command,credential=credential)[1]
        self.assertEqual(lid,again['result']['lease']['id'])
        self.assertTrue(self.cli('lease','renew',lid,credential=credential)[1]['ok'])
        backup=self.root/'backup.sqlite3'
        self.assertTrue(self.rpc('backup',{'path':str(backup)},admin)['ok'])
        self.proc.terminate();self.proc.wait(8);self.start()
        code,out=self.cli('lease','renew',lid,credential=credential);self.assertEqual(code,4,out)
        code,out=self.cli('return',lid,credential=credential)
        self.assertEqual(code,3,out)
        self.assertEqual(out['result']['next_action']['state'],'stopped')
        h=out['result']
        result=self.cli('handoff','acknowledge',h['id'],'--state','stopped',credential=credential)[1]
        self.assertEqual(result['result']['state'],'closed',result)
        self.proc.terminate();self.proc.wait(8)
        result=self.restore(backup)
        self.assertEqual(result['state'],'restored_quarantined')
        self.start();doctor=self.rpc('doctor');self.assertTrue(doctor['ok'])
        devices=self.rpc('devices')['result']['devices'];self.assertEqual(devices[0]['state'],'quarantined')

    def test_restore_corrupt_target_preserves_bytes_and_sidecars(self):
        admin=(self.runtime/'operator.credential').read_text()
        backup=self.root/'good.sqlite3'
        self.assertTrue(self.rpc('backup',{'path':str(backup)},admin)['ok'])
        self.proc.terminate();self.proc.wait(8)
        target=self.data/'ledger.sqlite3';bad=b'not a sqlite ledger; preserve me'
        target.write_bytes(bad)
        sidecar=Path(str(target)+'-journal');sidecar.write_bytes(b'old journal bytes')
        self.restore(backup)
        saved=list(self.data.glob('ledger.before-restore.*.sqlite3'))
        self.assertTrue(any(p.read_bytes()==bad for p in saved))
        self.assertFalse(sidecar.exists())
        self.assertTrue(any(p.read_bytes()==b'old journal bytes' for p in self.data.glob('ledger.before-restore-sidecar.*-journal')))
        self.start();self.assertTrue(self.rpc('doctor')['ok'])

    def test_cli_stopped_return_closes_lease_and_keeps_emulator_warm(self):
        admin=(self.runtime/'operator.credential').read_text()
        spec={'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)
        credential=self.root/'borrower.token'
        code,out=self.cli('borrow','--kind','emulator','--borrower','b','--session','s',
                          '--request-key','key','--task','Run the checkout flow regression tests.',
                          '--owner-pid',str(os.getpid()),'--wait','3',credential=credential)
        self.assertEqual(code,0,out)
        lid=out['result']['lease']['id']
        code,out=self.cli('return',lid,'--stopped','--wait','3',credential=credential)
        self.assertEqual(code,0,out)
        self.assertEqual(out['result']['state'],'closed')
        devices=self.rpc('devices')['result']
        self.assertEqual(devices['devices'][0]['state'],'available')
        self.assertEqual(len(devices['claims']),1)

    def test_retire_cli_requires_operator_and_stopped_attestation(self):
        admin=(self.runtime/'operator.credential').read_text()
        spec={'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        d=self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)['result']
        args={'id':d['id'],'reason':'storage recreated','stopped':True}
        self.assertFalse(self.rpc('retire',args)['ok'])
        code,out=self.cli('devices','retire',d['id'],'--reason','storage recreated','--old-client-stopped',credential=self.runtime/'operator.credential')
        self.assertEqual(code,0,out);self.assertEqual(out['result']['state'],'retired')
        new=self.rpc('register',{'kind':'emulator','alias':'fixture','spec':spec},admin)['result']
        self.assertNotEqual(new['id'],d['id'])

    def test_singleton_different_data_and_auth(self):
        code, reply = self.cli('serve', '--data-dir', self.root/'other', '--init',
                               '--fake-fixture', self.fixture)
        self.assertEqual((code, reply['reason']), (6, 'coordinator_already_running'))
        self.assertFalse(self.rpc('register',{'kind':'emulator','alias':'bad','spec':{}},'')['ok'])
        self.assertFalse((self.root/'other').exists())
        self.assertEqual(self.rpc('doctor')['result']['adapter'],'FakeAdapter')

    def test_delete_cli_auth_policy_audit_and_repeat(self):
        credential = self.runtime/'operator.credential'
        admin = credential.read_text()
        spec = {'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        d = self.rpc('register', {'kind':'emulator','alias':'obsolete','spec':spec}, admin)['result']
        code, out = self.cli('devices', 'delete', d['id'])
        self.assertEqual((code, out['reason']), (4, 'operator_credential_required'))
        code, out = self.cli('devices', 'delete', d['id'], credential=credential)
        self.assertEqual((code, out['reason']), (5, 'deletion_requires_retired'))
        code, out = self.cli('devices', 'delete', credential=credential)
        self.assertEqual((code, out['reason']), (2, 'deletion_requires_id'))
        self.rpc('retire', {'id':d['id'],'reason':'obsolete','stopped':True}, admin)
        code, out = self.cli('devices', 'delete', d['id'], credential=credential)
        self.assertEqual(code, 0, out)
        self.assertEqual(out['schema_version'], 1)
        self.assertTrue(out['ok'])
        self.assertEqual(out['result'], {'state':'deleted','id':d['id']})
        self.assertEqual(self.rpc('devices')['result']['devices'], [])
        self.assertEqual(self.rpc('devices')['result']['claims'], [])
        code, audit = self.cli('audit', 'export', '--device', d['id'])
        self.assertEqual(code, 0, audit)
        event = [e for e in audit['result']['events'] if e['type']=='device_deleted'][0]
        self.assertEqual(event['payload']['registration']['spec'], spec)
        self.assertEqual(event['payload']['registration']['alias'], 'obsolete')
        self.assertEqual(event['payload']['actor'], {'uid':os.getuid(),'role':'operator'})
        code, out = self.cli('devices', 'delete', d['id'], credential=credential)
        self.assertEqual((code, out['reason']), (2, 'device_not_found'))

    def test_operation_end_cli_auth_reason_and_attestation(self):
        credential = self.runtime/'operator.credential'
        admin = credential.read_text()
        spec = {'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.rpc('register', {'kind':'emulator','alias':'fixture','spec':spec}, admin)
        borrower = self.root/'borrower.token'
        code, out = self.cli('borrow','--kind','emulator','--borrower','b','--session','s',
                             '--request-key','key','--task','Run the checkout flow regression tests.',
                             '--owner-pid',str(os.getpid()),'--wait','3',credential=borrower)
        self.assertEqual(code, 0, out)
        lid = out['result']['lease']['id']
        code, out = self.cli('return', lid, credential=borrower)
        self.assertEqual(code, 3, out)
        op = out['result']['operation']
        # Operator credential and a reason are both mandatory.
        code, out = self.cli('operation', 'end', op, '--reason', 'verified ended')
        self.assertEqual((code, out['reason']), (4, 'operator_credential_required'))
        code, out = self.cli('operation', 'end', op, credential=credential)
        self.assertEqual((code, out['reason']), (2, 'operation_end_reason_required'))
        # The return operation is prepared at the current fence: refused without
        # the old-client-stopped attestation, attestable with it.
        code, out = self.cli('operation', 'end', op, '--reason', 'no evidence', credential=credential)
        self.assertEqual((code, out['reason']), (5, 'current_fence_operation_requires_old_client_stopped'))
        code, out = self.cli('operation', 'end', op, '--reason', 'borrower gone; verified nothing running',
                             '--old-client-stopped', credential=credential)
        self.assertEqual(code, 0, out)
        self.assertEqual(out['result']['state'], 'operator_verified_ended')
        shown = self.cli('operation', 'show', op)[1]
        self.assertEqual(shown['result']['state'], 'operator_verified_ended')

    def test_socket_borrow_requires_explicit_verifiable_owner(self):
        args={'borrower':'b','session':'s','key':'k','body':{'kind':'emulator'}}
        result=self.rpc('borrow',args,'t'*32)
        self.assertEqual(result['reason'],'borrow_requires_owner_pid')
        result=self.rpc('borrow',{**args,'owner_pid':True},'t'*32)
        self.assertEqual(result['reason'],'borrow_requires_owner_pid')

    def test_fake_runtime_cannot_use_real_adapter(self):
        code, reply = self.cli('serve', '--data-dir', self.root/'other')
        self.assertEqual((code, reply['reason']), (6, 'test_runtime_requires_fake_fixture'))

    def test_malformed_nonobject_does_not_kill_daemon(self):
        import socket
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
            s.connect(str(self.runtime/'coordinator.sock'));s.sendall(b'[]\n');result=json.loads(s.recv(4096))
        self.assertFalse(result['ok']);self.assertTrue(self.rpc('doctor')['ok'])


    def register(self):
        admin = (self.runtime/'operator.credential').read_text()
        spec = {'avd_name':'fixture','avd_path':'fixture','avd_identity':'fixture','sdk_root':'fixture'}
        self.rpc('register', {'kind':'emulator','alias':'fixture','spec':spec}, admin)

    def command(self, credential, *extra):
        return [str(BIN), '--test-runtime', str(self.runtime),
                '--credential-file', str(credential), *extra]

    def test_borrow_requires_nonblank_task(self):
        credential = self.root/'missing-task.token'
        base = ['borrow', '--kind', 'emulator', '--borrower', 'b', '--session', 's', '--request-key', 'key']
        for extra in ((), ('--task', ''), ('--task', ' \t  ')):
            with self.subTest(task=extra):
                code, out = self.cli(*base, *extra, credential=credential)
                self.assertEqual(code, 2, out)
                self.assertEqual(out['reason'], 'borrow_task_required')
                self.assertIn('what this device borrow is for', out['details']['remedy'])

    def test_task_cannot_be_an_identifier(self):
        base = ['borrow', '--kind', 'emulator', '--borrower', 'b', '--session', 'session-42',
                '--request-key', 'request-abc', '--device', 'device-7']
        for task in ('session-42', 'request-abc', 'device-7', 'checkout-test'):
            with self.subTest(task=task):
                code, out = self.cli(*base, '--task', task, credential=self.root/'identifier-task.token')
                self.assertEqual(code, 2, out)
                self.assertEqual(out['reason'], 'borrow_task_must_describe_purpose')
                self.assertIn('what this device borrow is for', out['details']['remedy'])

    def test_invalid_explicit_owner_pid_keeps_existing_validation(self):
        code, out = self.cli('borrow', '--kind', 'emulator',
                                  '--borrower', 'b', '--session', 's', '--request-key', 'invalid',
                                  '--task', 'Run the checkout flow regression tests.', '--owner-pid', '1', credential=self.root/'invalid-owner.token')
        self.assertEqual(code, 2, out)
        self.assertEqual(out['reason'], 'borrow_requires_owner_pid')

    def test_two_independent_short_shells_keep_stable_owner_until_it_exits(self):
        self.register(); owner = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            credential = self.root/'owner.token'
            args = self.command(credential, 'borrow', '--kind', 'emulator', '--borrower', 'b',
                                '--session', 's', '--request-key', 'short', '--task', 'Run the checkout flow regression tests.', '--wait', '3',
                                '--owner-pid', str(owner.pid))
            p = subprocess.run(['/bin/sh', '-c', shlex.join(args)+'; :'], cwd=ROOT,
                               capture_output=True, text=True, timeout=10)
            lease = json.loads(p.stdout)['result']['lease']; lid = lease['id']
            self.assertEqual(lease['owner_process']['pid'], owner.pid)
            # Allow maintenance to observe the first shell's exit before the second call.
            time.sleep(1.1)
            args = self.command(credential, 'lease', 'show', lid)
            p = subprocess.run(['/bin/sh', '-c', shlex.join(args)+'; :'], cwd=ROOT,
                               capture_output=True, text=True, timeout=10)
            self.assertTrue(json.loads(p.stdout)['result']['usable'])
            owner.terminate(); owner.wait(5)
            for _ in range(40):
                result = self.cli('lease', 'show', lid, credential=credential)[1]['result']
                if result['state']=='closed': break
                time.sleep(.1)
            self.assertEqual(result['state'], 'closed')
        finally:
            if owner.poll() is None: owner.terminate(); owner.wait(5)

    def test_client_can_delay_first_socket_write(self):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(str(self.runtime / 'coordinator.sock'))
            time.sleep(.15)
            client.sendall(b'{"command":"devices"}\n')
            with client.makefile('rb') as stream:
                result = json.loads(stream.readline())
        self.assertTrue(result['ok'], result)

    def test_recovery_replay_and_return_supersedes_resume(self):
        admin = (self.runtime / 'operator.credential').read_text()
        spec = dict.fromkeys(('avd_name','avd_path','avd_identity','sdk_root'), 'fixture')
        self.assertTrue(self.rpc('register', {'kind':'emulator','alias':'emu','spec':spec}, admin)['ok'])
        token = self.root / 'token'
        code, reply = self.cli('borrow', '--kind', 'emulator', '--borrower', 'qa', '--session', 's',
                               '--request-key', 'recover', '--owner-pid', str(os.getpid()),
                               '--wait', '4', '--task', 'Verify recovery acknowledgement replay.', credential=token)
        self.assertEqual(code, 0, reply)
        lease = reply['result']['lease']['id']
        _, reply = self.cli('recover', lease, '--kind', 'wake', credential=token)
        handoff = reply['result']['id']
        result = self.cli('handoff', 'acknowledge', handoff, '--state', 'paused', credential=token)[1]['result']
        self.assertTrue(result['resume_permitted'])
        again = self.cli('handoff', 'acknowledge', handoff, '--state', 'paused', credential=token)[1]['result']
        self.assertEqual(result, again)
        self.assertEqual(self.cli('return', lease, '--stopped', '--wait', '3', credential=token)[1]['result']['state'], 'closed')
        historical = self.cli('handoff', 'acknowledge', handoff, '--state', 'paused', credential=token)[1]['result']
        self.assertFalse(historical['resume_permitted'])
        self.assertEqual(historical['selector'], {})

    def test_find_queue_conflict_auth_and_cancel(self):
        token = self.root / 'token'
        cmd = ['borrow','--kind','physical','--borrower','qa','--session','s','--request-key','queue',
               '--owner-pid',str(os.getpid()),'--task','Verify queued request credentials.']
        code, reply = self.cli(*cmd, credential=token)
        self.assertEqual(code, 3, reply)
        request = reply['result']['id']
        self.assertEqual(self.cli(*cmd, credential=token)[1]['result']['id'], request)
        self.assertEqual(self.cli(*cmd[:-1], 'Verify conflicting request credentials.', credential=token)[1]['reason'], 'idempotency_conflict')
        self.assertEqual(self.cli('request','show',request)[1]['reason'], 'unauthorized')
        found = self.cli('request','find','--borrower','qa','--session','s','--request-key','queue',credential=token)
        self.assertEqual(found[1]['result']['id'], request)
        self.assertEqual(self.cli('request','cancel',request,credential=token)[1]['result']['state'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
