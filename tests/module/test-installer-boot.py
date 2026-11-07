import importlib.util
from pathlib import Path
import sys
import unittest

spec = importlib.util.spec_from_file_location('installer_boot', sys.argv.pop(1))
boot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(boot)
GUID = '11111111-2222-3333-4444-555555555555'
ENTRY = f'Boot0007* Keystone ({GUID}) HD(1,GPT,{GUID},0x800,0x200000)/File(\\EFI\\systemd\\systemd-bootx64.efi)'


class BootSelection(unittest.TestCase):
    def test_selects_exact_disk_and_preserves_other_boot_entries(self):
        number, order = boot.boot_selection('BootOrder: 0003,0002\n' + ENTRY, GUID)
        self.assertEqual((number, order), ('0007', '0007,0003,0002'))

    def test_rejects_wrong_partition_guid_even_when_label_matches(self):
        with self.assertRaises(RuntimeError):
            boot.boot_selection('BootOrder: 0003\n' + ENTRY.replace('HD(1,GPT,' + GUID, 'HD(1,GPT,aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'), GUID)

    def test_rejects_ambiguous_entries(self):
        with self.assertRaises(RuntimeError):
            boot.boot_selection('BootOrder: 0003\n' + ENTRY + '\n' + ENTRY.replace('0007', '0008'), GUID)

    def test_rejects_other_disk_and_multiple_encrypted_partitions(self):
        inventory = {'blockdevices': [{'path': '/dev/vda', 'children': [
            {'path': '/dev/vda1', 'type': 'part', 'parttype': boot.ESP_TYPE},
            {'path': '/dev/vda2', 'type': 'part', 'fstype': 'crypto_LUKS'}]}]}
        self.assertEqual(boot.partitions(inventory, Path('/dev/vda'))[1]['path'], '/dev/vda2')
        with self.assertRaises(RuntimeError):
            boot.partitions(inventory, Path('/dev/vdb'))
        inventory['blockdevices'][0]['children'].append({'path': '/dev/vda3', 'type': 'part', 'fstype': 'crypto_LUKS'})
        with self.assertRaises(RuntimeError):
            boot.partitions(inventory, Path('/dev/vda'))


unittest.main()
