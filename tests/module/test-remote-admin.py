import importlib.util
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('admin',sys.argv.pop(1))
admin=importlib.util.module_from_spec(spec); spec.loader.exec_module(admin)

class AdministrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.key='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIM1NyuEaSrBlFsZUkCsynrjD87YqDf4dQLarvtcfvjk4'
        self.metadata={'reason':'Test','authenticatedKeyFingerprint':admin.fingerprint(self.key)}
        self.config={'stateDirectory':self.tmp.name,'credentials':{'test':{'username':'ks-admin-test','publicKey':self.key}},'actions':[{'id':'proof','name':'Proof','reason':'Test','argv':['/immutable/true'],'wrapper':'/immutable/wrapper','systemdUnit':None}]}
    def test_root_action_uses_only_configured_argv(self):
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=self.metadata),patch.object(admin,'audit'),patch.object(admin,'run',return_value={'exitStatus':0,'stdout':'','stderr':''}) as run:
            self.assertEqual(admin.root_action(self.config,'proof')['exitStatus'],0)
            run.assert_called_once_with(['/immutable/true'])
    def test_unknown_action_and_caller_cannot_execute(self):
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=self.metadata),patch.object(admin,'run') as run:
            with self.assertRaises(admin.Rejected): admin.root_action(self.config,'shell')
            run.assert_not_called()
        with patch.object(admin.os,'geteuid',return_value=1000):
            with self.assertRaises(admin.Rejected): admin.root_action(self.config,'proof')
    def test_revoked_key_fails_even_on_an_existing_session(self):
        Path(self.tmp.name,'credentials.json').write_text(json.dumps({'test':{'revoked':True}}))
        with self.assertRaises(admin.Rejected): admin.credential(self.config,'test')
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=self.metadata),patch.object(admin,'run') as run:
            with self.assertRaises(admin.Rejected): admin.root_action(self.config,'proof')
            run.assert_not_called()
    def test_stale_missing_or_wrong_authenticated_key_cannot_execute_or_read_jobs(self):
        replacement='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOHC1tgtSd2k83D3r5XjRm3LLNY/xnXHhfhpDmxglAl8'
        self.config['credentials']['test']['publicKey']=None
        Path(self.tmp.name,'credentials.json').write_text(json.dumps({'test':{'publicKey':replacement,'revoked':False}}))
        for operation in ({'reason':'Test'}, {'jobID':'a'*32}):
            for authenticated in (None, 'SHA256:wrong', admin.fingerprint(self.key)):
                request={**operation,'authenticatedKeyFingerprint':authenticated}
                with self.subTest(operation=operation,authenticated=authenticated),patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=request),patch.object(admin,'run') as run,patch.object(admin,'job_status') as status:
                    with self.assertRaises(admin.Rejected): admin.root_action(self.config,'proof')
                    run.assert_not_called(); status.assert_not_called()
    def test_verified_key_is_audited_and_credential_lock_is_released_before_execution(self):
        def execute(argv):
            with open(Path(self.tmp.name,'lock'),'a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            return {'exitStatus':0,'stdout':'','stderr':''}
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=self.metadata),patch.object(admin,'audit') as audit,patch.object(admin,'run',side_effect=execute):
            admin.root_action(self.config,'proof')
            self.assertEqual([call.kwargs['keyFingerprint'] for call in audit.call_args_list], [self.metadata['authenticatedKeyFingerprint']]*2)
    def test_verified_key_can_read_job_status(self):
        request={'jobID':'a'*32,'authenticatedKeyFingerprint':admin.fingerprint(self.key)}
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=request),patch.object(admin,'job_status',return_value={'finished':False}) as status,patch.object(admin,'audit') as audit:
            self.assertEqual(admin.root_action(self.config,'proof'),{'finished':False})
            status.assert_called_once_with(self.config,self.config['actions'][0],'a'*32)
            self.assertEqual(audit.call_args.kwargs['keyFingerprint'],request['authenticatedKeyFingerprint'])
    def test_execute_and_job_status_forward_only_openssh_authenticated_fingerprint(self):
        user=type('User',(),{'pw_name':'ks-admin-test'})()
        auth=Path(self.tmp.name,'auth'); auth.write_text('publickey '+self.key+'\n')
        self.config['sudo']='/immutable/sudo'
        self.config['actions'][0]['systemdUnit']='proof@.service'
        for operation in ({'operation':'execute','actionID':'proof','reason':'Test'}, {'operation':'job-status','jobID':'a'*32}):
            request={'version':1,**operation}
            completed=type('Completed',(),{'returncode':0,'stdout':b'{"exitStatus":0}'})()
            with self.subTest(operation=operation),patch.object(admin.pwd,'getpwuid',return_value=user),patch.dict(os.environ,{'SSH_ORIGINAL_COMMAND':'keystone-admin-v1','SSH_USER_AUTH':str(auth)}),patch.object(admin,'read_request',return_value=request),patch.object(admin.subprocess,'run',return_value=completed) as run,patch.object(admin,'audit'):
                admin.dispatch(self.config,'test')
                forwarded=json.loads(run.call_args.kwargs['input'])
                self.assertEqual(forwarded['authenticatedKeyFingerprint'],admin.fingerprint(self.key))
    def test_client_cannot_add_shell_arguments_or_parameters(self):
        user=type('User',(),{'pw_name':'ks-admin-test'})()
        for request in [{'version':1,'operation':'execute','actionID':'proof','parameters':{'argv':['sh']}}, {'version':2,'operation':'capabilities'}]:
            with patch.object(admin.pwd,'getpwuid',return_value=user),patch.dict(os.environ,{'SSH_ORIGINAL_COMMAND':'keystone-admin-v1'}),patch.object(admin,'read_request',return_value=request):
                with self.assertRaises(admin.Rejected): admin.dispatch(self.config,'test')
    def test_forced_command_rejects_shell_and_subsystems(self):
        user=type('User',(),{'pw_name':'ks-admin-test'})()
        for original in ['', 'sh', 'keystone-admin-v1; id', 'internal-sftp']:
            with patch.object(admin.pwd,'getpwuid',return_value=user),patch.dict(os.environ,{'SSH_ORIGINAL_COMMAND':original}):
                with self.assertRaises(admin.Rejected): admin.dispatch(self.config,'test')
    def test_public_key_cannot_contain_authorized_keys_options(self):
        for key in ['command="sh" '+self.key, 'ssh-ed25519 not-base64', 'ssh-rsa AAAA']:
            with self.assertRaises((admin.Rejected,ValueError)): admin.fingerprint(key)
    def test_job_cannot_read_arbitrary_paths(self):
        with self.assertRaises(admin.Rejected): admin.job_status(self.config,self.config['actions'][0],'../../etc/shadow')
    def test_running_job_is_not_a_completed_success(self):
        action={**self.config['actions'][0],'systemdUnit':'proof@.service'}
        self.config['systemctl']='/immutable/systemctl'
        job='b'*32
        admin.save_job(self.config,job,{'actionID':'proof','unit':'proof@'+job+'.service','finished':False})
        with patch.object(admin,'run',return_value={'exitStatus':0,'stdout':'ActiveState=activating\nSubState=start\nResult=success\nExecMainStatus=0\n','stderr':''}):
            self.assertFalse(admin.job_status(self.config,action,job)['finished'])
    def test_failed_prestart_does_not_report_success(self):
        action={**self.config['actions'][0],'systemdUnit':'proof@.service'}
        self.config['systemctl']='/immutable/systemctl'
        job='a'*32
        admin.save_job(self.config,job,{'actionID':'proof','unit':'proof@'+job+'.service','finished':False})
        with patch.object(admin,'run',return_value={'exitStatus':0,'stdout':'ActiveState=failed\nResult=exit-code\nExecMainStatus=0\n','stderr':''}):
            self.assertNotEqual(admin.job_status(self.config,action,job)['exitStatus'],0)
    def test_exceptional_execution_has_correlated_audit(self):
        with patch.object(admin.os,'geteuid',return_value=0),patch.dict(os.environ,{'SUDO_USER':'ks-admin-test'}),patch.object(admin,'read_request',return_value=self.metadata),patch.object(admin,'audit') as audit,patch.object(admin,'run',side_effect=admin.Rejected('Timeout')):
            with self.assertRaises(admin.Rejected): admin.root_action(self.config,'proof')
            event,=audit.call_args.args
            self.assertEqual(event,'action-finish')
            self.assertEqual(audit.call_args.kwargs['action'],'proof')
            self.assertEqual(audit.call_args.kwargs['exitStatus'],1)
    def test_output_and_execution_are_bounded(self):
        with self.assertRaises(admin.Rejected): admin.run([sys.executable,'-c','import time; time.sleep(5)'],timeout=0.02)
        with self.assertRaises(admin.Rejected): admin.run([sys.executable,'-c','print("x"*1100000)'])

unittest.main()
