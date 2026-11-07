#!/usr/bin/env python3
"""Fixed, fail-closed OVMF Secure Boot stages; no client command strings."""
import argparse
import base64
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import tempfile
import uuid

EFI = Path('/sys/firmware/efi/efivars')
GLOBAL = '8be4df61-93ca-11d2-aa0d-00e098032b8c'
IMAGE = 'd719b2cb-3d3a-4596-a3bc-dad00e67656f'
LOADER_GUID = '4a67b082-0a4c-41cf-b6c7-440b29bb8c4f'
PROFILE = ('EDK II', 'edk2-stable202408-prebuilt.qemu.org', '08/13/2024',
           'df3ecae7dac3d6b6cea0b89ced0dce7c32ceeb295352144892228ed4b6308294')
PROFILE_ID = hashlib.sha256('\n'.join(PROFILE).encode()).hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*argv, environment=None):
    result = subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=60, env={**os.environ, 'LC_ALL': 'C', **(environment or {})})
    require(len(result.stdout) <= 1048576, 'Boot tool output exceeded limit')
    return result.stdout


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def variables():
    result = {}
    for name in ('SecureBoot', 'PK', 'KEK', 'db', 'dbx'):
        guid = IMAGE if name in ('db', 'dbx') else GLOBAL
        try:
            value = (EFI / (name + '-' + guid)).read_bytes()
            require(len(value) >= 4, 'Malformed firmware policy variable')
            result[name] = value[4:]
        except FileNotFoundError:
            result[name] = b''
    return result


def policy_digest():
    values = {}
    for name in ('SecureBoot', 'SetupMode', 'PK', 'KEK', 'db', 'dbx'):
        guid = IMAGE if name in ('db', 'dbx') else GLOBAL
        try:
            raw = (EFI / (name + '-' + guid)).read_bytes()
        except FileNotFoundError:
            raw = b''
        values[name] = hashlib.sha256(raw).hexdigest()
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def pcr(index):
    with tempfile.TemporaryDirectory(prefix='keystone-pcr-', dir='/run') as directory:
        output = Path(directory) / 'digest'
        run('tpm2_pcrread', '-T', 'device:/dev/tpmrm0', '-Q', '-o', str(output), 'sha256:' + str(index))
        result = output.read_bytes()
    require(len(result) == 32, 'Expected a SHA-256 TPM measurement')
    return result


def profile():
    require(run('systemd-detect-virt', '--vm').decode().strip() in ('qemu', 'kvm'),
            'This secure installation profile supports only the validated QEMU/KVM firmware')
    actual = tuple((Path('/sys/class/dmi/id') / name).read_text().strip()
                   for name in ('bios_vendor', 'bios_version', 'bios_date')) + (pcr(0).hex(),)
    require(actual == PROFILE, 'This firmware measurement profile has not passed secure installation acceptance')
    return PROFILE_ID


def baseline(predictor):
    identity = profile()
    before = variables()
    require((EFI / ('SetupMode-' + GLOBAL)).read_bytes()[4:] == b'\x01', 'Firmware Setup Mode is required')
    require(Path('/dev/tpmrm0').exists() and os.access(EFI, os.W_OK), 'TPM resource manager and writable firmware required')
    event_log = Path('/sys/kernel/security/tpm0/binary_bios_measurements').read_bytes()
    current = pcr(7)
    predictor.validate_baseline(event_log, current, before)
    require(before['PK'] == before['KEK'] == before['db'] == b'',
            'Unexpected existing firmware trust; this profile never replaces previously enrolled certificates')
    return dict(profile=identity, before={key: base64.b64encode(value).decode() for key, value in before.items()},
                eventLog=base64.b64encode(event_log).decode(), currentPCR7=current.hex(),
                firmwarePolicyDigest=policy_digest())


def atomic(path, value):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try: os.fsync(directory)
        finally: os.close(directory)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def preflight(state, predictor):
    approved = json.loads((state / 'approved-plan.json').read_text())
    require(approved.get('bootPolicy') == 'secure-boot-tpm' and approved.get('includeMicrosoftCertificates') is True,
            'Exact secure boot policy required')
    evidence = baseline(predictor)
    require(evidence['firmwarePolicyDigest'] == approved.get('bootSecurity', {}).get('firmwarePolicyDigest'),
            'Firmware certificates changed since approval; no disk was changed')
    atomic(state / 'secure-boot-baseline.json', evidence)


def progress(state, approved, phase, fraction, message):
    atomic(state/'job-progress.json',dict(id=approved['id'],phase=phase,progress=fraction,
                                         message=message,complete=False,failed=False))


def thin_stub_sections(path):
    """Read pinned Lanzaboote PE sections after caller verifies its signature.

    The stub uses VirtualSize, not the file-aligned SizeOfRawData. Hashes
    authenticate detached payloads; those payloads are not signed PE images.
    """
    require(path.stat().st_size <= 16 * 1024 * 1024, 'Oversized EFI stub')
    image = path.read_bytes()
    require(len(image) >= 64 and image[:2] == b'MZ', 'Invalid EFI DOS header')
    pe = struct.unpack_from('<I', image, 60)[0]
    require(64 <= pe <= len(image) - 24 and image[pe:pe + 4] == b'PE\0\0', 'Invalid EFI PE header')
    machine, count = struct.unpack_from('<HH', image, pe + 4)
    optional_size = struct.unpack_from('<H', image, pe + 20)[0]
    optional = pe + 24
    table = optional + optional_size
    require(machine == 0x8664 and 1 <= count <= 96 and optional_size >= 112
            and table + count * 40 <= len(image), 'Unsupported EFI section table')
    require(struct.unpack_from('<H', image, optional)[0] == 0x20b, 'Expected PE32+ EFI stub')
    headers = struct.unpack_from('<I', image, optional + 60)[0]
    require(table + count * 40 <= headers <= len(image), 'Invalid EFI header bounds')
    sections = {}
    raw_ranges, virtual_ranges = [], []
    for index in range(count):
        entry = table + index * 40
        name = image[entry:entry + 8].rstrip(b'\0')
        virtual_size, address, raw_size, offset = struct.unpack_from('<IIII', image, entry + 8)
        require(name not in sections, 'Duplicate EFI section')
        if raw_size:
            require(headers <= offset <= len(image) and raw_size <= len(image) - offset,
                    'Invalid EFI section bounds')
            raw_ranges.append((offset, offset + raw_size))
        if virtual_size:
            require(address + virtual_size <= 0xffffffff, 'Invalid EFI virtual section bounds')
            virtual_ranges.append((address, address + virtual_size))
        sections[name] = (virtual_size, raw_size, offset)
    for ranges in (raw_ranges, virtual_ranges):
        ordered = sorted(ranges)
        require(all(left[1] <= right[0] for left, right in zip(ordered, ordered[1:])),
                'Overlapping EFI sections')
    result = {}
    for name in (b'.linux', b'.initrd', b'.linuxh', b'.initrdh'):
        require(name in sections, 'Missing Lanzaboote section')
        size, raw_size, offset = sections[name]
        require(0 < size <= raw_size, 'Invalid Lanzaboote section size')
        if name.endswith(b'h'):
            require(size == 32, 'Expected SHA-256 payload digest')
        else:
            require(size <= 4096, 'Oversized EFI payload path')
        result[name] = image[offset:offset + size]
    return result


def regular_esp_path(root, path):
    require(not root.is_symlink() and root.is_dir(), 'Invalid EFI root')
    relative = path.relative_to(root)
    current = root
    for component in relative.parts:
        current = current / component
        require(not current.is_symlink(), 'Symlink in EFI path')
    require(path.is_file() and stat.S_ISREG(path.stat().st_mode), 'Unexpected EFI artifact')
    return path


def payload_path(esp, value, label):
    try:
        text = value.decode('utf-8', errors='strict')
    except UnicodeDecodeError as error:
        raise RuntimeError('Invalid EFI payload path encoding') from error
    require(text.startswith('\\') and not text.startswith('\\\\')
            and not any(character in text for character in ('\0', ':', '/')), 'Invalid EFI payload path')
    parts = text[1:].split('\\')
    require(all(part and part not in ('.', '..') for part in parts), 'Invalid EFI payload path component')
    require(len(parts) == 3 and parts[:2] == ['EFI', 'nixos']
            and parts[2].startswith(label + '-') and parts[2].endswith('.efi'),
            'Unexpected detached EFI payload path')
    return regular_esp_path(esp, esp.joinpath(*parts))


def verify_boot_artifacts(esp, cert):
    efi = esp / 'EFI'
    require(not efi.is_symlink() and efi.is_dir(), 'Invalid EFI directory')
    entries = []
    for entry in efi.rglob('*'):
        require(len(entries) < 4096 and not entry.is_symlink(), 'Unexpected EFI tree')
        entries.append(entry)
    artifacts = {regular_esp_path(esp, path) for path in entries if path.suffix.lower() == '.efi'}
    require(efi / 'systemd/systemd-bootx64.efi' in artifacts
            and efi / 'BOOT/BOOTX64.EFI' in artifacts, 'Signed firmware bootloaders required')
    stubs = {path for path in artifacts if path.parent == efi / 'Linux'}
    require(stubs, 'Signed Lanzaboote stub required')
    payloads = {path for path in artifacts if path.parent == efi / 'nixos'}
    # Every firmware-loadable entry point is signed by the reviewed host key.
    for artifact in sorted(artifacts - payloads):
        run('sbverify', '--cert', str(cert), str(artifact))
    referenced = set()
    for stub in sorted(stubs):
        sections = thin_stub_sections(stub)
        for section, label in ((b'.linux', 'kernel'), (b'.initrd', 'initrd')):
            payload = payload_path(esp, sections[section], label)
            digest = hashlib.sha256()
            with payload.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1048576), b''):
                    digest.update(chunk)
            require(hmac.compare_digest(digest.digest(), sections[section + b'h']),
                    'Detached EFI payload hash mismatch')
            referenced.add(payload)
    require(referenced == payloads, 'Unreferenced or missing detached EFI payload')


def prepare(state, predictor, old_helper):
    require(os.geteuid() == 0, 'Root installer required')
    approved = json.loads((state / 'approved-plan.json').read_text())
    require(approved.get('bootPolicy') == 'secure-boot-tpm', 'Secure plan required')
    evidence = json.loads((state / 'secure-boot-baseline.json').read_text())
    require(profile() == evidence['profile'], 'Firmware profile changed')
    before = {key: base64.b64decode(value, validate=True) for key, value in evidence['before'].items()}
    require(variables() == before, 'Firmware changed before enrollment')
    require(pcr(7).hex() == evidence['currentPCR7']
            and Path('/sys/kernel/security/tpm0/binary_bios_measurements').read_bytes() == base64.b64decode(evidence['eventLog'], validate=True),
            'Boot measurements changed before enrollment')
    legacy = load(old_helper, 'keystone_boot_selection')
    disk = Path(approved['disk']['path'])
    require(str(disk).startswith('/dev/disk/by-id/') and disk.is_block_device(), 'Approved stable disk required')
    info = json.loads(run('lsblk', '--json', '--tree', '--paths', '--output', 'PATH,TYPE,FSTYPE,PARTTYPE,PARTUUID', str(disk)))
    esp, luks = legacy.partitions(info, disk)
    require(Path(run('findmnt', '-n', '-o', 'SOURCE', '--target', '/mnt/boot').decode().strip()).resolve() == Path(esp['path']).resolve(), 'EFI mount changed')
    require((Path('/sys/class/block') / Path(esp['path']).resolve().name / 'partition').read_text().strip() == '1', 'EFI partition number changed')
    cert = Path('/mnt/var/lib/sbctl/keys/db/db.pem')
    require(cert.read_bytes() == Path('/var/lib/sbctl/keys/db/db.pem').read_bytes(), 'Installed signer differs from firmware enrollment signer')
    progress(state,approved,'signing',0.72,'Verifying the signed bootloader and installed OS images')
    verify_boot_artifacts(Path('/mnt/boot'), cert)
    progress(state,approved,'enrolling',0.76,'Enrolling Keystone and Microsoft firmware certificates')
    run('sbctl', 'enroll-keys', '--microsoft')
    after = variables()
    # Firmware exposes the current boot's SecureBoot bit until reset. Predict
    # only the next enforced state of the separately calibrated OVMF profile.
    after['SecureBoot'] = b'\x01'
    require(after['dbx'] == before['dbx'], 'Firmware revocation database changed')
    progress(state,approved,'verifyingSecureBoot',0.8,'Checking enrolled certificates and the calibrated next-boot policy')
    certificate = run('openssl', 'x509', '-in', str(cert), '-outform', 'DER')
    authority = uuid.UUID(Path('/var/lib/sbctl/GUID').read_text().strip()).bytes_le + certificate
    future = predictor.predict_pcr7(base64.b64decode(evidence['eventLog'], validate=True),
                                   bytes.fromhex(evidence['currentPCR7']), before, after, authority,
                                   evidence['profile'], frozenset({PROFILE_ID}))
    key = Path('/run/keystone-disk-unlock')
    secret_info = key.stat()
    require(secret_info.st_uid == 0 and stat.S_IMODE(secret_info.st_mode) == 0o600, 'Private runtime recovery file required')
    run('cryptsetup', 'open', '--test-passphrase', '--key-file', str(key), luks['path'])
    existing = json.loads(run('cryptsetup', 'luksDump', '--dump-json-metadata', luks['path']))['tokens']
    require(existing == {}, 'Fresh installation must not contain preexisting disk tokens')
    progress(state,approved,'enrollingTPM',0.84,'Binding disk unlock to the final enforced Secure Boot policy')
    run('systemd-cryptenroll', luks['path'], '--tpm2-device=auto', '--tpm2-pcrs=7:sha256=' + future.hex(),
        '--tpm2-with-pin=no', '--unlock-key-file=' + str(key))
    tokens = json.loads(run('cryptsetup', 'luksDump', '--dump-json-metadata', luks['path']))['tokens']
    require(len(tokens) == 1 and all(value.get('type') == 'systemd-tpm2' and value.get('tpm2-pcrs') == [7]
                                   and value.get('tpm2-pcr-bank') == 'sha256' for value in tokens.values()),
            'Exactly one final-policy SHA-256 PCR7 token is required')
    guid = (esp.get('partuuid') or '').lower()
    require(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', guid), 'EFI partition identity missing')
    run('efibootmgr', '--create-only', '--disk', str(disk), '--part', '1', '--label', 'Keystone (' + guid + ')', '--loader', legacy.LOADER)
    number, order = legacy.boot_selection(run('efibootmgr', '--verbose').decode(), guid)
    run('efibootmgr', '--bootorder', order)
    run('efibootmgr', '--bootnext', number)
    marker = dict(version=1, planID=approved['id'], profile=PROFILE_ID, expectedPCR7=future.hex(),
                  variables={key:base64.b64encode(value).decode() for key,value in after.items()},
                  authority=base64.b64encode(authority).decode(), espUUID=guid,
                  luksUUID=run('cryptsetup', 'luksUUID', luks['path']).decode().strip(),
                  tokenDigest=hashlib.sha256(json.dumps(tokens,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
                  installerBootID=Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    atomic(state / 'secure-boot.json', marker)


def observe(state, predictor, tpm_plugin):
    marker_path = state / 'secure-boot.json'
    if not marker_path.exists():
        baseline(predictor)
        return dict(unattendedSupported=True, enrollmentReady=True, blockers=[])
    marker = json.loads(marker_path.read_text())
    require(marker['version'] == 1 and marker['profile'] == profile(), 'Installed firmware profile mismatch')
    current = variables()
    require((EFI / ('SetupMode-' + GLOBAL)).read_bytes()[4:] == b'\x00' and current['SecureBoot'] == b'\x01', 'Secure Boot enforcement is not active')
    after = {key:base64.b64decode(value, validate=True) for key,value in marker['variables'].items()}
    require(current == after, 'Installed firmware trust policy changed')
    measured = pcr(7)
    require(measured.hex() == marker['expectedPCR7'], 'Installed PCR policy mismatch')
    predictor.validate_final(Path('/sys/kernel/security/tpm0/binary_bios_measurements').read_bytes(), measured,
                             current, base64.b64decode(marker['authority'], validate=True))
    require(Path('/etc/keystone/install-id').read_text().strip() == marker['planID'], 'Installed system marker mismatch')
    require(Path('/proc/sys/kernel/random/boot_id').read_text().strip() != marker['installerBootID'], 'Installed reboot has not occurred')
    loader_partition = (EFI / ('LoaderDevicePartUUID-' + LOADER_GUID)).read_bytes()[4:].decode('utf-16-le').rstrip('\0').lower()
    require(loader_partition == marker['espUUID'], 'Booted EFI partition differs from approved installation')
    device = '/dev/disk/by-uuid/' + marker['luksUUID']
    require(re.fullmatch(r'[a-f0-9-]{36}', marker['luksUUID']), 'Invalid installed LUKS identifier')
    source = run('findmnt', '-n', '-o', 'SOURCE', '/').decode().strip()
    ancestry = run('lsblk', '--inverse', '--noheadings', '--output', 'UUID', source).decode().split()
    require(marker['luksUUID'] in ancestry, 'Running root is not on the approved encrypted disk')
    tokens = json.loads(run('cryptsetup', 'luksDump', '--dump-json-metadata', device))['tokens']
    require(hashlib.sha256(json.dumps(tokens,sort_keys=True,separators=(',',':')).encode()).hexdigest() == marker['tokenDigest'],
            'Installed TPM token differs from the approved final policy')
    run('cryptsetup', 'open', '--test-passphrase', '--token-only', '--token-type', 'systemd-tpm2', device,
        environment={'LD_LIBRARY_PATH':tpm_plugin})
    return dict(unattendedSupported=True, enrollmentReady=True, blockers=[], tpmUnlockVerified=True,
                unattendedBootVerified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['inventory', 'preflight', 'prepare'])
    parser.add_argument('--state-directory', required=True)
    parser.add_argument('--predictor', required=True)
    parser.add_argument('--legacy-helper')
    parser.add_argument('--tpm-plugin', default='')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'Root boot observer required')
    state = Path(args.state_directory)
    require(str(state) == '/var/lib/keystone-onboard', 'Fixed installer state required')
    predictor = load(args.predictor, 'keystone_ovmf_predictor')
    if args.stage == 'inventory':
        try:
            result = observe(state, predictor, args.tpm_plugin)
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            result = dict(unattendedSupported=False, enrollmentReady=False,
                          blockers=['Firmware preparation or a validated final-policy Secure Boot installation is required.'])
        print(json.dumps(result))
    elif args.stage == 'preflight':
        preflight(state, predictor)
    else:
        require(args.legacy_helper is not None, 'Fixed boot selection helper required')
        prepare(state, predictor, args.legacy_helper)


if __name__ == '__main__':
    main()
