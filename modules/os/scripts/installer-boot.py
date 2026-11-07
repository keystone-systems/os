#!/usr/bin/env python3
"""Experimental QEMU/KVM installer handoff; no shell or user-supplied command API."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

STATE = Path('/var/lib/keystone-onboard')
KEY = Path('/run/keystone-disk-unlock')
ESP_TYPE = 'c12a7328-f81f-11d2-ba4b-00a0c93ec93b'
LOADER = r'\EFI\systemd\systemd-bootx64.efi'


def run(*args, environment=None):
    return subprocess.run(args, check=True, capture_output=True, text=True,
                          env={**os.environ, 'LC_ALL': 'C', **(environment or {})}).stdout


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def preflight():
    require(os.geteuid() == 0, 'Root installer required')
    require(run('systemd-detect-virt', '--vm').strip() in ('kvm', 'qemu'),
            'Automatic boot is currently limited to experimental QEMU/KVM guests')
    require(Path('/sys/firmware/efi/efivars').is_dir() and os.access('/sys/firmware/efi/efivars', os.W_OK), 'Writable UEFI firmware variables required')
    require(Path('/sys/class/tpm/tpm0/tpm_version_major').read_text().strip() == '2', 'TPM 2.0 required')
    require(Path('/dev/tpmrm0').exists(), 'TPM resource manager required')
    run('efibootmgr', '--verbose')


def partitions(inventory, disk):
    devices = inventory['blockdevices']
    require(len(devices) == 1 and Path(devices[0]['path']).resolve() == disk.resolve(), 'Unexpected disk inventory')
    children = devices[0].get('children', [])
    esp = [d for d in children if d['type'] == 'part' and (d.get('parttype') or '').lower() == ESP_TYPE]
    luks = [d for d in children if d['type'] == 'part' and d.get('fstype') == 'crypto_LUKS']
    require(len(esp) == len(luks) == 1, 'Expected one EFI partition and one LUKS root on the approved disk')
    return esp[0], luks[0]


def boot_selection(output, guid):
    label = 'Keystone (' + guid + ')'
    entries = []
    for line in output.splitlines():
        match = re.match(r'^Boot([0-9a-fA-F]{4})\*?\s+', line)
        if match and label in line and ('HD(1,GPT,' + guid + ',').lower() in line.lower() and LOADER.lower() in line.lower():
            entries.append(match.group(1).upper())
    require(len(entries) == 1, 'Cannot uniquely identify the installed disk EFI boot entry')
    order = re.search(r'^BootOrder:\s*([0-9a-fA-F,]+)\s*$', output, re.MULTILINE)
    require(order is not None, 'Firmware did not report BootOrder')
    existing = order.group(1).upper().split(',')
    return entries[0], ','.join([entries[0]] + [entry for entry in existing if entry != entries[0]])


def prepare():
    preflight()
    plan = json.loads((STATE / 'approved-plan.json').read_text())
    disk = Path(plan['disk']['path'])
    require(str(disk).startswith('/dev/disk/by-id/') and disk.is_block_device(), 'Approved stable disk required')
    inventory = json.loads(run('lsblk', '--json', '--tree', '--paths', '--output', 'PATH,TYPE,FSTYPE,PARTTYPE,PARTUUID', str(disk)))
    esp, luks = partitions(inventory, disk)
    esp_path = Path(esp['path'])
    require((Path('/sys/class/block') / esp_path.resolve().name / 'partition').read_text().strip() == '1', 'EFI partition number changed')
    require(Path(run('findmnt', '-n', '-o', 'SOURCE', '--target', '/mnt/boot').strip()).resolve() == esp_path.resolve(), 'EFI mount does not match approved disk')
    require(Path('/mnt/boot/EFI/systemd/systemd-bootx64.efi').is_file(), 'Installed systemd bootloader missing')
    info = KEY.stat()
    require(info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600, 'Private runtime unlock file required')
    run('systemd-cryptenroll', luks['path'], '--tpm2-device=auto', '--tpm2-pcrs=7:sha256',
        '--tpm2-with-pin=no', '--unlock-key-file=' + str(KEY))
    tokens = json.loads(run('cryptsetup', 'luksDump', '--dump-json-metadata', luks['path']))['tokens']
    require(any(t.get('type') == 'systemd-tpm2' and t.get('tpm2-pcrs') == [7] for t in tokens.values()), 'Expected PCR-bound TPM token missing')
    run('cryptsetup', 'open', '--test-passphrase', '--key-file', str(KEY), luks['path'])
    # No password prompt/fallback: prove TPM unsealing before scheduling reboot.
    run('cryptsetup', 'open', '--test-passphrase', '--token-only', '--token-type', 'systemd-tpm2', luks['path'],
        environment={'LD_LIBRARY_PATH': os.environ['KEYSTONE_TPM_PLUGIN_PATH']})
    guid = (esp.get('partuuid') or '').lower()
    require(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', guid), 'EFI partition UUID missing')
    run('efibootmgr', '--create-only', '--disk', str(disk), '--part', '1', '--label', 'Keystone (' + guid + ')', '--loader', LOADER)
    number, order = boot_selection(run('efibootmgr', '--verbose'), guid)
    run('efibootmgr', '--bootorder', order)
    run('efibootmgr', '--bootnext', number)
    (STATE / 'automatic-boot.json').write_text(json.dumps(dict(mode='experimental-vm', tpmPCRs=[7], bootEntry=number, espUUID=guid)))
    print('Experimental VM TPM enrollment verified; recovery retained; UEFI disk boot selected.')


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['preflight']:
            preflight()
        elif sys.argv[1:] == ['prepare']:
            prepare()
        else:
            raise RuntimeError('Unknown fixed installer boot stage')
    except Exception as error:
        print('Automatic VM boot preparation failed: ' + str(error), file=sys.stderr)
        raise SystemExit(1)
