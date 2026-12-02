#!/usr/bin/env python3
"""Boot and inspect a NAS installation using writable overlays and UEFI."""
import argparse
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def paths(name):
    if not re.fullmatch(r'[a-z0-9-]{1,32}', name):
        raise ValueError('Invalid instance name')
    directory = ROOT / '.local/twins' / name
    return directory, Path(f'/run/user/{os.getuid()}/ks-twin-{name}.qmp')


def ssh_args(directory, port):
    return ['ssh', '-i', str(directory / 'ssh-key'), '-p', str(port),
            '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=3', '-o', 'StrictHostKeyChecking=accept-new',
            '-o', f'UserKnownHostsFile={directory}/known_hosts', 'root@127.0.0.1']


def start(name, port):
    directory, qmp = paths(name)
    directory.mkdir(parents=True, exist_ok=True)
    if qmp.exists():
        raise RuntimeError('Instance has a QMP socket already; inspect or stop it first')
    image = next((ROOT / '.local/twin-build').glob('*.qcow2')).resolve()
    firmware = ROOT / '.local/firmware-fd/FV'
    if (directory / 'root.qcow2').exists():
        info = json.loads(subprocess.check_output(['qemu-img', 'info', '--output=json', str(directory / 'root.qcow2')]))
        image = Path(info['full-backing-filename'])
    run('nix-store', '--realise', str(image.parent), '--add-root', str(directory / 'base-image'), '--indirect')
    if not (directory / 'root.qcow2').exists():
        run('qemu-img', 'create', '-f', 'qcow2', '-F', 'qcow2', '-b', str(image), str(directory / 'root.qcow2'))
        run('qemu-img', 'create', '-f', 'qcow2', str(directory / 'data.qcow2'), '32G')
        run('ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(directory / 'ssh-key'))
        run('openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(directory / 'release-key.pem'))
        os.chmod(directory / 'release-key.pem', 0o600)
        run('openssl', 'pkey', '-in', str(directory / 'release-key.pem'), '-pubout', '-out', str(directory / 'release-public.pem'))
        (directory / 'efi-vars.fd').write_bytes((firmware / 'OVMF_VARS.fd').read_bytes())
    key = (directory / 'ssh-key.pub').read_text().strip()
    run('qemu-system-x86_64', '-name', f'keystone-{name}', '-enable-kvm', '-machine', 'q35',
        '-cpu', 'host', '-smp', '4', '-m', '8192', '-display', 'none', '-daemonize',
        '-serial', f'file:{directory}/console.log', '-pidfile', str(directory / 'pid'),
        '-qmp', f'unix:{qmp},server=on,wait=off',
        '-drive', f'if=pflash,format=raw,readonly=on,file={firmware}/OVMF_CODE.fd',
        '-drive', f'if=pflash,format=raw,file={directory}/efi-vars.fd',
        '-drive', f'if=virtio,format=qcow2,file={directory}/root.qcow2',
        '-drive', f'if=virtio,format=qcow2,file={directory}/data.qcow2',
        '-netdev', f'user,id=net0,hostfwd=tcp:127.0.0.1:{port}-:22', '-device', 'virtio-net-pci,netdev=net0',
        '-smbios', f'type=11,value=io.systemd.credential:ssh.authorized_keys.root={key}',
        '-fw_cfg', f'name=opt/io.systemd.credentials/keystone.release-public-key,file={directory}/release-public.pem')
    (directory / 'instance.json').write_text(json.dumps({'name': name, 'port': port, 'baseImage': str(image)}))
    wait(directory, port)


def wait(directory, port):
    started = time.monotonic()
    while time.monotonic() - started < 240:
        result = subprocess.run(ssh_args(directory, port) + ['true'], capture_output=True)
        if result.returncode == 0:
            print(json.dumps({'sshReadySeconds': round(time.monotonic() - started, 2), 'port': port}))
            return
        time.sleep(2)
    raise RuntimeError(f'SSH did not become available; inspect {directory}/console.log')


def stop(name):
    _, qmp = paths(name)
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(str(qmp))
        stream = connection.makefile('rwb')
        stream.readline()
        for command in ['qmp_capabilities', 'quit']:
            stream.write((json.dumps({'execute': command}) + '\n').encode())
            stream.flush()
            while True:
                response = stream.readline()
                if not response or 'return' in json.loads(response):
                    break
    qmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['start', 'stop', 'ssh', 'wait'])
    parser.add_argument('--name', default=os.environ.get('TWIN_NAME', 'nas'))
    parser.add_argument('--port', type=int, default=23322)
    args, remaining = parser.parse_known_args()
    directory, _ = paths(args.name)
    if args.operation == 'start':
        start(args.name, args.port)
    elif args.operation == 'stop':
        stop(args.name)
    else:
        metadata = json.loads((directory / 'instance.json').read_text())
        if args.operation == 'wait':
            wait(directory, metadata['port'])
        else:
            run(*ssh_args(directory, metadata['port']), *remaining)


if __name__ == '__main__':
    main()
