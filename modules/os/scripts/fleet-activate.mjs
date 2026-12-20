// Only the root-owned wrapper can start this program via sudo, with fixed args.
import { strict as check } from 'node:assert';
import { verify } from 'node:crypto';
import { readFileSync, writeFileSync, realpathSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const systemPath = /^\/nix\/store\/[a-z0-9]{32}-nixos-system-[\w.+-]+$/;

function resolveStaged(resolve = realpathSync) {
  try {
    return resolve('/nix/var/nix/profiles/system');
  } catch (err) {
    if (err?.code === 'ENOENT') return resolve('/run/current-system');
    throw err;
  }
}

export function ticket(input, name, mode, key, now) {
  check(typeof input === 'string' && Buffer.byteLength(input, 'utf8') <= 16384);
  const { payload, signature } = JSON.parse(input);
  check(typeof payload === 'string' && typeof signature === 'string');
  const bytes = Buffer.from(payload, 'base64');
  check(verify(null, bytes, key, Buffer.from(signature, 'base64')));
  const target = JSON.parse(bytes);
  check(
    target.name === name &&
      target.mode === mode &&
      ['switch', 'boot'].includes(mode),
  );
  check(
    Number.isSafeInteger(target.expires) &&
      target.expires >= now &&
      target.expires <= now + 135,
  );
  check(typeof target.sha === 'string' && /^[a-f0-9]{40}$/.test(target.sha));
  check(typeof target.closure === 'string' && systemPath.test(target.closure));
  check(typeof target.previous === 'string' && systemPath.test(target.previous));
  if (mode === 'boot') {
    check(typeof target.staged === 'string' && systemPath.test(target.staged));
  }
  return target;
}

const run = (file, ...args) =>
  execFileSync(file, args, {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'inherit'],
  });
const failed = () =>
  JSON.parse(run('systemctl', 'list-units', '--failed', '--output=json')).map(
    (u) => u.unit,
  );

// Run activation and its postconditions in one transient system service.
// Losing the SSH client must not interrupt verification.
export function activate(
  mode,
  path,
  previous,
  staged,
  expires,
  exec = run,
  resolve = realpathSync,
  failures = failed,
  now = () => Math.floor(Date.now() / 1000),
) {
  check(Number.isSafeInteger(expires) && now() <= expires);
  check.equal(resolve('/run/current-system'), previous);
  if (mode === 'boot') {
    check.equal(resolveStaged(resolve), staged);
  }
  const prior = new Set(mode === 'switch' ? failures() : []);
  exec(
    '/run/current-system/sw/bin/nixos-rebuild',
    mode,
    '--no-reexec',
    '--store-path',
    path,
  );
  check.equal(
    resolve(
      mode === 'switch'
        ? '/run/current-system'
        : '/nix/var/nix/profiles/system',
    ),
    path,
  );
  if (mode === 'switch')
    check.deepEqual(
      failures().filter((unit) => !prior.has(unit)),
      [],
    );
}

export function claim(state, target) {
  writeFileSync(state + '/' + target.sha + '-' + target.expires, '', {
    flag: 'wx',
    mode: 0o600,
  });
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  const [name, mode, key, state, cache, trustedKeys] = process.argv.slice(2);
  if (name === '--worker' && process.argv.length === 8) {
    activate(mode, key, state, cache, Number(trustedKeys));
  } else {
    check(typeof trustedKeys === 'string' && trustedKeys.trim().length > 0);
    const target = ticket(
      readFileSync(0, 'utf8'),
      name,
      mode,
      readFileSync(key),
      Math.floor(Date.now() / 1000),
    );
    const path = target.closure;
    check.equal(realpathSync('/run/current-system'), target.previous);
    if (mode === 'boot') {
      check.equal(resolveStaged(), target.staged);
    }
    run(
      'nix',
      'copy',
      '--option',
      'trusted-public-keys',
      trustedKeys,
      '--from',
      cache,
      path,
    );
    run(
      'nix',
      'store',
      'verify',
      '--option',
      'trusted-public-keys',
      trustedKeys,
      '--substituter',
      cache,
      '--recursive',
      '--sigs-needed',
      '1',
      path,
    );
    claim(state, target);
    run(
      'systemd-run',
      '--unit=ks-fleet-activate',
      '--collect',
      '--wait',
      '--service-type=exec',
      '--setenv=PATH=/run/current-system/sw/bin',
      process.execPath,
      process.argv[1],
      '--worker',
      mode,
      path,
      target.previous,
      target.staged ?? '',
      String(target.expires),
    );
    console.log((mode === 'switch' ? 'active ' : 'staged ') + path);
  }
}
