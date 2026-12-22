import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { createHash, generateKeyPairSync, randomBytes, sign, verify } from 'node:crypto';
import { once } from 'node:events';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { parseArgs } from 'node:util';

const { values } = parseArgs({ options: { 'require-swtpm': { type: 'boolean' } } });
const matrix = JSON.parse(readFileSync(new URL('../data/security-posture-matrix.json', import.meta.url)));
const cases = matrix.testSurface.filter(t =>
  t.mvp === true && t.executionTier === 'software-sim' && t.verificationBoundary === 'software-sim');
assert.deepEqual(cases.map(t => t.id).sort(), ['approval', 'bootstrap', 'essential', 'pairing']);
const policy = matrix.postures.find(p => p.id === 'essential' && p.mvp === true);
assert.deepEqual(policy.stage2, [7, 15]);
console.log('Essential software-sim smoke:', cases.map(t => t.id).join(', '));

const hash = bytes => createHash('sha256').update(bytes).digest();
const extend = (old, digest) => hash(Buffer.concat([old, digest]));
const zero = Buffer.alloc(32);
const boot = hash('twin secure boot policy');
const root = hash('twin root identity');
const replacement = hash('different root identity');
const baseline = Buffer.concat([extend(zero, boot), extend(zero, root)]);
const drift = Buffer.concat([baseline.subarray(0, 32), extend(baseline.subarray(32), replacement)]);

// Check the first blocked stage independently of the matrix's expected result.
for (const event of matrix.driftEvents) {
  const changed = String(event.pcr).split('/').map(Number);
  const touches = ids => ids.some(id => changed.includes(id));
  const stage = event.id === 'disk-replace' || touches(policy.initrdLuks) ? 'initrd'
    : touches(policy.stage2) ? 'stage2' : 'none';
  assert.equal(stage, event.essential, event.id);
}

// Simulate enrollment and an idempotent bootstrap of the public trust anchor.
const anchors = new Map();
function enroll(name, publicKey) {
  if (!anchors.has(name)) anchors.set(name, publicKey);
  return anchors.get(name);
}

function checkOwner(name, key, rogueKey, algorithm, reviewed) {
  const anchor = enroll(name, key.publicKey);
  assert.equal(anchor.type, 'public');
  assert.equal(enroll(name, generateKeyPairSync('ed25519').publicKey), anchor);
  const request = (nonce, pcrs, fields = {}) => Buffer.from(JSON.stringify({
    nas: fields.nas ?? 'nas',
    action: fields.action ?? 'unlock',
    stage: fields.stage ?? 'stage2',
    pcrs: pcrs.toString('hex'),
    nonce,
  }));
  const nonce = randomBytes(32).toString('hex');
  const payload = request(nonce, reviewed);
  const signature = sign(algorithm, payload, key.privateKey);
  const rogueSignature = sign(algorithm, payload, rogueKey.privateKey);
  const tamperedSignature = Buffer.from(signature);
  tamperedSignature[tamperedSignature.length - 1] ^= 0xff;
  const consumed = new Set();
  const accepts = (challenge, pcrs, sig = signature, fields = {}) => {
    if (!anchors.has(name) || consumed.has(challenge)) return false;
    const ok = verify(algorithm, request(challenge, pcrs, fields), anchors.get(name), sig);
    if (ok) consumed.add(challenge);
    return ok;
  };
  assert.ok(!accepts(randomBytes(32).toString('hex'), reviewed), 'stale nonce must be rejected');
  assert.ok(!accepts(nonce, baseline), 'altered PCRs must be rejected');
  assert.ok(!accepts(nonce, reviewed, rogueSignature), 'unenrolled owner key must be rejected');
  assert.ok(!accepts(nonce, reviewed, tamperedSignature), 'tampered signature must be rejected');
  assert.ok(!accepts(nonce, reviewed, signature, { nas: 'other-nas' }), 'altered nas binding must be rejected');
  assert.ok(!accepts(nonce, reviewed, signature, { action: 'reseal' }), 'altered action binding must be rejected');
  assert.ok(!accepts(nonce, reviewed, signature, { stage: 'initrd' }), 'altered stage binding must be rejected');
  assert.ok(!canRelease(reviewed, false));
  assert.ok(canRelease(reviewed, accepts(nonce, reviewed)), 'fresh valid approval must succeed');
  assert.ok(!accepts(nonce, reviewed), 'replayed nonce must be rejected');
  const freshNonce = randomBytes(32).toString('hex');
  const freshSig = sign(algorithm, request(freshNonce, reviewed), key.privateKey);
  anchors.delete(name);
  assert.ok(!canRelease(reviewed, accepts(freshNonce, reviewed, freshSig)), 'revoked anchor must be rejected');
  console.log(`${name}: fresh approval verified; stale, altered, rogue, tampered, replayed and revoked approvals rejected`);
}

// Only pass verified evidence here. The replacement is the one independently
// reviewed maintenance fixture. An owner approval cannot bless unknown drift.
function canRelease(evidence, approved = false) {
  return evidence.equals(baseline) || (approved && evidence.equals(drift));
}

function exercise(quote) {
  const initial = quote(false);
  assert.deepEqual(initial, baseline, 'unexpected PCR 7/15 baseline');
  assert.ok(canRelease(initial));
  const reviewed = quote(true);
  assert.deepEqual(reviewed, drift, 'expected only PCR 15 to change');
  assert.ok(!canRelease(reviewed), 'Stage-2 must remain locked on drift');
  assert.ok(!canRelease(Buffer.concat([zero, zero]), true), 'unknown drift must stay locked');
  console.log('PCR 7/15: baseline verified, Stage-2 drift detected, forged evidence rejected');
  checkOwner(
    'Secure Enclave P-256 (sim)',
    generateKeyPairSync('ec', { namedCurve: 'P-256' }),
    generateKeyPairSync('ec', { namedCurve: 'P-256' }),
    'sha256',
    reviewed,
  );
  checkOwner(
    'YubiKey Ed25519 (sim)',
    generateKeyPairSync('ed25519'),
    generateKeyPairSync('ed25519'),
    null,
    reviewed,
  );
}

function softwareQuotes() {
  const ak = generateKeyPairSync('ed25519');
  const rogueAk = generateKeyPairSync('ed25519');
  let pcr15 = extend(zero, root);
  exercise(changed => {
    if (changed) pcr15 = extend(pcr15, replacement);
    const pcrs = Buffer.concat([extend(zero, boot), pcr15]);
    const nonce = randomBytes(32);
    const signature = sign(null, Buffer.concat([nonce, pcrs]), ak.privateKey);
    const tampered = Buffer.from(signature);
    tampered[0] ^= 0xff;
    const valid = (challenge, evidence, pub = ak.publicKey, sig = signature) =>
      verify(null, Buffer.concat([challenge, evidence]), pub, sig);
    assert.ok(valid(nonce, pcrs));
    assert.ok(!valid(randomBytes(32), pcrs));
    assert.ok(!valid(nonce, changed ? baseline : drift));
    assert.ok(!valid(nonce, pcrs, rogueAk.publicKey));
    assert.ok(!valid(nonce, pcrs, ak.publicKey, tampered));
    return pcrs;
  });
}

async function swtpmQuotes() {
  const cwd = mkdtempSync(join(tmpdir(), 'essential-'));
  // Use a private socket even if a host TPM or a default TCTI is available.
  const env = { PATH: process.env.PATH, TPM2TOOLS_TCTI: 'swtpm:path=./tpm' };
  const tpm = spawn('swtpm', [
    'socket', '--tpm2', '--tpmstate', 'dir=.', '--flags', 'not-need-init',
    '--server', 'type=unixio,path=./tpm', '--ctrl', 'type=unixio,path=./tpm.ctrl',
  ], { cwd, env, stdio: 'ignore' });
  const stopped = once(tpm, 'close');
  function run(tool, args, reject = false) {
    const result = spawnSync(tool, args, { cwd, env, timeout: 10000, encoding: 'utf8' });
    if (result.error) throw result.error;
    assert.equal(result.status, reject ? 1 : 0, `${tool}: ${result.stderr}`);
  }
  try {
    for (const socket of ['tpm', 'tpm.ctrl']) {
      for (let i = 0; !existsSync(join(cwd, socket)); i++) {
        assert.ok(tpm.exitCode === null && i < 200, 'swtpm failed to start');
        await delay(10);
      }
    }
    run('tpm2_startup', ['-c']);
    run('tpm2_createprimary', ['-C', 'o', '-G', 'ecc:ecdsa-sha256:null', '-a',
      'fixedtpm|fixedparent|sensitivedataorigin|userwithauth|restricted|sign',
      '-c', 'ak.ctx', '-o', 'ak.pem', '-f', 'pem']);
    run('tpm2_flushcontext', ['-t']);
    // Second independent P-256 public key to prove tpm2_checkquote verifies the AK signature.
    const rogueAk = generateKeyPairSync('ec', { namedCurve: 'P-256' });
    writeFileSync(join(cwd, 'rogue-ak.pem'), rogueAk.publicKey.export({ type: 'spki', format: 'pem' }));
    run('tpm2_pcrextend', [`7:sha256=${boot.toString('hex')}`, `15:sha256=${root.toString('hex')}`]);
    exercise(changed => {
      if (changed) run('tpm2_pcrextend', [`15:sha256=${replacement.toString('hex')}`]);
      const nonce = randomBytes(32).toString('hex');
      const args = ['-l', 'sha256:7,15', '-s', 'sig', '-m', 'msg', '-g', 'sha256'];
      run('tpm2_quote', [...args, '-c', 'ak.ctx', '-q', nonce, '-o', 'pcrs', '-F', 'values']);
      const check = [...args, '-u', 'ak.pem', '-f', 'pcrs', '-q'];
      run('tpm2_checkquote', [...check, nonce]);
      run('tpm2_checkquote', [...check, randomBytes(32).toString('hex')], true);
      run('tpm2_checkquote', [...args, '-u', 'rogue-ak.pem', '-f', 'pcrs', '-q', nonce], true);
      const rawSig = readFileSync(join(cwd, 'sig'));
      const badSig = Buffer.from(rawSig);
      badSig[badSig.length - 1] ^= 0xff;
      writeFileSync(join(cwd, 'bad-sig'), badSig);
      run('tpm2_checkquote', ['-l', 'sha256:7,15', '-s', 'bad-sig', '-m', 'msg', '-g', 'sha256', '-u', 'ak.pem', '-f', 'pcrs', '-q', nonce], true);
      const pcrs = readFileSync(join(cwd, 'pcrs'));
      writeFileSync(join(cwd, 'pcrs'), changed ? baseline : drift);
      run('tpm2_checkquote', [...check, nonce], true);
      return pcrs;
    });
  } finally {
    tpm.kill();
    await stopped;
    rmSync(cwd, { recursive: true, force: true });
  }
}

const required = ['swtpm', 'tpm2_startup', 'tpm2_createprimary', 'tpm2_flushcontext',
  'tpm2_pcrextend', 'tpm2_quote', 'tpm2_checkquote'];
const missing = required.filter(tool => !process.env.PATH.split(':').some(dir => existsSync(join(dir, tool))));
if (missing.length) {
  const reason = `missing ${missing.join(', ')}`;
  if (values['require-swtpm']) throw new Error(reason);
  console.log(`swtpm: skipped (${reason}), using synthetic quotes`);
  softwareQuotes();
} else {
  await swtpmQuotes();
  console.log('swtpm: passed (TPM 2.0)');
}
