import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, sign } from 'node:crypto';
import { ticket, activate } from '../modules/os/scripts/fleet-activate.mjs';

const { privateKey, publicKey } = generateKeyPairSync('ed25519');
const closure = '/nix/store/' + 'b'.repeat(32) + '-nixos-system-test';
const previous = '/nix/store/' + 'c'.repeat(32) + '-nixos-system-prev';
const staged = '/nix/store/' + 'd'.repeat(32) + '-nixos-system-staged';
function input(fields) {
  const bytes = Buffer.from(
    JSON.stringify({
      name: 'test',
      mode: 'boot',
      sha: 'a'.repeat(40),
      closure,
      previous,
      staged,
      expires: 1120,
      ...fields,
    }),
  );
  return JSON.stringify({
    payload: bytes.toString('base64'),
    signature: sign(null, bytes, privateKey).toString('base64'),
  });
}
test('bounded clock skew, size cap, wrong target and tampering', () => {
  const read = (s) => ticket(s, 'test', 'boot', publicKey, 1000);
  assert.equal(read(input({ expires: 1135 })).closure, closure);
  assert.throws(() => read(' '.repeat(16385)));
  for (const fields of [
    { expires: 1136 },
    { expires: 999 },
    { name: 'other' },
    { mode: 'switch' },
    { closure: '/tmp/foo' },
    { previous: '/tmp/foo' },
    { staged: undefined },
    { sha: 'x' },
  ])
    assert.throws(() => read(input(fields)));
  const tampered = JSON.parse(input({}));
  tampered.payload = JSON.parse(input({ expires: 1119 })).payload;
  assert.throws(() => read(JSON.stringify(tampered)));
});
test('boot verifies both current and staged profiles and worker expiry', () => {
  const paths = [previous, staged, closure];
  const expectedTargets = [
    '/run/current-system',
    '/nix/var/nix/profiles/system',
    '/nix/var/nix/profiles/system',
  ];
  activate(
    'boot',
    closure,
    previous,
    staged,
    1120,
    (...args) =>
      assert.deepEqual(args.slice(1), [
        'boot',
        '--no-reexec',
        '--store-path',
        closure,
      ]),
    (p) => {
      assert.equal(p, expectedTargets.shift());
      return paths.shift();
    },
    () => assert.fail(),
    () => 1050,
  );
  assert.throws(() =>
    activate(
      'boot',
      closure,
      previous,
      staged,
      1000,
      () => assert.fail(),
      () => previous,
      () => [],
      () => 1001,
    ),
  );
});
test('switch rejects drift, unexpected generation and newly failed units', () => {
  function check(paths, after) {
    const snapshots = [['existing.service'], after];
    activate(
      'switch',
      closure,
      previous,
      '',
      1120,
      () => {},
      () => paths.shift(),
      () => snapshots.shift(),
      () => 1050,
    );
  }
  check([previous, closure], ['existing.service']);
  assert.throws(() => check(['other', closure], []));
  assert.throws(() => check([previous, 'other'], []));
  assert.throws(() =>
    check([previous, closure], ['existing.service', 'new.service']),
  );
});

import { claim } from '../modules/os/scripts/fleet-activate.mjs';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
test('a signed ticket can be claimed only once', (t) => {
  const state = mkdtempSync(tmpdir() + '/ks-ticket-');
  t.after(() => rmSync(state, { recursive: true, force: true }));
  const target = ticket(input({}), 'test', 'boot', publicKey, 1000);
  claim(state, target);
  assert.throws(() => claim(state, target), { code: 'EEXIST' });
});
