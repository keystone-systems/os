import {randomUUID, generateKeyPairSync, sign} from 'node:crypto';
import {readFile, mkdir, writeFile} from 'node:fs/promises';
import {api, owner, baseUrl} from '../harness/environment.js';
import {proposeRelease} from '../release/promote.mjs';

const id = randomUUID();
const repository = `customer-${id}`;
const fullName = `${owner}/${repository}`;
const keys = generateKeyPairSync('ed25519');
const manifest = {schema: 1, release: 'weekly-2026-11-30.1', components: Object.fromEntries(['os','terminal','desktop','services'].map(name => [name, {repository: `ks.systems/${name}`, revision: 'a'.repeat(40), requiredChecks: ['verify']}]))};
const bytes = Buffer.from(JSON.stringify(manifest));
const options = {url: baseUrl, token: (await readFile('.local/token', 'utf8')).trim(), repository: fullName, bytes, signature: sign(null, bytes, keys.privateKey).toString('base64'), publicKey: keys.publicKey, signal: AbortSignal.timeout(30_000)};
const checks: Record<string, boolean> = {};
let error: string | undefined;
try {
  await api(`/orgs/${owner}/repos`, {name: repository, private: true, auto_init: true, default_branch: 'main'});
  for (const [path, content] of [['release.lock.json', '{}\n'], ['overrides/immich.yaml', 'spec:\n  values:\n    machineLearning:\n      enabled: false\n']]) {
    await api(`/repos/${fullName}/contents/${path}`, {content: Buffer.from(content).toString('base64'), message: 'Seed customer fixture'});
  }
  const before = await api(`/repos/${fullName}/branches/main`);
  const pr = await proposeRelease(options);
  const repeat = await proposeRelease(options);
  checks.idempotentProposal = pr.number === repeat.number;
  const files = await api(`/repos/${fullName}/pulls/${pr.number}/files`);
  checks.onlyGeneratedLockChanged = files.length === 1 && files[0].filename === 'release.lock.json';
  checks.mainUnchanged = before.commit.id === (await api(`/repos/${fullName}/branches/main`)).commit.id;
  try { await proposeRelease({...options, bytes: Buffer.concat([bytes, Buffer.from(' ')])}); checks.tamperRejected = false; }
  catch { checks.tamperRejected = true; }
  // This fixture intentionally remains an unmerged proposal for inspection.
} catch (cause) { error = cause instanceof Error ? cause.message : String(cause); }
const result = {success: !error && Object.values(checks).every(Boolean), checks, error, repository: fullName};
await mkdir('results/customer', {recursive: true});
await writeFile(`results/customer/${id}.json`, JSON.stringify(result, null, 2) + '\n');
console.log(JSON.stringify(result, null, 2));
if (!result.success) process.exitCode = 1;
