import base64
import importlib.util
import hashlib
import json
from pathlib import Path
import subprocess
import struct
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('secure_boot',sys.argv.pop(1))
boot=importlib.util.module_from_spec(spec);spec.loader.exec_module(boot)


class SecureBootStages(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        self.root=Path(self.directory.name);self.state=self.root/'state';self.state.mkdir()
        self.efi=self.root/'efi';self.efi.mkdir()
        self.patchers=[patch.object(boot,'EFI',self.efi)]
        for p in self.patchers:p.start();self.addCleanup(p.stop)

    def test_wrong_firmware_never_reaches_enrollment(self):
        with patch.object(boot,'run',return_value=b'kvm'),patch.object(boot,'pcr',return_value=bytes(32)),patch.object(Path,'read_text',return_value='Unvalidated vendor'):
            with self.assertRaisesRegex(RuntimeError,'not passed'):boot.profile()

    def test_missing_secure_policy_rejects_before_firmware_operations(self):
        (self.state/'approved-plan.json').write_text(json.dumps({'id':'test'}))
        with patch.object(boot,'baseline') as baseline:
            with self.assertRaisesRegex(RuntimeError,'Exact secure boot policy'):boot.preflight(self.state,object())
        baseline.assert_not_called()

    def test_certificate_policy_change_invalidates_preflight(self):
        (self.state/'approved-plan.json').write_text(json.dumps(dict(bootPolicy='secure-boot-tpm',includeMicrosoftCertificates=True,bootSecurity={'firmwarePolicyDigest':'old'})))
        with patch.object(boot,'baseline',return_value={'firmwarePolicyDigest':'changed'}):
            with self.assertRaisesRegex(RuntimeError,'changed since approval'):boot.preflight(self.state,object())
        self.assertFalse((self.state/'secure-boot-baseline.json').exists())

    def final_marker(self):
        luks='11111111-2222-3333-4444-555555555555'
        esp='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
        marker=dict(version=1,profile=boot.PROFILE_ID,planID='test',expectedPCR7=bytes(32).hex(),
                    variables={'SecureBoot':base64.b64encode(b'\x01').decode()},
                    authority=base64.b64encode(b'public-authority').decode(),espUUID=esp,luksUUID=luks,installerBootID='before')
        marker['tokenDigest']=hashlib.sha256(b'{}').hexdigest()
        (self.state/'secure-boot.json').write_text(json.dumps(marker))
        (self.efi/('SetupMode-'+boot.GLOBAL)).write_bytes(bytes([7,0,0,0,0]))
        (self.efi/('LoaderDevicePartUUID-'+boot.LOADER_GUID)).write_bytes(bytes(4)+(esp+'\0').encode('utf-16-le'))
        return marker

    def final_observation(self,ancestry=None,unseal=True):
        marker=self.final_marker();original_read=Path.read_text;original_bytes=Path.read_bytes
        def read_text(path,*args,**kwargs):
            if str(path)=='/etc/keystone/install-id':return 'test'
            if str(path)=='/proc/sys/kernel/random/boot_id':return 'after'
            return original_read(path,*args,**kwargs)
        def read_bytes(path,*args,**kwargs):
            if str(path)=='/sys/kernel/security/tpm0/binary_bios_measurements':return b'measurements'
            return original_bytes(path,*args,**kwargs)
        def run(*args,**kwargs):
            if args[0]=='findmnt':return b'/dev/mapper/pool-root\n'
            if args[0]=='lsblk':return (ancestry if ancestry is not None else marker['luksUUID']).encode()
            if args[0]=='cryptsetup':
                if args[1]=='luksDump':return b'{"tokens":{}}'
                if not unseal:raise subprocess.CalledProcessError(1,args)
                self.assertIn('--token-only',args);self.assertIn('--test-passphrase',args)
                return b''
            self.fail('Unexpected host mutation/tool call')
        predictor=types.SimpleNamespace(validate_final=lambda *args:None)
        with patch.object(boot,'profile',return_value=boot.PROFILE_ID),patch.object(boot,'variables',return_value={'SecureBoot':b'\x01'}),patch.object(boot,'pcr',return_value=bytes(32)),patch.object(Path,'read_text',read_text),patch.object(Path,'read_bytes',read_bytes),patch.object(boot,'run',run):
            return boot.observe(self.state,predictor,'fixed-plugin-path')

    def test_final_observation_requires_exact_root_disk_and_token_only_unseal(self):
        result=self.final_observation()
        self.assertTrue(result['tpmUnlockVerified']);self.assertTrue(result['unattendedBootVerified'])
        self.assertNotIn('coldBootVerified',result)

    def test_wrong_running_root_cannot_claim_unattended_boot(self):
        with self.assertRaisesRegex(RuntimeError,'approved encrypted disk'):self.final_observation(ancestry='another-volume')

    def test_failed_token_only_unseal_does_not_claim_success(self):
        with self.assertRaises(subprocess.CalledProcessError):self.final_observation(unseal=False)



class DetachedPayloadVerification(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        self.esp=Path(self.directory.name)
        self.payloads={}
        for label in ('kernel','initrd'):
            path=self.esp/'EFI/nixos'/(label+'-test.efi')
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes((label+' payload').encode())
            self.payloads[label]=path
        for name in ('systemd/systemd-bootx64.efi','BOOT/BOOTX64.EFI'):
            path=self.esp/'EFI'/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'signed bootloader')
        self.stub=self.esp/'EFI/Linux/generation.efi';self.stub.parent.mkdir(parents=True)
        self.sections=[(b'.linux',b'\\EFI\\nixos\\kernel-test.efi'),
                       (b'.initrd',b'\\EFI\\nixos\\initrd-test.efi'),
                       (b'.linuxh',hashlib.sha256(self.payloads['kernel'].read_bytes()).digest()),
                       (b'.initrdh',hashlib.sha256(self.payloads['initrd'].read_bytes()).digest())]
        self.write_stub()

    def write_stub(self,sections=None):
        sections=self.sections if sections is None else sections
        image=bytearray(512+512*len(sections));image[:2]=b'MZ'
        struct.pack_into('<I',image,60,64);image[64:68]=b'PE\0\0'
        struct.pack_into('<HH',image,68,0x8664,len(sections));struct.pack_into('<H',image,84,240)
        struct.pack_into('<H',image,88,0x20b);struct.pack_into('<I',image,148,512)
        for index,(name,value) in enumerate(sections):
            entry=328+40*index;offset=512+512*index
            image[entry:entry+8]=name.ljust(8,b'\0')
            struct.pack_into('<IIII',image,entry+8,len(value),4096*(index+1),512,offset)
            image[offset:offset+len(value)]=value
            # Nonzero alignment padding must never become part of the hash/path.
            image[offset+len(value):offset+512]=b'x'*(512-len(value))
        self.stub.write_bytes(image)

    def verify(self):
        calls=[]
        def run(*args):
            self.assertEqual(args[:3],('sbverify','--cert','public-cert'))
            calls.append(Path(args[3]));return b''
        with patch.object(boot,'run',side_effect=run):boot.verify_boot_artifacts(self.esp,Path('public-cert'))
        return calls

    def test_signed_entrypoints_and_raw_virtual_size_hashes(self):
        calls=self.verify()
        self.assertIn(self.esp/'EFI/BOOT/BOOTX64.EFI',calls)
        self.assertIn(self.stub,calls)
        self.assertFalse(set(self.payloads.values()) & set(calls))
        self.assertEqual(len(calls),3)

    def test_changed_payload_rejected(self):
        self.payloads['initrd'].write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError,'hash mismatch'):self.verify()

    def test_orphan_unsigned_payload_rejected(self):
        (self.esp/'EFI/nixos/initrd-orphan.efi').write_bytes(b'orphan')
        with self.assertRaisesRegex(RuntimeError,'Unreferenced'):self.verify()

    def test_signature_failure_precedes_section_read(self):
        with patch.object(boot,'run',side_effect=subprocess.CalledProcessError(1,['sbverify'])),patch.object(boot,'thin_stub_sections') as parser:
            with self.assertRaises(subprocess.CalledProcessError):boot.verify_boot_artifacts(self.esp,Path('cert'))
        parser.assert_not_called()

    def test_payload_symlink_rejected(self):
        original=self.payloads['initrd'];outside=self.esp/'outside';original.rename(outside);original.symlink_to(outside)
        with self.assertRaisesRegex(RuntimeError,'Unexpected EFI tree'):self.verify()

    def test_parent_directory_symlink_rejected(self):
        (self.esp/'EFI/nixos').rename(self.esp/'payloads');(self.esp/'EFI/nixos').symlink_to(self.esp/'payloads',target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError,'Unexpected EFI tree'):self.verify()

    def test_payload_path_rejects_traversal_ambiguous_and_nul_values(self):
        values=[b'\\EFI\\nixos\\..\\initrd-test.efi',b'\\\\EFI\\nixos\\initrd-test.efi',
                b'\\EFI/nixos/initrd-test.efi',b'\\EFI\\nixos\\initrd-test.efi\0',
                b'\\EFI\\nixos\\initrd:test.efi',b'\\EFI\\nixos\\\\initrd-test.efi',b'\xff']
        for value in values:
            with self.subTest(value=value),self.assertRaises(RuntimeError):boot.payload_path(self.esp,value,'initrd')

    def test_duplicate_and_missing_sections_rejected(self):
        for sections in ([self.sections[0],self.sections[0],*self.sections[2:]],self.sections[:-1]):
            self.write_stub(sections)
            with self.assertRaises(RuntimeError):boot.thin_stub_sections(self.stub)

    def test_wrong_digest_size_rejected(self):
        self.write_stub([*self.sections[:3],(b'.initrdh',bytes(31))])
        with self.assertRaisesRegex(RuntimeError,'SHA-256'):boot.thin_stub_sections(self.stub)

    def test_invalid_pe_bounds_and_overlaps_rejected(self):
        edits=[(60,'<I',0xffffff),(84,'<H',0xffff),(328+20,'<I',1),
               (328+40+20,'<I',512),(328+40+12,'<I',4096),(328+16,'<I',0xffffff)]
        for offset,fmt,value in edits:
            self.write_stub();image=bytearray(self.stub.read_bytes());struct.pack_into(fmt,image,offset,value);self.stub.write_bytes(image)
            with self.subTest(offset=offset),self.assertRaises(RuntimeError):boot.thin_stub_sections(self.stub)

    def test_missing_fallback_rejected(self):
        (self.esp/'EFI/BOOT/BOOTX64.EFI').unlink()
        with self.assertRaisesRegex(RuntimeError,'firmware bootloaders'):self.verify()

    def test_unknown_efi_requires_signature(self):
        unknown=self.esp/'EFI/unknown.EfI';unknown.write_bytes(b'unsigned')
        def run(*args):
            if Path(args[-1])==unknown:raise subprocess.CalledProcessError(1,args)
            return b''
        with patch.object(boot,'run',side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):boot.verify_boot_artifacts(self.esp,Path('cert'))


unittest.main()
