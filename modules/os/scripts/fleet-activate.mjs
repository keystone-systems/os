// Only the root-owned wrapper can start this program via sudo, with fixed args.
import { strict as check } from 'node:assert';
import { verify } from 'node:crypto';
import { lstatSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const systemPath = /^\/nix\/store\/[a-z0-9]{32}-nixos-system-[\w.+-]+$/;

export function resolveStaged(resolve = realpathSync, lstat = lstatSync) {
  const profile = '/nix/var/nix/profiles/system';
  try {
    lstat(profile);
  } catch (err) {
    if (err?.code === 'ENOENT') return resolve('/run/current-system');
    throw err;
  }
  // Profile exists (including a dangling symlink): require it to resolve cleanly.
  return resolve(profile);
}

export function readStatus(name, mode, resolve = realpathSync, lstat = lstatSync) {
  return {
    name,
    mode,
    current: resolve('/run/current-system'),
    staged: resolveStaged(resolve, lstat),
  };
}

export function isStatusRequest(input) {
  if (typeof input !== 'string' || Buffer.byteLength(input, 'utf8') > 128) return false;
  try {
    const parsed = JSON.parse(input);
    return (
      parsed !== null &&
      typeof parsed === 'object' &&
      !Array.isArray(parsed) &&
      Object.keys(parsed).length === 1 &&
      parsed.op === 'status'
    );
  } catch {
    return false;
  }
}

function verifyCurrentState(mode, previous, staged, resolve = realpathSync, lstat = lstatSync) {
  check.equal(resolve('/run/current-system'), previous);
  const currentStaged = resolveStaged(resolve, lstat);
  if (mode === 'boot') {
    check.equal(currentStaged, staged);
  } else {
    // Reject switching over an independently staged pending generation.
    check.equal(currentStaged, previous);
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

const runWithTimeout = (timeout, file, ...args) =>
  execFileSync(file, args, {
    encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'inherit'],
    timeout,
  });
const run = (file, ...args) => runWithTimeout(120_000, file, ...args);
const failed = () =>
  JSON.parse(
    runWithTimeout(15_000, 'systemctl', 'list-units', '--failed', '--output=json'),
  ).map((u) => u.unit);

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
  lstat = lstatSync,
) {
  // Deferred (ks.systems/os#158): revisit ticket TTL vs cold multi-GB verify duration.
  check(Number.isSafeInteger(expires) && now() <= expires);
  verifyCurrentState(mode, previous, staged, resolve, lstat);
  const prior = new Set(mode === 'switch' ? failures() : []);
  check(now() <= expires);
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
  // Deferred (ks.systems/os#158): prune expired claim markers in stateDir.
  writeFileSync(state + '/' + target.sha + '-' + target.expires, '', {
    flag: 'wx',
    mode: 0o600,
  });
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  const args = process.argv.slice(2);
  if (args[0] === '--worker' && args.length === 6) {
    const [, mode, path, previous, staged, expires] = args;
    activate(mode, path, previous, staged, Number(expires));
  } else if (args.length === 6 && args[0] !== '--worker') {
    const [name, mode, key, state, cache, trustedKeys] = args;
    check(typeof trustedKeys === 'string' && trustedKeys.trim().length > 0);
    const rawInput = readFileSync(0, 'utf8');
    if (isStatusRequest(rawInput)) {
      console.log(JSON.stringify(readStatus(name, mode)));
      process.exit(0);
    }
    const target = ticket(
      rawInput,
      name,
      mode,
      readFileSync(key),
      Math.floor(Date.now() / 1000),
    );
    const path = target.closure;
    verifyCurrentState(mode, target.previous, target.staged);
    // Explicitly clear secret-key-files and require-sigs so Nix cannot inherit host signing keys.
    const nixTrustArgs = [
      '--extra-experimental-features',
      'nix-command',
      '--option',
      'require-sigs',
      'true',
      '--option',
      'secret-key-files',
      '',
      '--option',
      'trusted-public-keys',
      trustedKeys,
    ];
    run('nix', 'copy', ...nixTrustArgs, '--from', cache, path);
    run(
      'nix',
      'store',
      'verify',
      ...nixTrustArgs,
      '--substituter',
      cache,
      '--recursive',
      '--sigs-needed',
      '1',
      path,
    );
    check(Math.floor(Date.now() / 1000) <= target.expires);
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
  } else {
    console.error('invalid fleet-activate invocation');
    process.exit(2);
  }
}
