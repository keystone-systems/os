import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {createServer} from 'node:http';
import {sign} from 'node:crypto';
import {access, mkdir, readFile, realpath, writeFile} from 'node:fs/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {resolve} from 'node:path';

const exec = promisify(execFile);
const directory = resolve('.local/twins', process.env.TWIN_NAME || 'nas');
const metadata = JSON.parse(await readFile(`${directory}/instance.json`, 'utf8'));
const sshOptions = ['-i', `${directory}/ssh-key`, '-p', String(metadata.port), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', `UserKnownHostsFile=${directory}/known_hosts`];
const guest = async (command: string) => (await exec('ssh', [...sshOptions, 'root@127.0.0.1', command], {timeout: 180_000, maxBuffer: 4 * 1024 * 1024})).stdout.trim();
const closure = await realpath(process.env.TARGET_CLOSURE || '.local/twin-build-1');
const manifest = Buffer.from(JSON.stringify({schema: 1, release: process.env.RELEASE_ID || 'weekly-2026-11-30.2', hosts: {'nas-twin': {closure}}}));
const signature = sign(null, manifest, await readFile(`${directory}/release-key.pem`)).toString('base64');
let corrupt = false;
const server = createServer((request, response) => {
  if (request.url === '/manifest.json') response.end(corrupt ? Buffer.concat([manifest, Buffer.from(' ')]) : manifest);
  else if (request.url === '/manifest.json.sig') response.end(signature);
  else { response.writeHead(404); response.end(); }
});
await new Promise<void>((resolve, reject) => { server.once('error', reject); server.listen(23300, '127.0.0.1', resolve); });
const started = Date.now();
const checks: Record<string, boolean> = Object.fromEntries(["startedExpectedRelease", "tamperedManifestRejected", "stagedClosure", "scheduledWindowRespected", "activatedTargetRelease", "reportedHealthy", "rebooted", "bootedCandidate", "dataRetained", "kubernetesReady"].map(name => [name, false]));
let error: string | undefined;
let transferSeconds = 0;
try {
  checks.startedExpectedRelease = await guest('cat /etc/keystone-release') === (process.env.SOURCE_RELEASE || 'release-a');
  await guest('systemctl is-active --quiet k3s; printf retained > /srv/keystone/apps/release-probe');
  try { await access(`${directory}/cache-key.sec`); }
  catch { await exec('nix-store', ['--generate-binary-cache-key', 'keystone-lab', `${directory}/cache-key.sec`, `${directory}/cache-key.pub`]); }
  await exec('nix', ['store', 'sign', '--recursive', '--key-file', `${directory}/cache-key.sec`, closure]);
  const cacheKey = (await readFile(`${directory}/cache-key.pub`, 'utf8')).trim();
  await guest(`mkdir -p /root/.config/nix; printf '%s\\n' 'extra-trusted-public-keys = ${cacheKey}' > /root/.config/nix/nix.conf`);
  const transfer = Date.now();
  await exec('nix', ['copy', '--to', 'ssh-ng://root@127.0.0.1', closure], {
    env: {...process.env, NIX_SSHOPTS: sshOptions.map(value => `'${value.replaceAll("'", "'\\''")}'`).join(' ')},
    timeout: 300_000, maxBuffer: 4 * 1024 * 1024,
  });
  transferSeconds = (Date.now() - transfer) / 1000;
  corrupt = true;
  try { await guest('ks-weekly-update stage'); } catch (error) { checks.tamperedManifestRejected = error instanceof Error && error.message.includes('InvalidSignature'); }
  corrupt = false;
  await guest('ks-weekly-update stage');
  checks.stagedClosure = JSON.parse(await guest('cat /var/lib/keystone-update/status.json')).closure === closure;
  // A deterministic outside-window check uses a separate config with an empty matching day.
  const day = Number(await guest("date +%u"));
  await guest(`config=$(grep -o '/nix/store/[^ ]*-keystone-update.json' "$(command -v ks-weekly-update)"); jq '.weekday = ${day % 7}' "$config" > /tmp/outside-window.json`);
  await guest('ks-weekly-update activate --config /tmp/outside-window.json');
  const status = JSON.parse(await guest('cat /var/lib/keystone-update/status.json'));
  checks.scheduledWindowRespected = status.status === 'deferred' && status.reason === 'outside-maintenance-window';
  await guest('ks-weekly-update activate --now');
  checks.activatedTargetRelease = await guest('cat /etc/keystone-release') === (process.env.TARGET_RELEASE || 'release-b');
  checks.reportedHealthy = JSON.parse(await guest('cat /var/lib/keystone-update/status.json')).status === 'healthy';
  const bootId = await guest('cat /proc/sys/kernel/random/boot_id');
  await guest('systemctl reboot').catch(() => undefined);
  const deadline = Date.now() + 240_000;
  while (Date.now() < deadline) {
    await sleep(2000);
    try {
      const next = await guest('cat /proc/sys/kernel/random/boot_id');
      if (next !== bootId) { checks.rebooted = true; break; }
    } catch {}
  }
  checks.bootedCandidate = await guest('readlink -f /run/booted-system') === closure;
  await guest('systemctl start keystone-nas-storage.service; systemctl start k3s');
  checks.dataRetained = await guest('cat /srv/keystone/apps/release-probe') === 'retained';
  checks.kubernetesReady = await guest('KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl get --raw=/readyz') === 'ok';
} catch (cause) {
  error = cause instanceof Error ? cause.message : String(cause);
} finally {
  server.close();
  const result = {success: !error && Object.values(checks).every(Boolean), checks, error, transferSeconds, elapsedSeconds: (Date.now() - started) / 1000, closure};
  await mkdir('results/twin', {recursive: true});
  await writeFile(`results/twin/${started}.json`, JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify(result, null, 2));
  if (!result.success) process.exitCode = 1;
}
