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
    def test_legacy_root_revocation_matches_idle_root_only(self):
        for title in ['sshd: root@notty','sshd-session: root [priv]','sshd-session: root']:
            self.assertIsNotNone(m.re.search(m.ROOT_SSH_SESSION_PATTERN,title))
        for title in ['sshd: /nix/store/bin/sshd -D','sshd-session: ks-admin-owner','sshd-session: root-other','keystone-install-worker','python3 installer.py --close-bootstrap']:
            self.assertIsNone(m.re.search(m.ROOT_SSH_SESSION_PATTERN,title))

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
    def test_preauthenticated_bootstrap_has_no_operations_after_owner_verification(self):
        self.own()
        for operation,payload in [('identity',{}),('claim',self.key)]:
            with self.subTest(operation=operation),self.assertRaises(m.Rejected):
                self.i.dispatch(operation,payload,'ks-bootstrap')
        self.assertEqual(self.i.dispatch('identity',{},'ks-admin-owner')['hostID'],self.i.state['hostID'])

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
    def test_installed_recovery_does_not_require_boot_or_service_health(self):
        self.own(); self.i.dispatch('recovery-kit',{},'ks-admin-owner')
        self.i.config['live']=False
        self.i.state['job']=dict(id='installed-job',complete=False,failed=True,phase='verifyingHost')
        self.i.status=lambda: self.fail('Recovery must not depend on boot or K3s health')
        marker=Path('/etc/keystone/install-id')
        original_is_file=Path.is_file; original_read=Path.read_text
        with patch.object(Path,'is_file',lambda path: True if path==marker else original_is_file(path)), \
             patch.object(Path,'read_text',lambda path,*args,**kwargs: 'installed-job' if path==marker else original_read(path,*args,**kwargs)):
            self.i.dispatch('recover',dict(publicKey=self.keys[1],kind='ssh'),'ks-admin-recovery')
        self.assertEqual(self.i.state['owner']['publicKey'],' '.join(self.keys[1].split()[:2]))
        self.assertFalse(self.i.state['job']['complete'])
        self.assertIsNotNone(self.i.state['pending'])

    def test_recovery_rejects_live_job_and_unproven_installed_target(self):
        self.own(); self.i.dispatch('recovery-kit',{},'ks-admin-owner')
        self.i.state['job']=dict(id='installed-job',complete=False,failed=True)
        replacement=dict(publicKey=self.keys[1],kind='ssh')
        with self.assertRaises(m.Rejected): self.i.dispatch('recover',replacement,'ks-admin-recovery')
        self.i.config['live']=False
        marker=Path('/etc/keystone/install-id')
        original_is_file=Path.is_file; original_read=Path.read_text
        with patch.object(Path,'is_file',lambda path: True if path==marker else original_is_file(path)), \
             patch.object(Path,'read_text',lambda path,*args,**kwargs: 'wrong-job' if path==marker else original_read(path,*args,**kwargs)):
            with self.assertRaises(m.Rejected): self.i.dispatch('recover',replacement,'ks-admin-recovery')
        self.i.state.pop('job')
        with self.assertRaises(m.Rejected): self.i.dispatch('recover',replacement,'ks-admin-recovery')

    def test_root_operations_are_named_and_account_scoped(self):
        self.own()
        for account in ['root','nobody','ks-admin-other']:
            with self.assertRaises(m.Rejected): self.i.dispatch('identity',{},account)
            with self.assertRaises(m.Rejected): self.i.dispatch('plan',{},account)
        with self.assertRaises(m.Rejected): self.i.dispatch('shell',{'command':'id'},'ks-admin-owner')

    def secure(self):
        return dict(version=1,hostID=self.i.state['hostID'],observedAt=1,uefi=True,tpm2=True,
                    setupMode=True,secureBootEnforced=False,enrollmentReady=True,
                    unattendedSupported=True,firmwarePolicyDigest='0'*64,blockers=[])

    def test_secure_plan_rejects_unknown_readiness_and_unknown_policy(self):
        self.own()
        for policy in ['secure-boot-tpm','unknown-policy']:
            with self.assertRaises(m.Rejected):
                self.i.dispatch('plan',dict(disk=self.device,profile=self.profile,bootPolicy=policy),'ks-admin-owner')
        self.assertNotIn('plan',self.i.state)

    def test_secure_plan_binds_policy_and_changed_firmware(self):
        self.own()
        security=self.secure()
        self.i.boot_security=lambda: security
        plan=self.i.dispatch('plan',dict(disk=self.device,profile=self.profile,bootPolicy='secure-boot-tpm'),'ks-admin-owner')
        self.assertEqual(plan['bootPolicy'],'secure-boot-tpm')
        self.assertTrue(plan['includeMicrosoftCertificates'])
        self.i.state.update(recoveryPrivate='test-only',diskUnlock='test-only')
        approval=dict(planID=plan['id'],confirmation=plan['confirmation'],disk=self.device,
                      profile=self.profile,recoveryAcknowledged=True,bootPolicy='secure-boot-tpm')
        bad={key:value for key,value in approval.items() if key!='bootPolicy'}
        with self.assertRaises(m.Rejected): self.i.dispatch('install',bad,'ks-admin-owner')
        security['setupMode']=False
        with self.assertRaises(m.Rejected): self.i.dispatch('install',approval,'ks-admin-owner')
        self.assertNotIn('job',self.i.state)

    def test_observation_time_does_not_invalidate_firmware_policy(self):
        before=self.secure(); after={**before,'observedAt':2,'ownerVerified':True}
        self.assertEqual(self.i.boot_digest(before),self.i.boot_digest(after))

    def test_certificate_digest_is_part_of_reviewed_policy(self):
        before={**self.secure(),'firmwarePolicyDigest':'certificate-one'}
        after={**before,'firmwarePolicyDigest':'certificate-two'}
        self.assertNotEqual(self.i.boot_digest(before),self.i.boot_digest(after))

    def test_blockers_and_inconsistent_firmware_cannot_start_secure_plan(self):
        self.own()
        for invalid in [{**self.secure(),'blockers':['firmware needs attention']},
                        {**self.secure(),'secureBootEnforced':True}]:
            self.i.boot_security=lambda: invalid
            with self.assertRaises(m.Rejected):
                self.i.dispatch('plan',dict(disk=self.device,profile=self.profile,bootPolicy='secure-boot-tpm'),'ks-admin-owner')

    def test_secure_completion_requires_all_observed_boot_evidence(self):
        self.own(); self.config['live']=False
        self.i.state['plan']={'bootPolicy':'secure-boot-tpm'}
        self.i.state['job']=dict(id='test',complete=False,failed=False,phase='rebooting')
        self.i.boot_security=lambda: {**self.secure(),'setupMode':False,'secureBootEnforced':True,'ownerVerified':True}
        marker=Path('/etc/keystone/install-id')
        original_exists=Path.exists; original_read=Path.read_text
        with patch.object(Path,'exists',lambda path: True if path==marker else original_exists(path)), \
             patch.object(Path,'read_text',lambda path,*args,**kwargs: 'test' if path==marker else original_read(path,*args,**kwargs)), \
             patch.object(m.subprocess,'run',return_value=subprocess.CompletedProcess([],0)):
            status=self.i.status()
        self.assertFalse(status['complete'])
        self.assertEqual(status['phase'],'verifyingHost')

    def test_pre_erasure_failure_is_explicit_and_never_retried(self):
        self.own()
        self.i.state['job']=dict(id='test',complete=False,failed=True,phase='failed',message='Stopped')
        with patch.object(m,'run') as command:
            status=self.i.status()
        self.assertIn('your disk was not erased',status['message'])
        self.assertTrue(status['failed']);self.assertFalse(status['complete'])
        command.assert_not_called()

    def test_failure_after_destructive_marker_never_claims_disk_untouched(self):
        self.own()
        (Path(self.temp.name)/'destructive-started').touch()
        self.i.state['job']=dict(id='test',complete=False,failed=True,phase='failed',message='Stopped')
        self.assertNotIn('not erased',self.i.status()['message'])

if __name__=='__main__': unittest.main()
