import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('boot_security', sys.argv.pop(1))
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)


class BootInventory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.efi = self.root / 'firmware/efi/efivars'
        self.efi.mkdir(parents=True)
        self.tpm = self.root / 'class/tpm/tpm0'
        self.tpm.mkdir(parents=True)
        (self.tpm / 'tpm_version_major').write_text('2\n')

    def variable(self, name, payload):
        (self.efi / (name + '-' + boot.EFI_GUID)).write_bytes(payload)

    def test_setup_mode_is_not_enforcement_or_hands_off_acceptance(self):
        self.variable('SetupMode', bytes([7,0,0,0,1]))
        self.variable('SecureBoot', bytes([7,0,0,0,0]))
        result = boot.inventory('host-one', self.root)
        self.assertTrue(result['enrollmentReady'])
        self.assertFalse(result['secureBootEnforced'])
        self.assertFalse(result['unattendedSupported'])
        self.assertEqual(result['hostID'], 'host-one')

    def test_firmware_bit_does_not_prove_tpm_unlock_or_cold_boot(self):
        self.variable('SetupMode', bytes([7,0,0,0,0]))
        self.variable('SecureBoot', bytes([7,0,0,0,1]))
        result = boot.inventory('host-one', self.root)
        self.assertTrue(result['secureBootEnforced'])
        self.assertNotIn('tpmUnlockVerified', result)
        self.assertNotIn('coldBootVerified', result)
        self.assertFalse(result['unattendedSupported'])

    def test_missing_and_malformed_firmware_state_is_unknown(self):
        for raw in [b'',bytes([7,0,0,0,2]),bytes([1])]:
            self.variable('SetupMode', raw)
            result = boot.inventory('host-one', self.root)
            self.assertIsNone(result['setupMode'])
            self.assertIsNone(result['secureBootEnforced'])
            self.assertFalse(result['enrollmentReady'])

    def test_missing_tpm_prevents_enrollment(self):
        self.variable('SetupMode', bytes([7,0,0,0,1]))
        self.variable('SecureBoot', bytes([7,0,0,0,0]))
        (self.tpm / 'tpm_version_major').unlink()
        result = boot.inventory('host-one', self.root)
        self.assertFalse(result['tpm2'])
        self.assertFalse(result['enrollmentReady'])

    def test_certificate_changes_invalidate_policy_without_changing_mode(self):
        self.variable('SetupMode', bytes([7,0,0,0,1]))
        self.variable('SecureBoot', bytes([7,0,0,0,0]))
        before = boot.inventory('host-one', self.root)
        (self.efi / ('db-' + boot.IMAGE_GUID)).write_bytes(b'\x07\0\0\0new-public-certificate')
        after = boot.inventory('host-one', self.root)
        self.assertEqual(before['setupMode'], after['setupMode'])
        self.assertNotEqual(before['firmwarePolicyDigest'], after['firmwarePolicyDigest'])


unittest.main()
