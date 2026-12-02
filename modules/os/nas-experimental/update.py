"""Small NixOS update transaction used by the experiment's scheduled and manual entrypoints."""
import argparse
import base64
import datetime
import fcntl
import json
from pathlib import Path
import re
import subprocess
import time
import urllib.request

from cryptography.hazmat.primitives.serialization import load_pem_public_key


def command(*args):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE).stdout.strip()


def atomic_write(path, text):
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(text)
    temporary.replace(path)


def record(state, status, **fields):
    old = json.loads((state / 'status.json').read_text()) if (state / 'status.json').exists() else {}
    if status == 'healthy':
        atomic_write(state / 'last-healthy.json', json.dumps(fields))
    fields = {key: old[key] for key in ['release', 'closure'] if key in old} | fields
    data = {'status': status, 'time': datetime.datetime.now(datetime.timezone.utc).isoformat(), **fields}
    atomic_write(state / 'status.json', json.dumps(data, indent=2) + '\n')
    metrics = state / 'metrics'
    metrics.mkdir(exist_ok=True)
    release = json.dumps(str(fields.get('release', 'unknown')))
    atomic_write(metrics / 'update.prom',
                 f'keystone_update_success {int(status == "healthy")}\n'
                 f'keystone_update_failed {int(status == "failed")}\n'
                 f'keystone_update_info{{release={release},status={json.dumps(status)}}} 1\n')
    print(json.dumps(data), flush=True)


def check_health(config):
    deadline = time.monotonic() + 120
    while True:
        try:
            for unit in config['healthUnits']:
                command('systemctl', 'is-active', '--quiet', unit)
            if 'k3s.service' in config['healthUnits']:
                command('k3s', 'kubectl', 'get', '--raw=/readyz')
            return
        except subprocess.CalledProcessError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)


def verify_boot(state, config):
    transaction = state / 'transaction.json'
    if not transaction.exists():
        return
    pending = json.loads(transaction.read_text())
    if str(Path('/run/booted-system').resolve()) != pending['closure']:
        record(state, 'failed', reason='booted-generation-mismatch', **pending)
        return
    check_health(config)
    record(state, 'healthy', **pending)
    transaction.unlink()


def stage(state, config):
    # Preserve a pending activation until its boot is verified.
    if (state / 'transaction.json').exists():
        return
    with urllib.request.urlopen(config['manifestURL'], timeout=30) as response:
        content = response.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError('Release manifest exceeds size limit')
    with urllib.request.urlopen(config['manifestURL'] + '.sig', timeout=30) as response:
        signature = base64.b64decode(response.read(4096), validate=True)
    key = load_pem_public_key(Path(config['publicKeyFile']).read_bytes())
    key.verify(signature, content)
    manifest = json.loads(content)
    if manifest['schema'] != 1:
        raise ValueError('Unsupported release manifest')
    target = manifest['hosts'][config['host']]
    if not re.fullmatch(r'weekly-\d{4}-\d{2}-\d{2}\.\d+', manifest['release']):
        raise ValueError('Invalid release identifier')
    healthy = state / 'last-healthy.json'
    if healthy.exists():
        previous = json.loads(healthy.read_text())
        def order(release):
            date, sequence = release.removeprefix('weekly-').rsplit('.', 1)
            return date, int(sequence)
        if order(manifest['release']) < order(previous['release']):
            raise ValueError('Release replay rejected')
        if manifest['release'] == previous['release'] and target['closure'] != previous['closure']:
            raise ValueError('Published release changed its closure')
    closure = target['closure']
    if not re.fullmatch(r'/nix/store/[a-z0-9]{32}-nixos-system-[A-Za-z0-9.+_-]+', closure):
        raise ValueError('Invalid NixOS closure')
    command('nix-store', '--realise', closure, '--add-root', str(state / 'candidate-system'), '--indirect')
    if not Path(closure, 'bin/switch-to-configuration').is_file():
        raise ValueError('Closure has no activation entrypoint')
    atomic_write(state / 'candidate.json', content.decode())
    record(state, 'staged',
           release=manifest['release'], closure=closure)


def activate(state, config, manual):
    if not (state / 'candidate.json').exists():
        return
    now = datetime.datetime.now()
    if not manual and (now.weekday() != config['weekday'] or not config['startHour'] <= now.hour < config['endHour']):
        record(state, 'deferred', reason='outside-maintenance-window')
        return
    if config['deferForSessions'] and command('loginctl', 'list-sessions', '--no-legend').strip():
        record(state, 'deferred', reason='active-login-session')
        return
    manifest = json.loads((state / 'candidate.json').read_text())
    closure = manifest['hosts'][config['host']]['closure']
    current = str(Path('/run/current-system').resolve())
    if closure != current:
        record(state, 'activating', release=manifest['release'], previous=current, closure=closure)
        atomic_write(state / 'transaction.json', json.dumps({'previous': current, 'closure': closure, 'release': manifest['release']}))
        try:
            command('nix-env', '--profile', '/nix/var/nix/profiles/system', '--set', closure)
            command(closure + '/bin/switch-to-configuration', 'switch')
            check_health(config)
        except Exception:
            command('nix-env', '--profile', '/nix/var/nix/profiles/system', '--set', current)
            command(current + '/bin/switch-to-configuration', 'switch')
            (state / 'transaction.json').unlink(missing_ok=True)
            raise
    else:
        check_health(config)
    reboot_needed = any(Path('/run/booted-system', name).resolve() != Path(closure, name).resolve()
                        for name in ['kernel', 'initrd', 'kernel-modules', 'kernel-params'])
    if reboot_needed:
        record(state, 'reboot-pending', release=manifest['release'], closure=closure)
        if config['allowReboot']:
            command('systemctl', 'reboot')
        return
    record(state, 'healthy', release=manifest['release'], closure=closure)
    (state / 'transaction.json').unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['stage', 'activate', 'verify-boot', 'status'])
    parser.add_argument('--config', required=True)
    parser.add_argument('--now', action='store_true')
    args = parser.parse_args()
    state = Path('/var/lib/keystone-update')
    state.mkdir(parents=True, exist_ok=True)
    config = json.loads(Path(args.config).read_text())
    if args.operation == 'status':
        print((state / 'status.json').read_text())
        return
    with (state / 'lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Switching can start the newly installed boot verifier while this
            # transaction is still running. The active transaction owns health.
            if args.operation == 'verify-boot':
                return
            raise
        try:
            if args.operation == 'stage':
                stage(state, config)
            elif args.operation == 'verify-boot':
                verify_boot(state, config)
            else:
                activate(state, config, args.now)
        except Exception as error:
            record(state, 'failed', reason=str(error))
            raise


if __name__ == '__main__':
    main()
