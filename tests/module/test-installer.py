#!/usr/bin/env python3
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('installer',sys.argv.pop(1))
m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)

class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.keys=[]
        with tempfile.TemporaryDirectory() as directory:
            for index in range(2):
                file=Path(directory)/str(index)
                subprocess.run([shutil.which('ssh-keygen'),'-t','ed25519','-N','','-f',str(file)],check=True,stdout=subprocess.DEVNULL)
                cls.keys.append(file.with_suffix('.pub').read_text().strip())
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.config=dict(stateDirectory=self.temp.name,live=True,experimental=False,sshKeygen=shutil.which('ssh-keygen'),admin='/not-executed',systemctl='/not-executed',zoneinfo=os.environ.get('TZDIR','/usr/share/zoneinfo'),openssl=shutil.which('openssl'))
        self.i=m.Installer(self.config)
        self.enrolled=[]; self.i.enroll=lambda name,key: self.enrolled.append((name,key))
        self.device=dict(path='/dev/disk/by-id/test',model='Test disk',serial='TEST-001',bytes=64*1024**3)
        self.i.disks=lambda: [self.device]
        self.profile=dict(fullName='Test Owner',username='test',hostname='keystone-test',timezone='UTC',locale='en_US')
        self.key=dict(publicKey=self.keys[0],kind='ssh')
        raw_dispatch=self.i.dispatch
        def authenticated_dispatch(operation,payload,account,authenticated=None):
            if authenticated is None:
                key=self.keys[0] if account=='ks-admin-owner' else self.i.state.get('recoveryKey') if account=='ks-admin-recovery' else None
                authenticated=m.fingerprint(key) if key else None
            return raw_dispatch(operation,payload,account,authenticated)
        self.i.dispatch=authenticated_dispatch
        self.addCleanup(patch.stopall)
        patch.object(m,'boot_id',return_value='boot-one').start()
    def own(self):
        self.i.dispatch('claim',self.key,'ks-bootstrap')
        with patch.object(m,'run',return_value=b''):
            self.i.dispatch('verify-owner',{},'ks-admin-owner')
        self.i.state['bootstrapClosed']=True; self.i.save()
    def test_claim_requires_key_connection_before_ownership(self):
        self.i.dispatch('claim',self.key,'ks-bootstrap')
        self.assertFalse(self.i.identity()['claimed'])
        with self.assertRaises(m.Rejected): self.i.dispatch('disks',{},'ks-bootstrap')
        with self.assertRaises(m.Rejected): self.i.dispatch('disks',{},'ks-admin-owner')
        with patch.object(m,'run',return_value=b''): self.i.dispatch('verify-owner',{},'ks-admin-owner')
        self.assertTrue(self.i.identity()['claimed'])
        self.assertFalse(self.i.identity()['bootstrapClosed'])
        with self.assertRaises(m.Rejected): self.i.dispatch('disks',{},'ks-admin-owner')
        with self.assertRaises(m.Rejected): self.i.dispatch('claim',self.key,'ks-bootstrap')
    def test_duplicate_claim_is_idempotent_and_competitors_fail(self):
        self.i.dispatch('claim',self.key,'ks-bootstrap'); self.i.dispatch('claim',self.key,'ks-bootstrap')
        with self.assertRaises(m.Rejected): self.i.dispatch('claim',dict(publicKey=self.keys[1],kind='ssh'),'ks-bootstrap')
        self.assertFalse(self.i.identity()['claimed'])
    def test_boot_change_and_expiration_invalidate_pending_claim(self):
        self.i.dispatch('claim',self.key,'ks-bootstrap')
        with patch.object(m,'boot_id',return_value='boot-two'):
            with self.assertRaises(m.Rejected): self.i.dispatch('verify-owner',{},'ks-admin-owner')
        self.i.state['pending']['expires']=0
        with self.assertRaises(m.Rejected): self.i.dispatch('verify-owner',{},'ks-admin-owner')
    def test_software_keys_and_malformed_keys_fail(self):
        for key in [dict(publicKey=self.keys[0],kind='software-debug'),dict(publicKey='invalid',kind='ssh'),dict(publicKey=self.keys[0]+'\nother',kind='ssh')]:
            with self.assertRaises(m.Rejected): self.i.dispatch('claim',key,'ks-bootstrap')
        self.config['experimental']=True
        self.i.dispatch('claim',dict(publicKey=self.keys[0],kind='software-debug'),'ks-bootstrap')
    def test_exact_plan_disk_and_recovery_required(self):
        self.own(); plan=self.i.dispatch('plan',dict(disk=self.device,profile=self.profile),'ks-admin-owner')
        approval=dict(planID=plan['id'],confirmation=plan['confirmation'],disk=self.device,profile=self.profile,recoveryAcknowledged=True)
        with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
        self.i.state.update(recoveryPrivate='test-only',diskUnlock='test-only')
        bad={**approval,'profile':{**self.profile,'hostname':'another-host'}}
        with self.assertRaises(m.Rejected): self.i.dispatch('install',bad,'ks-admin-owner')
        self.i.disks=lambda: []
        with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
        self.i.disks=lambda: [self.device]
        with patch.object(m,'run',return_value=b''):
            result=self.i.dispatch('install',approval,'ks-admin-owner')
        self.assertEqual(result['id'],plan['id'])
        with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
        restored=m.Installer(self.config)
        self.assertEqual(restored.state['job']['id'],plan['id'])
    def test_plan_expiration_and_boot_binding(self):
        self.own(); plan=self.i.dispatch('plan',dict(disk=self.device,profile=self.profile),'ks-admin-owner')
        approval=dict(planID=plan['id'],confirmation=plan['confirmation'],disk=self.device,profile=self.profile,recoveryAcknowledged=True)
        self.i.state.update(recoveryPrivate='test-only',diskUnlock='test-only')
        with patch.object(m,'boot_id',return_value='another-boot'):
            with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
        plan['expires']=0
        with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
    def test_installed_host_rejects_disk_planning_and_install(self):
        self.own(); self.i.config['live']=False
        with self.assertRaises(m.Rejected): m.Installer.disks(self.i)
        with self.assertRaises(m.Rejected): self.i.dispatch('install',{},'ks-admin-owner')
    def test_recovery_generation_and_replacement(self):
        self.own(); kit=self.i.dispatch('recovery-kit',{},'ks-admin-owner')
        self.assertEqual(kit['format'],2); self.assertEqual(len(kit['diskUnlock']),64)
        self.assertTrue(kit['adminPrivateKey']); self.assertEqual(self.enrolled[-1][0],'recovery')
        with self.assertRaises(m.Rejected): self.i.dispatch('recover',self.key,'ks-bootstrap')
        self.i.dispatch('recover',dict(publicKey=self.keys[1],kind='ssh'),'ks-admin-recovery')
        self.assertEqual(self.enrolled[-1][0],'owner')
        self.assertEqual(self.i.state['owner']['publicKey'],' '.join(self.keys[1].split()[:2]))
        self.assertIsNotNone(self.i.state['pending'])
        with self.assertRaises(m.Rejected): self.i.dispatch('verify-owner',{},'ks-admin-owner')
        with patch.object(m,'run',return_value=b''):
            self.i.dispatch('verify-owner',{},'ks-admin-owner',m.fingerprint(self.keys[1]))
    def test_root_operations_are_named_and_account_scoped(self):
        self.own()
        for account in ['root','nobody','ks-admin-other']:
            with self.assertRaises(m.Rejected): self.i.dispatch('identity',{},account)
            with self.assertRaises(m.Rejected): self.i.dispatch('plan',{},account)
        with self.assertRaises(m.Rejected): self.i.dispatch('shell',{'command':'id'},'ks-admin-owner')

if __name__=='__main__': unittest.main()
