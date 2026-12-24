#!/usr/bin/env python3
"""On-demand installer behind keystone-admin-v1 and scoped sudo; never a daemon."""
import argparse
import base64
import fcntl
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import syslog
import tempfile
import time

class Rejected(Exception):
    pass

ROOT_SSH_SESSION_PATTERN = r'^(sshd|sshd-session): root(@| |$)'

ENV = {'PATH': '/run/current-system/sw/bin', 'LANG': 'C.UTF-8', 'SYSTEMD_PAGER': ''}

def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out); out.flush(); os.fsync(out.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(name): os.unlink(name)

def run(argv, data=None, timeout=15):
    result = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=timeout, env=ENV)
    if result.returncode: raise Rejected('Host operation failed; inspect private host diagnostics')
    if len(result.stdout) > 1048576: raise Rejected('Host output limit exceeded')
    return result.stdout

def audit(operation, account, outcome, state=None, authenticated=None):
    syslog.openlog('keystone-installer', syslog.LOG_PID, syslog.LOG_AUTHPRIV)
    state=state or {}
    syslog.syslog(syslog.LOG_NOTICE, json.dumps(dict(operation=operation, account=account, result=outcome, host=platform.node(), hostID=state.get('hostID'), authenticatedKeyFingerprint=authenticated, jobID=(state.get('job') or {}).get('id'), timestamp=int(time.time()))))

def fingerprint(key):
    parts=key.split()
    return 'SHA256:'+base64.b64encode(hashlib.sha256(base64.b64decode(parts[1],validate=True)).digest()).decode().rstrip('=')

def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()

class Installer:
    def __init__(self, config):
        self.config = config
        self.directory = Path(config['stateDirectory'])
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.directory / 'state.json'
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {'schema': 2, 'hostID': secrets.token_hex(16), 'claimed': False}
        if self.state.get('schema') != 2: raise Rejected('Legacy installer state requires explicit migration')
    def save(self): atomic(self.path, self.state)
    def boot_security(self):
        helper = self.config.get('bootSecurityHelper')
        if not helper:
            return dict(version=1,hostID=self.state['hostID'],observedAt=int(time.time()),
                        uefi=False,tpm2=False,setupMode=None,secureBootEnforced=None,
                        enrollmentReady=False,unattendedSupported=False,
                        blockers=['This installer cannot report verified boot readiness.'])
        command=[self.config['python'],helper,'--state-directory',str(self.directory)]
        if self.config.get('secureBootHelper'):
            command+=['--secure-helper',self.config['secureBootHelper'],'--predictor',self.config['bootPredictor'],
                      '--tpm-plugin',self.config['tpmPluginPath']]
        result=json.loads(run(command,timeout=35))
        if result.get('version')!=1 or result.get('hostID')!=self.state['hostID']:
            raise Rejected('Boot inventory identity mismatch')
        result['ownerVerified']=self.state.get('claimed') is True and not self.state.get('pending')
        if self.config['live'] and not self.state.get('job'):
            result['eligibleDiskCount']=len(self.disks())
            if result['eligibleDiskCount']==0:
                result['enrollmentReady']=False
                result['blockers'].append('No eligible installation disk with a stable identifier is available.')
        return result
    def boot_digest(self, value):
        # Observation time and owner verification are not firmware policy.
        fields={key:value.get(key) for key in ('version','hostID','uefi','tpm2','setupMode','secureBootEnforced','enrollmentReady','unattendedSupported','firmwarePolicyDigest')}
        return hashlib.sha256(json.dumps(fields,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def secure_readiness(self):
        value=self.boot_security()
        if not (value.get('version')==1 and value.get('hostID')==self.state['hostID']
                and isinstance(value.get('firmwarePolicyDigest'),str)
                and re.fullmatch(r'[a-f0-9]{64}',value['firmwarePolicyDigest'])
                and value.get('uefi') is True and value.get('tpm2') is True
                and value.get('enrollmentReady') is True and value.get('unattendedSupported') is True
                and value.get('blockers')==[]
                and ((value.get('setupMode') is True and value.get('secureBootEnforced') is False)
                     or (value.get('setupMode') is False and value.get('secureBootEnforced') is True))):
            raise Rejected('Firmware preparation or verified unattended boot support is required')
        return value
    def identity(self):
        return dict(hostID=self.state['hostID'], claimed=self.state.get('claimed', False),
                    experimental=self.config['experimental'], mode='installer' if self.config['live'] else 'installed',
                    bootstrapClosed=self.state.get('bootstrapClosed', False),bootSecurity=self.boot_security())
    def check_key(self, value):
        if not isinstance(value, dict) or set(value) != {'publicKey', 'kind'}: raise Rejected('Expected an SSH public key and provider description')
        key, kind = value['publicKey'], value['kind']
        if not isinstance(key, str) or len(key)>8192 or '\n' in key or '\r' in key: raise Rejected('Invalid SSH key')
        if kind not in ('secure-enclave', 'ssh', 'hardware', 'software-debug'): raise Rejected('Unknown key provider')
        if kind == 'software-debug' and not self.config['experimental']: raise Rejected('Debug software keys require an experimental host')
        if len(key.split()) < 2 or key.split()[0] not in ('ecdsa-sha2-nistp256','ssh-ed25519','sk-ecdsa-sha2-nistp256@openssh.com','sk-ssh-ed25519@openssh.com'): raise Rejected('Unsupported SSH key')
        run([self.config['sshKeygen'], '-l', '-f', '-'], key.encode())
        return {'publicKey': ' '.join(key.split()[:2]), 'kind': kind}
    def enroll(self, name, key):
        run([self.config['admin'], '--enroll', name], key.encode())
    def pending_owner(self, value):
        key = self.check_key(value)
        self.state['owner'] = key
        self.state['pending'] = dict(bootID=boot_id(), expires=int(time.time())+600)
        if not self.state.get('job'): self.state.pop('plan', None)
        self.save()
        self.enroll('owner', key['publicKey'])
    def require_owner(self, account):
        if account != 'ks-admin-owner' or not self.state.get('claimed') or self.state.get('pending') or (self.config['live'] and not self.state.get('bootstrapClosed')):
            raise Rejected('Verify the enrolled owner connection first')
    def disks(self):
        if not self.config['live'] or self.state.get('job'): raise Rejected('Disk planning is unavailable on installed or installing hosts')
        raw = json.loads(run([self.config['lsblk'], '--json','--bytes','--paths','--output','PATH,TYPE,MODEL,SERIAL,SIZE,RO,RM,MOUNTPOINTS']))
        def mounted(device):
            return any(x for x in device.get('mountpoints', [])) or any(mounted(x) for x in device.get('children', []))
        links = sorted(Path('/dev/disk/by-id').glob('*'))
        result = []
        for d in raw['blockdevices']:
            if d['type']!='disk' or d.get('ro') or d.get('rm') or int(d['size'])<32*1024**3 or mounted(d) or not (d.get('serial') or '').strip(): continue
            link = next((p for p in links if '-part' not in p.name and str(p.resolve())==d['path']), None)
            if link: result.append(dict(path=str(link),model=(d.get('model') or '').strip(),serial=d['serial'].strip(),bytes=int(d['size'])))
        return result
    def profile(self, value):
        if not isinstance(value, dict) or set(value) != {'fullName','username','hostname','timezone','locale'}: raise Rejected('Invalid owner profile')
        if not all(isinstance(v,str) and len(v)<=200 and '\n' not in v and '\r' not in v for v in value.values()): raise Rejected('Invalid profile values')
        if not value['fullName'].strip() or value['username'] in ('root','ks-bootstrap','ks-admin-owner','ks-admin-recovery') or not re.fullmatch(r'[a-z_][a-z0-9_-]{0,30}',value['username']): raise Rejected('Invalid owner name')
        if not re.fullmatch(r'[a-z][a-z0-9-]{0,62}',value['hostname']) or value['hostname'].endswith('-'): raise Rejected('Invalid hostname')
        timezone=Path(self.config['zoneinfo']) / value['timezone']
        if not re.fullmatch(r'[A-Za-z0-9_+/-]{1,100}',value['timezone']) or '..' in value['timezone'] or not timezone.is_file(): raise Rejected('Invalid timezone')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]{1,80}',value['locale']): raise Rejected('Invalid locale')
        return value
    def recovery(self):
        if self.state.get('job'): raise Rejected('Recovery export is closed after installation starts')
        if not self.state.get('recoveryPrivate'):
            # OpenSSL supplies PKCS#8 P-256 material; OpenSSH supplies SSH encoding.
            with tempfile.TemporaryDirectory(dir=self.directory) as directory:
                private=Path(directory)/'recovery.pem'
                private.write_bytes(run([self.config['openssl'],'genpkey','-algorithm','EC','-pkeyopt','ec_paramgen_curve:prime256v1']))
                private.chmod(0o600)
                public=run([self.config['sshKeygen'],'-y','-f',str(private)]).decode().strip()
                der=run([self.config['openssl'],'pkcs8','-topk8','-nocrypt','-outform','DER','-in',str(private)])
            self.state['recoveryPrivate']=base64.b64encode(der).decode()
            self.state['recoveryKey']=public
            self.state['diskUnlock']=secrets.token_hex(32)
            self.save()
        self.enroll('recovery', self.state['recoveryKey'])
        return dict(hostID=self.state['hostID'],adminPrivateKey=self.state['recoveryPrivate'],diskUnlock=self.state['diskUnlock'],format=2)
    def status(self):
        job=self.state.get('job')
        if not job: raise Rejected('No installation has started')
        path=self.directory/'job-progress.json'
        if path.exists():
            progress=json.loads(path.read_text())
            if progress.get('id')==job['id'] and not job.get('complete') and not job.get('failed'):
                job.update(progress)
        marker=Path('/etc/keystone/install-id')
        if not self.config['live'] and marker.exists() and marker.read_text().strip()==job['id']:
            result=subprocess.run([self.config['systemctl'],'is-active','--quiet','k3s.service'],env=ENV)
            if self.state.get('plan',{}).get('bootPolicy')=='secure-boot-tpm':
                security=self.boot_security()
                job['bootSecurity']=security
                verified=(security.get('version')==1 and security.get('hostID')==self.state['hostID']
                          and security.get('setupMode') is False
                          and security.get('blockers')==[]
                          and all(security.get(key) is True for key in ('uefi','tpm2','unattendedSupported','secureBootEnforced','ownerVerified','tpmUnlockVerified','unattendedBootVerified')))
                if not verified:
                    job.update(complete=False,phase='verifyingHost',message='Secure Boot, owner, TPM unlock and unattended boot verification are required')
                elif result.returncode==0:
                    job.update(complete=True,failed=False,phase='complete',progress=1,message='Secure Boot, TPM disk unlock and owner verified')
                else:
                    job.update(complete=False,phase='verifyingHost',progress=0.95,message='Secure Boot and TPM unlock verified; waiting for the Kubernetes foundation')
            elif result.returncode==0: job.update(complete=True,failed=False,phase='complete',progress=1,message='Installed system and Kubernetes are healthy; owner verified')
        elif self.config['live'] and not job.get('failed') and job.get('phase') not in ('awaiting-reboot','rebooting'):
            raw=run([self.config['systemctl'],'show','keystone-install.service','--property=ActiveState,Result'])
            fields=dict(line.split('=',1) for line in raw.decode().splitlines() if '=' in line)
            if fields.get('ActiveState')=='failed' or fields.get('Result','success')!='success':
                job.update(failed=True,phase='failed',message='Installation stopped; inspect the private host log')
        if self.config['live'] and job.get('failed') and not (self.directory/'destructive-started').exists():
            job['message']='Build/installation stopped before disk changes; your disk was not erased. Use an updated ISO before starting setup again.'
        self.save()
        return job
    def dispatch(self, operation, payload, account, authenticated=None):
        if operation=='identity':
            if account not in ('ks-bootstrap','ks-admin-owner','ks-admin-recovery'): raise Rejected('Account not permitted')
            if account=='ks-bootstrap' and self.state.get('claimed'): raise Rejected('Bootstrap access is closed')
            return self.identity()
        if operation=='claim':
            if account!='ks-bootstrap' or not self.config['live'] or self.state.get('claimed'): raise Rejected('Bootstrap claim is closed')
            key=self.check_key(payload)
            pending=self.state.get('pending')
            if pending and pending.get('bootID')==boot_id() and pending.get('expires',0)>time.time() and self.state.get('owner')!=key: raise Rejected('Another owner claim is pending')
            if self.state.get('owner')!=key or not pending or pending.get('bootID')!=boot_id() or pending.get('expires',0)<=time.time(): self.pending_owner(key)
            else: self.enroll('owner',key['publicKey'])
            return self.identity()
        expected = self.state.get('owner',{}).get('publicKey') if account=='ks-admin-owner' else self.state.get('recoveryKey') if account=='ks-admin-recovery' else None
        if not expected or authenticated != fingerprint(expected): raise Rejected('Authenticated SSH key does not match the current credential')
        if operation=='verify-owner':
            if account!='ks-admin-owner' or not self.state.get('owner'): raise Rejected('Enrolled owner SSH authentication required')
            pending=self.state.get('pending')
            if pending and (pending.get('bootID')!=boot_id() or pending['expires']<=time.time()): raise Rejected('Pending claim expired; repeat bootstrap enrollment')
            self.state['claimed']=True; self.state.pop('pending',None); self.save()
            if self.config['live'] and not self.state.get('bootstrapClosed'):
                run([self.config['systemctl'],'start','--no-block','keystone-bootstrap-close.service'])
            return self.identity()
        if operation=='recover':
            if account!='ks-admin-recovery' or not self.state.get('claimed'): raise Rejected('Recovery SSH credential required')
            job=self.state.get('job')
            if self.config['live']:
                if job: raise Rejected('Recovery cannot replace ownership during a live installation job')
            else:
                # Recovery restores administrator access even when boot/TPM or
                # K3s health is degraded. The authenticated recovery key and
                # installed marker establish the target; health is not authority.
                marker=Path('/etc/keystone/install-id')
                if not job or not marker.is_file() or marker.read_text().strip()!=job.get('id'):
                    raise Rejected('Recovery requires the matching installed system marker')
            self.pending_owner(payload)
            return self.identity()
        self.require_owner(account)
        if operation=='disks': return self.disks()
        if operation=='plan':
            if set(payload) not in ({'disk','profile'},{'disk','profile','bootPolicy'}): raise Rejected('Unexpected plan fields')
            policy=payload.get('bootPolicy')
            if policy is not None and policy!='secure-boot-tpm': raise Rejected('Unknown boot policy')
            security=self.secure_readiness() if policy else None
            disk=payload['disk']; profile=self.profile(payload['profile'])
            if disk not in self.disks(): raise Rejected('Disk identity changed or is not eligible')
            plan=dict(id=secrets.token_hex(16),disk=disk,profile=profile,confirmation='ERASE '+disk['serial']+' '+disk['path'],expires=int(time.time())+900,bootID=boot_id())
            if policy:
                plan.update(bootPolicy=policy,bootSecurity=security,bootSecurityDigest=self.boot_digest(security),includeMicrosoftCertificates=True)
            self.state['plan']=plan; self.save(); return plan
        if operation=='recovery-kit': return self.recovery()
        if operation=='install':
            plan=self.state.get('plan')
            if not self.config['live'] or self.state.get('job') or not plan or plan['expires']<=time.time() or plan['bootID']!=boot_id(): raise Rejected('A current installation plan is required')
            expected={'planID','confirmation','disk','profile','recoveryAcknowledged'}
            if plan.get('bootPolicy'):
                expected.add('bootPolicy')
                if payload.get('bootPolicy')!=plan['bootPolicy']: raise Rejected('The reviewed boot policy is required')
                if self.boot_digest(self.secure_readiness())!=plan['bootSecurityDigest']: raise Rejected('Firmware state changed since review; nothing was erased')
            if set(payload)!=expected or payload['planID']!=plan['id'] or payload['confirmation']!=plan['confirmation'] or payload['disk']!=plan['disk'] or payload['profile']!=plan['profile'] or payload['recoveryAcknowledged'] is not True: raise Rejected('The exact reviewed plan and recovery acknowledgment are required')
            if not self.state.get('recoveryPrivate') or not self.state.get('diskUnlock'): raise Rejected('Export recovery material before erasing')
            if plan['disk'] not in self.disks(): raise Rejected('Disk changed since approval; nothing was erased')
            atomic(self.directory/'approved-plan.json',plan)
            self.state['job']=dict(id=plan['id'],phase='starting',progress=0.05,message='Preparing installation',complete=False,failed=False)
            if plan.get('bootPolicy'):
                self.state['job'].update(bootPolicy=plan['bootPolicy'],bootSecurity=plan['bootSecurity'])
            self.save()
            try: run([self.config['systemctl'],'start','--no-block','keystone-install.service'])
            except Exception:
                self.state['job'].update(phase='failed',failed=True,message='Could not start installer; inspect host diagnostics'); self.save(); raise
            return self.state['job']
        if operation=='status': return self.status()
        if operation=='fleet':
            name=self.state.get('plan',{}).get('profile',{}).get('hostname','keystone')
            return [dict(id=name,name=name,role='Server',detail='Connected through SSH',symbol='server.rack',simulatedOnline=False)]
        raise Rejected('Unknown installer operation')

def close_bootstrap(config):
    if not Installer(config).state.get('claimed'): raise Rejected('No verified owner')
    # Avahi watches its service directory. Retire the unclaimed installer hint
    # after verification without editing the immutable store target or adding
    # a long-running publisher. Installed hosts advertise their own claimed TXT.
    advertisement=Path('/etc/avahi/services/keystone.service')
    if advertisement.is_symlink(): advertisement.unlink()
    for transient in (Path('/run/keystone-bootstrap-password'), Path('/run/issue.d/10-keystone-bootstrap.issue')):
        try: transient.unlink(missing_ok=True)
        except OSError: pass
    run([config['usermod'],'-L','ks-bootstrap'])
    if config['rootBootstrap']: run([config['usermod'],'-L','root'])
    subprocess.run([config['pkill'],'-KILL','-u','ks-bootstrap'],env=ENV,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if config['rootBootstrap']:
        # PAM may move SSH sessions out of sshd's service cgroup. Terminate
        # only remote sshd login sessions; never pkill all root processes.
        sessions=run([config['loginctl'],'list-sessions','--no-legend','--no-pager']).decode().splitlines()
        for session in sessions:
            identifier=session.split()[0] if session.split() else ''
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}',identifier): continue
            details=run([config['loginctl'],'show-session',identifier,'--property=Service,Name,Remote']).decode()
            fields=dict(line.split('=',1) for line in details.splitlines() if '=' in line)
            if fields.get('Service') in ('sshd','sshd-session') and fields.get('Name')=='root':
                run([config['loginctl'],'terminate-session',identifier])
    if config['rootBootstrap']:
        # PAM may move sshd monitors outside the daemon cgroup. Idle transports
        # may also have no loginctl session. Revoke only root SSH process titles,
        # never arbitrary root processes or the independently named owner account.
        subprocess.run([config['pkill'],'-KILL','-u','root','-f',ROOT_SSH_SESSION_PATTERN],env=ENV,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        # Legacy unrestricted root password transports may authenticate with -N
        # before PAM creates a loginctl session. Kill their root-owned monitors
        # through sshd's cgroup; account locking alone cannot revoke that session.
        # This explicit compatibility mode interrupts owner transports as well.
        subprocess.run([config['systemctl'],'kill','--kill-whom=all','sshd.service'],env=ENV,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        run([config['systemctl'],'restart','sshd.service'])
    # Restricted account locking and per-user termination close bootstrap access.
    # The default flow has no sshd configuration changes. A restart would kill
    # the newly verified owner's connection and require hardware authentication
    # again. A previously authenticated idle bootstrap transport cannot bypass
    # the dispatcher's claimed-state gate when it opens a later channel.
    directory=Path(config['stateDirectory'])
    with open(directory/'lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        installer=Installer(config)
        if not installer.state.get('claimed'): raise Rejected('No verified owner')
        installer.state['bootstrapClosed']=True; installer.save()

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--config',required=True); parser.add_argument('--close-bootstrap',action='store_true')
    args=parser.parse_args()
    if os.geteuid()!=0: raise Rejected('Root dispatcher required')
    policy=Path(args.config); info=policy.stat()
    if info.st_uid!=0 or info.st_mode & 0o022: raise Rejected('Policy must be root-owned and immutable to clients')
    config=json.loads(policy.read_text())
    if args.close_bootstrap: close_bootstrap(config); return
    signal.alarm(15)
    raw=sys.stdin.buffer.read(65537)
    signal.alarm(0)
    if len(raw)>65536: raise Rejected('Request too large')
    request=json.loads(raw)
    if not isinstance(request,dict) or set(request)-{'version','operation','payload','client','authenticatedKeyFingerprint'} or request.get('version')!=1: raise Rejected('Unsupported installer request')
    operation=request.get('operation','')
    allowed={'identity','claim','verify-owner','recover','disks','plan','recovery-kit','install','status','fleet'}
    if not isinstance(operation,str) or operation not in {'installer-'+name for name in allowed}: raise Rejected('Named installer operation required')
    account=os.environ.get('SUDO_USER','')
    directory=Path(config['stateDirectory']); directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    with open(directory/'lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        installer=Installer(config)
        installer.save()
        try: result=installer.dispatch(operation.removeprefix('installer-'),request.get('payload',{}),account,request.get('authenticatedKeyFingerprint'))
        except Exception:
            audit(operation,account,'rejected',installer.state,request.get('authenticatedKeyFingerprint')); raise
        audit(operation,account,'accepted',installer.state,request.get('authenticatedKeyFingerprint'))
    print(json.dumps({'version':1,'ok':True,'result':result}))

if __name__=='__main__':
    try: main()
    except (Rejected,ValueError,KeyError,TypeError,IndexError,OSError,subprocess.TimeoutExpired) as error:
        # Do not return exception text that could contain private request values.
        missing = isinstance(error,Rejected) and str(error)=='No installation has started'
        print(json.dumps({'version':1,'ok':False,'error':{'code':'no-installation' if missing else 'rejected','message':'No installation has started' if missing else 'Installer request rejected; check host state and reviewed inputs'}}))
        sys.exit(1)
