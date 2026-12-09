"""Run the original socket contract with a native client; optionally a native server."""
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import test_library

BIN = ROOT / 'rust/target/release/device-library'
NATIVE_SERVER = '--native-server' in sys.argv
if NATIVE_SERVER:
    sys.argv.remove('--native-server')


class SocketContract(test_library.SocketTests):
    def start(self, init=False):
        if not NATIVE_SERVER:
            return super().start(init)
        if self.proc and self.proc.poll() is not None:
            self.proc.communicate()
        args = [BIN, '--test-runtime', self.runtime, 'serve', '--data-dir', self.data,
                '--fake-fixture', self.fixture]
        if init:
            args.append('--init')
        self.proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if self.proc.poll() is not None:
                self.fail(self.proc.communicate())
            if (self.runtime / 'coordinator.sock').is_socket():
                try:
                    if self.rpc('doctor')['ok']:
                        return
                except test_library.Fault:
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

    def setUp(self):
        super().setUp()
        def restore(data, source, *, runtime):
            code, response = self.cli('restore', str(source), '--data-dir', str(data),
                                      credential=runtime / 'operator.credential')
            self.assertEqual(code, 0, response)
            return response['result']
        patcher = patch.object(test_library, 'restore', restore)
        patcher.start()
        self.addCleanup(patcher.stop)
        if NATIVE_SERVER:
            def server(data, *, initialize=False, test_runtime, fixture=None):
                args = [BIN, '--test-runtime', test_runtime, 'serve', '--data-dir', data]
                if initialize:
                    args.append('--init')
                if fixture:
                    args.extend(['--fake-fixture', fixture])
                proc = subprocess.run(args, capture_output=True, text=True, timeout=5)
                result = json.loads(proc.stdout)
                if not result['ok']:
                    raise test_library.Fault(result['reason'])
                self.fail('unexpected native coordinator start')
            patcher = patch.object(test_library, 'Server', server)
            patcher.start()
            self.addCleanup(patcher.stop)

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
