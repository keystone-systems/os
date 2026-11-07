import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('admin', sys.argv.pop(1))
admin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admin)

class DeviceEnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.keys = []
        for name in ('host', 'owner', 'mac'):
            subprocess.run([shutil.which('ssh-keygen'), '-t', 'ed25519', '-N', '', '-f', str(self.path/name)], check=True, stdout=subprocess.DEVNULL)
            self.keys.append(' '.join((self.path/(name+'.pub')).read_text().split()[:2]))
        self.config = dict(stateDirectory=self.tmp.name, hostKeyFile=str(self.path/'host.pub'), sshKeygen=shutil.which('ssh-keygen'), credentials={
            'owner': dict(username='ks-admin-owner', publicKey=self.keys[1], canEnroll=True),
            'device-1': dict(username='ks-admin-device-1', publicKey=None, canEnroll=True, enrollmentTarget=True),
            'device-2': dict(username='ks-admin-device-2', publicKey=None, canEnroll=False, enrollmentTarget=True),
            'recovery': dict(username='ks-admin-recovery', publicKey=None)}, actions=[])
        self.payload = dict(id='a'*32, expires=int(time.time())+600, hostPublicKey=self.keys[0], slot='device-1', publicKey=self.keys[2], label='My Mac', scope='host-administration', credentialKind='secure-enclave')
    def call(self, operation='device-enroll', payload=None, actor='owner', authenticated=None):
        request = dict(operation=operation, payload=self.payload if payload is None else payload, authenticatedKeyFingerprint=authenticated or admin.fingerprint(self.keys[1]))
        with patch.object(admin.os, 'geteuid', return_value=0), patch.dict(os.environ, {'SUDO_USER':'ks-admin-'+actor}), patch.object(admin, 'read_request', return_value=request), patch.object(admin, 'audit'):
            return admin.device_management(self.config)
    def test_adds_mac_without_replacing_owner_and_mac_can_approve_inverse(self):
        result = self.call()
        self.assertEqual(result['username'], 'ks-admin-device-1')
        self.assertEqual(admin.credential(self.config, 'owner')[1], self.keys[1])
        self.assertEqual(admin.credential(self.config, 'device-1')[1], self.keys[2])
        roster = self.call('device-info', {}, actor='device-1', authenticated=admin.fingerprint(self.keys[2]))
        self.assertTrue(roster['canEnroll'])
        self.assertEqual(len(roster['devices']), 2)
        self.assertNotIn('device-1', roster['availableSlots'])
        self.assertEqual((self.path/'credentials.json').stat().st_mode & 0o777, 0o600)
    def test_no_request_or_denial_changes_nothing(self):
        self.assertFalse((self.path/'credentials.json').exists())
        self.call('device-info', {})
        self.assertFalse((self.path/'credentials.json').exists())
    def test_root_and_enrollment_authority_required(self):
        self.config['credentials']['owner']['canEnroll'] = False
        with self.assertRaises(admin.Rejected): self.call()
        with patch.object(admin.os, 'geteuid', return_value=1000):
            with self.assertRaises(admin.Rejected): admin.device_management(self.config)
    def test_rejects_wrong_host_expiry_scope_slot_key_and_arguments(self):
        for change in [dict(hostPublicKey=self.keys[2]), dict(expires=1), dict(expires=int(time.time())+10000), dict(scope='shell'), dict(slot='owner'), dict(slot='../../root'), dict(publicKey='command="sh" '+self.keys[2]), dict(label='Mac\nadmin'), dict(command='sh'), dict(credentialKind='software-debug')]:
            with self.subTest(change=change), self.assertRaises((admin.Rejected, ValueError)):
                self.call(payload={**self.payload, **change})
        self.assertFalse((self.path/'credentials.json').exists())
    def test_duplicate_claim_cannot_replace_occupied_key(self):
        self.call()
        with self.assertRaises(admin.Rejected): self.call(payload={**self.payload, 'id':'b'*32})
        self.assertEqual(admin.credential(self.config,'device-1')[1], self.keys[2])
    def test_replay_stays_rejected_after_slot_revocation(self):
        self.call()
        entries = admin.ledger(self.config); entries['device-1']={'revoked':True}
        (self.path/'credentials.json').write_text(json.dumps(entries))
        with self.assertRaises(admin.Rejected): self.call()
    def test_changed_or_revoked_actor_rejected_on_existing_session(self):
        with self.assertRaises(admin.Rejected): self.call(authenticated=admin.fingerprint(self.keys[2]))
        (self.path/'credentials.json').write_text(json.dumps({'owner':{'revoked':True}}))
        with self.assertRaises(admin.Rejected): self.call()
    def test_duplicate_key_cannot_fill_another_slot(self):
        with self.assertRaises(admin.Rejected): self.call(payload={**self.payload, 'publicKey':self.keys[1]})
    def test_enrollment_persists_and_audits_exact_keys(self):
        with patch.object(admin, 'audit') as audit, patch.object(admin.os, 'geteuid', return_value=0), patch.dict(os.environ, {'SUDO_USER':'ks-admin-owner'}), patch.object(admin, 'read_request', return_value=dict(operation='device-enroll', payload=self.payload, authenticatedKeyFingerprint=admin.fingerprint(self.keys[1]))):
            admin.device_management(self.config)
            self.assertEqual(audit.call_args.args[0], 'device-enrolled')
            self.assertEqual(audit.call_args.kwargs['targetKeyFingerprint'], admin.fingerprint(self.keys[2]))
        self.assertEqual(self.call('device-info', {})['devices'][0]['slot'], 'owner')
        self.assertEqual(admin.credential(self.config, 'device-1')[1], self.keys[2])

unittest.main()
