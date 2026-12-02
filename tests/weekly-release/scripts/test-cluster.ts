import {execFile, spawn} from 'node:child_process';
import {promisify} from 'node:util';
import {randomBytes, createHash} from 'node:crypto';
import {readFile, writeFile, mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';

const exec = promisify(execFile);
const name = process.env.TWIN_NAME || 'nas';
const directory = resolve('.local/twins', name);
const metadata = JSON.parse(await readFile(`${directory}/instance.json`, 'utf8'));
const ssh = ['-i', `${directory}/ssh-key`, '-p', String(metadata.port), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', `UserKnownHostsFile=${directory}/known_hosts`];
const guest = async (command: string) => (await exec('ssh', [...ssh, 'root@127.0.0.1', command], {timeout: 600_000, maxBuffer: 4 * 1024 * 1024})).stdout.trim();
const k = 'KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl';
const started = Date.now();
const checks: Record<string, boolean> = Object.fromEntries(["fluxReady", "allVolumesOnDataPool", "poolMounted", "login", "upload", "downloadMatches", "databaseRestore", "rebooted", "photoRetainedAfterReboot"].map(name => [name, false]));
let error: string | undefined;
let tunnel: ReturnType<typeof spawn> | undefined;
let token = '';
const base = 'http://127.0.0.1:23340/api';
const request = async (path: string, body?: unknown) => {
  const form = body instanceof FormData;
  const response = await fetch(base + path, {method: body ? 'POST' : 'GET', headers: {
    ...(form ? {} : {'Content-Type': 'application/json'}), ...(token ? {Authorization: `Bearer ${token}`} : {}),
  }, body: form ? body : body ? JSON.stringify(body) : undefined, signal: AbortSignal.timeout(30_000)});
  if (!response.ok) throw new Error(`Immich ${path}: HTTP ${response.status}`);
  return response;
};
try {
  await guest(`${k} -n flux-system wait kustomization/applications --for=condition=Ready --timeout=10m`);
  checks.fluxReady = true;
  const volumes = JSON.parse(await guest(`${k} get pv -o json`)).items;
  checks.allVolumesOnDataPool = volumes.length >= 7 && volumes.every((pv: any) => pv.spec.local?.path.startsWith('/srv/keystone/apps/'));
  checks.poolMounted = (await guest('findmnt -n -o SOURCE /srv/keystone/apps')) === 'rpool/apps';
  const ip = await guest(`${k} -n immich get service immich-immich-server -o jsonpath='{.spec.clusterIP}'`);
  tunnel = spawn('ssh', [...ssh, '-o', 'ExitOnForwardFailure=yes', '-N', '-L', `127.0.0.1:23340:${ip}:2283`, 'root@127.0.0.1'], {stdio: 'ignore'});
  await sleep(1500);
  let credentials;
  try { credentials = JSON.parse(await readFile(`${directory}/immich-fixture.json`, 'utf8')); }
  catch {
    credentials = {email: 'admin@example.test', password: randomBytes(24).toString('hex'), name: 'NAS test'};
    await writeFile(`${directory}/immich-fixture.json`, JSON.stringify(credentials), {mode: 0o600});
    await request('/auth/admin-sign-up', credentials);
  }
  token = (await (await request('/auth/login', {email: credentials.email, password: credentials.password})).json()).accessToken;
  checks.login = Boolean(token);
  const photo = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGP4z8DAAMIM/4EAAB/uBfsL2WiLAAAAAElFTkSuQmCC', 'base64');
  const form = new FormData();
  form.set('assetData', new Blob([photo], {type: 'image/png'}), 'keystone-probe.png');
  form.set('fileCreatedAt', '2026-11-30T00:00:00.000Z');
  form.set('fileModifiedAt', '2026-11-30T00:00:00.000Z');
  const uploaded = await (await request('/assets', form)).json();
  checks.upload = Boolean(uploaded.id);
  const hash = (data: Uint8Array) => createHash('sha256').update(data).digest('hex');
  checks.downloadMatches = hash(new Uint8Array(await (await request(`/assets/${uploaded.id}/original`)).arrayBuffer())) === hash(photo);
  checks.thumbnailGenerated = false;
  for (let attempt = 0; attempt < 30; attempt++) {
    try {
      checks.thumbnailGenerated = (await (await request(`/assets/${uploaded.id}/thumbnail`)).arrayBuffer()).byteLength > 0;
      if (checks.thumbnailGenerated) break;
    } catch {}
    await sleep(2000);
  }
  const db = `restore_${started}`;
  await guest(`${k} -n immich exec immich-database-1 -c postgres -- sh -eu -c 'pg_dump -Fc -d app > /var/lib/postgresql/data/keystone-${started}.dump; createdb -O app ${db}; pg_restore --exit-on-error -d ${db} /var/lib/postgresql/data/keystone-${started}.dump'`);
  checks.databaseRestore = Number(await guest(`${k} -n immich exec immich-database-1 -c postgres -- psql -d ${db} -Atc 'SELECT count(*) FROM asset'`)) > 0;
  await guest(`${k} -n immich exec immich-database-1 -c postgres -- sh -eu -c 'dropdb ${db}; rm /var/lib/postgresql/data/keystone-${started}.dump'`);
  const before = await guest('cat /proc/sys/kernel/random/boot_id');
  tunnel.kill(); tunnel = undefined;
  await guest('systemctl reboot').catch(() => undefined);
  for (let attempt = 0; attempt < 120; attempt++) {
    await sleep(2000);
    try { if (await guest('cat /proc/sys/kernel/random/boot_id') !== before) { checks.rebooted = true; break; } } catch {}
  }
  await guest(`${k} -n immich rollout status deployment/immich-immich-server --timeout=5m`);
  tunnel = spawn('ssh', [...ssh, '-o', 'ExitOnForwardFailure=yes', '-N', '-L', `127.0.0.1:23340:${ip}:2283`, 'root@127.0.0.1'], {stdio: 'ignore'});
  await sleep(1500);
  checks.photoRetainedAfterReboot = hash(new Uint8Array(await (await request(`/assets/${uploaded.id}/original`)).arrayBuffer())) === hash(photo);
} catch (cause) { error = cause instanceof Error ? cause.message : String(cause); }
finally {
  tunnel?.kill();
  const result = {success: !error && Object.values(checks).every(Boolean), checks, error, elapsedSeconds: (Date.now() - started) / 1000};
  await mkdir('results/cluster', {recursive: true});
  await writeFile(`results/cluster/${started}.json`, JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify(result, null, 2));
  if (!result.success) process.exitCode = 1;
}
