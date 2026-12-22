import assert from 'node:assert/strict';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';

const source = new URL('../data/security-posture-matrix.json', import.meta.url);
const output = new URL('../docs/generated/pcr-posture-matrix.md', import.meta.url);
const command = 'node scripts/generate-pcr-matrix.mjs';

const TOP_LEVEL_KEYS = [
  'scope',
  'pcrs',
  'postures',
  'tailscaleEncryptState',
  'verifyThenUnlock',
  'driftAssumptions',
  'driftEvents',
  'boundaries',
  'testSurface',
];

const BOUNDARY_KEYS = ['software-sim', 'physical-hardware'];
const TEST_IDS = ['pairing', 'bootstrap', 'essential', 'approval', 'apple', 'nas-hardware', 'yubikey', 'deferred'];

function validate(matrix) {
  assert.deepEqual(Object.keys(matrix), TOP_LEVEL_KEYS, 'Unexpected or out-of-order top-level keys');
  const { pcrs, postures, driftEvents, verifyThenUnlock, boundaries, testSurface } = matrix;
  assert.deepEqual(pcrs.map(p => p.id), [0, 1, 2, 4, 7, 11, 15], 'Expected the seven PCRs in numeric order');
  assert.deepEqual(postures.map(p => p.id), ['essential', 'protected', 'hardened', 'distributed']);
  const [essential, protectedPolicy, hardened, distributed] = postures;
  for (const p of postures) {
    assert.equal(p.mvp, p === essential, `${p.id}: only Essential is MVP`);
    assert.equal(p.tailscaleEncryptState, true, `${p.id}: require TPM-bound Tailscale state`);
  }
  const policy = p => [p.profile, p.initrdLuks, p.stage2];
  assert.deepEqual(policy(essential), ['standard', [1, 7], [7, 15]]);
  assert.deepEqual(policy(hardened), ['stringent', [0, 1, 2, 7], [0, 1, 2, 7, 15]]);
  assert.deepEqual(policy(protectedPolicy), [null, null, null]);
  assert.deepEqual(policy(distributed), ['multi-node quorum', null, null]);
  assert.deepEqual(Object.keys(verifyThenUnlock), ['inspect', 'authorize', 'reseal']);

  const expectedEvents = {
    reboot: { pcr: null, essential: 'none', hardened: 'none' },
    'os-update': { pcr: '4/11', essential: 'none', hardened: 'none' },
    firmware: { pcr: 0, essential: 'none', hardened: 'initrd' },
    uefi: { pcr: 1, essential: 'initrd', hardened: 'initrd' },
    'secure-boot': { pcr: 7, essential: 'initrd', hardened: 'initrd' },
    'disk-replace': { pcr: null, essential: 'initrd', hardened: 'initrd' },
    'root-clone': { pcr: 15, essential: 'stage2', hardened: 'stage2' },
    phone: { pcr: null, essential: 'none', hardened: 'none' },
  };
  assert.deepEqual(driftEvents.map(e => e.id), Object.keys(expectedEvents));
  for (const e of driftEvents) {
    const spec = expectedEvents[e.id];
    assert.equal(e.pcr, spec.pcr, `${e.id}: unexpected PCR`);
    assert.equal(e.essential, spec.essential, `${e.id}: inconsistent essential gate`);
    assert.equal(e.hardened, spec.hardened, `${e.id}: inconsistent hardened gate`);
    if (typeof e.pcr === 'number') {
      for (const p of [essential, hardened]) {
        const derived = p.initrdLuks.includes(e.pcr) ? 'initrd' : p.stage2.includes(e.pcr) ? 'stage2' : 'none';
        assert.equal(e[p.id], derived, `${e.id}: gate disagrees with ${p.id} PCR list`);
      }
    }
    if (e.essential === 'initrd') {
      assert.equal(e.tailscale, 'No', `${e.id}: initrd stop cannot promise Tailscale reachability`);
    } else if (e.hardened === 'initrd') {
      assert.equal(e.tailscale, 'Essential only', `${e.id}: expected Essential-only reachability`);
    } else if (e.essential === 'stage2') {
      assert.equal(e.tailscale, 'Conditional', `${e.id}: Stage-2 drift reachability must be Conditional`);
    } else {
      assert.ok(e.tailscale === 'Yes' || e.tailscale.startsWith('Yes ('), `${e.id}: unexpected reachability`);
    }
  }

  assert.deepEqual(Object.keys(boundaries), BOUNDARY_KEYS, 'Expected canonical boundaries order');
  assert.match(boundaries['physical-hardware'], /Operator only\./, 'physical-hardware boundary must state Operator only');
  assert.match(boundaries['physical-hardware'], /Never run in CI or by subagents\./, 'physical-hardware boundary must exclude CI/subagents');
  assert.match(boundaries['software-sim'], /\bswtpm\b/, 'software-sim boundary must name simulated TPM');

  assert.deepEqual(testSurface.map(t => t.id), TEST_IDS, 'Expected canonical testSurface order');
  for (const t of testSurface) {
    const physical = ['apple', 'nas-hardware', 'yubikey'].includes(t.id);
    assert.equal(t.verificationBoundary, physical ? 'physical-hardware' : 'software-sim', t.id);
    assert.equal(t.executionTier, t.verificationBoundary, `${t.id}: execution must respect verification boundary`);
    assert.equal(t.status, 'planned', t.id);
    if (physical || t.id === 'approval') assert.match(t.refs, /\bRQ-0168\b/);
    assert.equal(t.mvp, !['yubikey', 'deferred'].includes(t.id), t.id);
  }
}

function prose(value) {
  assert.ok(typeof value === 'string' && value.trim() && !/[\r\n]/.test(value),
    `Expected non-empty single-line text, got ${JSON.stringify(value)}`);
  return value;
}

function escapeCell(value) {
  return prose(value).replaceAll('\\', '\\\\').replaceAll('|', '\\|').replaceAll('<', '&lt;');
}

function table(headers, rows) {
  const row = cells => '| ' + cells.map(escapeCell).join(' | ') + ' |';
  return [row(headers), row(headers.map(() => '---')), ...rows.map(row)].join('\n');
}

function render(m) {
  const binding = values => values === null ? '—' : `\`${values.join('+')}\``;
  const stage = { none: 'None', initrd: 'Initrd', stage2: 'Stage-2' };
  const scope = item => item.mvp ? 'MVP' : 'Deferred';
  return [
    `<!-- AUTO-GENERATED from data/security-posture-matrix.json. Do not edit. Run ${command} -->`,
    '# TPM 2.0 PCR and security posture matrix',
    prose(m.scope),
    '## PCR measurements',
    table(['PCR', 'Measurement', 'Typical benign trigger'],
      m.pcrs.map(p => [String(p.id), p.measures, p.benignTrigger])),
    'Measurement references include [systemd-cryptenroll](https://man7.org/linux/man-pages/man1/systemd-cryptenroll.1.html) and [crypttab](https://man7.org/linux/man-pages/man5/crypttab.5.html).',
    '## Security postures',
    table(['Posture', 'Scope', 'Profile', 'Initrd LUKS', 'Stage-2 credentials', 'Tailscale --encrypt-state', 'Unattended reboot'],
      m.postures.map(p => [p.id, scope(p), p.profile ?? '—', binding(p.initrdLuks), binding(p.stage2),
        p.tailscaleEncryptState ? 'Yes' : 'No', p.unattendedReboot])),
    'A dash means no separate PCR policy is specified. See the [OS defaults](../../modules/os/default.nix), [enrollment and sealing](../../modules/os/tpm.nix) and [Tailscale state limits](../os/tailscale-state-encryption.md).',
    prose(m.tailscaleEncryptState),
    '## Verify before unlocking',
    ['inspect', 'authorize', 'reseal'].map((step, i) => `${i + 1}. ${prose(m.verifyThenUnlock[step])}`).join('\n'),
    '## Drift and recovery',
    prose(m.driftAssumptions),
    table(['Event', 'Changed PCR', 'Essential blocks', 'Hardened blocks', 'Tailscale reachable after reboot?', 'Owner action'],
      m.driftEvents.map(e => [e.event, String(e.pcr ?? 'None'), stage[e.essential], stage[e.hardened], e.tailscale, e.action])),
    '## Planned acceptance tests',
    'The [trust collector](../../modules/os/trust-collector.nix) reports posture. Its enrollment and PCR extension indicators alone cannot verify a boot. [ks/os#168](https://git.ncrmro.com/ks/os/issues/168) and [ks/os#173](https://git.ncrmro.com/ks/os/issues/173) cover fleet plan approval. They inform these checks without granting disk unlock authority.',
    'Follow [ncrmro/research#168 (RQ-0168)](https://git.ncrmro.com/ncrmro/research/issues/168) for provisional software-vs-hardware evidence boundaries.',
    table(['Boundary', 'Who runs it and what it proves'], BOUNDARY_KEYS.map(k => [k, m.boundaries[k]])),
    table(['Case', 'Scope', 'Status', 'Verification boundary', 'Requirement', 'Acceptance criterion'],
      m.testSurface.map(t => [t.id, scope(t), t.status, t.verificationBoundary, t.refs, t.acceptance])),
  ].join('\n\n') + '\n';
}

const args = process.argv.slice(2);
if (args.length > 1 || (args.length === 1 && args[0] !== '--check')) {
  console.error(`Usage: ${command} [--check]`);
  process.exit(2);
}
const matrix = JSON.parse(readFileSync(source, 'utf8'));
validate(matrix);
const markdown = render(matrix);
if (args[0] === '--check') {
  let current;
  try {
    current = readFileSync(output, 'utf8');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  if (current !== markdown) {
    console.error(`docs/generated/pcr-posture-matrix.md is missing or stale. Run ${command}`);
    process.exit(1);
  }
  console.log('docs/generated/pcr-posture-matrix.md is up to date.');
} else {
  mkdirSync(new URL('.', output), { recursive: true });
  writeFileSync(output, markdown);
  console.log('Generated docs/generated/pcr-posture-matrix.md');
}
