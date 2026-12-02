import {test} from 'node:test';
import assert from 'node:assert/strict';
import {generateKeyPairSync, sign} from 'node:crypto';
import {validateManifest, verifyManifest} from './publish.mjs';
const manifest = () => ({schema: 1, release: 'weekly-2026-11-30.1', components: Object.fromEntries(
  ['os', 'terminal', 'desktop', 'services'].map(name => [name, {repository: `test/${name}`, revision: 'a'.repeat(40), requiredChecks: ['verify']}]),
)});
test('reject moving revisions and missing components', () => {
  const input = manifest();
  input.components.os.revision = 'main';
  assert.throws(() => validateManifest(input), /immutable/);
  delete input.components.os;
  assert.throws(() => validateManifest(input), /Incomplete/);
});
test('verify exact manifest bytes and signer', () => {
  const keys = generateKeyPairSync('ed25519');
  const bytes = Buffer.from(JSON.stringify(manifest()));
  const signature = sign(null, bytes, keys.privateKey).toString('base64');
  assert.equal(verifyManifest(bytes, signature, keys.publicKey).release, 'weekly-2026-11-30.1');
  assert.throws(() => verifyManifest(Buffer.concat([bytes, Buffer.from(' ')]), signature, keys.publicKey), /signature/);
  assert.throws(() => verifyManifest(bytes, signature, generateKeyPairSync('ed25519').publicKey), /signature/);
});
