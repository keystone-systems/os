import {execFile, spawn} from 'node:child_process';
import {promisify} from 'node:util';
import {createServer} from 'node:http';
import {readFile, writeFile, mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
import {setTimeout as sleep} from 'node:timers/promises';

const exec = promisify(execFile);
const directory = resolve('.local/twins', process.env.TWIN_NAME || 'nas');
const metadata = JSON.parse(await readFile(`${directory}/instance.json`, 'utf8'));
const ssh = ['-i', `${directory}/ssh-key`, '-p', String(metadata.port), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', '-o', `UserKnownHostsFile=${directory}/known_hosts`];
const guest = async (command: string) => (await exec('ssh', [...ssh, 'root@127.0.0.1', command], {timeout: 240_000, maxBuffer: 2 * 1024 * 1024})).stdout.trim();
const k = 'KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl';
const checks: Record<string, boolean> = Object.fromEntries(["hostVersionRecorded", "grafanaDashboard", "realUpdateFailure", "webhookDelivered", "failureRecorded", "updateLogsRecorded", "recovered"].map(name => [name, false]));
const notifications: Array<{status: string; name: string; host?: string}> = [];
const server = createServer(async (request, response) => {
  try {
    const chunks = []; for await (const chunk of request) chunks.push(chunk);
    for (const alert of JSON.parse(Buffer.concat(chunks).toString()).alerts ?? []) {
      notifications.push({status: alert.status, name: alert.labels.alertname, host: alert.labels.host});
    }
    response.end('ok');
  } catch { response.writeHead(400); response.end(); }
});
await new Promise<void>((resolve, reject) => {server.once('error', reject); server.listen(23301, '127.0.0.1', resolve);});
const started = Date.now();
let tunnel: ReturnType<typeof spawn> | undefined;
let error: string | undefined;
async function json(url: string) {
  const response = await fetch(url, {signal: AbortSignal.timeout(10_000)});
  if (!response.ok) throw new Error(`Monitoring endpoint HTTP ${response.status}`);
  return response.json();
}
try {
  const forwards: string[] = [];
  for (const [name, port, local] of [
    ['monitoring-monitoring-kube-prometheus', 9090, 23341], ['monitoring-loki', 3100, 23342], ['monitoring-monitoring-grafana', 80, 23343],
  ] as const) {
    const ip = await guest(`${k} -n monitoring get service ${name} -o jsonpath='{.spec.clusterIP}'`);
    forwards.push('-L', `127.0.0.1:${local}:${ip}:${port}`);
  }
  tunnel = spawn('ssh', [...ssh, '-o', 'ExitOnForwardFailure=yes', '-N', ...forwards, 'root@127.0.0.1'], {stdio: 'ignore'});
  await sleep(1500);
  const query = async (expression: string) => (await json('http://127.0.0.1:23341/api/v1/query?' + new URLSearchParams({query: expression}))).data.result;
  checks.hostVersionRecorded = (await query('keystone_host_info{host="nas-twin",revision="release-c"}')).length === 1;
  const secret = JSON.parse(await guest(`${k} -n monitoring get secret monitoring-monitoring-grafana -o json`));
  const username = Buffer.from(secret.data['admin-user'], 'base64').toString();
  const password = Buffer.from(secret.data['admin-password'], 'base64').toString();
  const dashboard = await fetch('http://127.0.0.1:23343/api/dashboards/uid/keystone-fleet', {headers: {Authorization: 'Basic ' + Buffer.from(username + ':' + password).toString('base64')}, signal: AbortSignal.timeout(10_000)});
  checks.grafanaDashboard = dashboard.ok && (await dashboard.json()).dashboard.panels.length === 7;
  await guest('systemctl start keystone-update-stage.service').catch(() => undefined);
  checks.realUpdateFailure = JSON.parse(await guest('cat /var/lib/keystone-update/status.json')).status === 'failed';
  for (let attempt = 0; attempt < 100; attempt++) {
    if (notifications.some(item => item.name === 'KeystoneUpdateFailed' && item.status === 'firing')) {checks.webhookDelivered = true; break;}
    await sleep(3000);
  }
  checks.failureRecorded = (await query('keystone_update_failed{host="nas-twin"} == 1')).length === 1;
  const logs = await json('http://127.0.0.1:23342/loki/api/v1/query_range?' + new URLSearchParams({query: '{job="systemd",unit="keystone-update-stage.service"}', since: '15m', limit: '100'}));
  checks.updateLogsRecorded = logs.data.result.some((stream: any) => stream.values.length > 0);
  await guest('ks-weekly-update activate --now');
  checks.recovered = JSON.parse(await guest('cat /var/lib/keystone-update/status.json')).status === 'healthy';
  if (checks.recovered) await guest('systemctl reset-failed keystone-update-stage.service');
} catch (cause) {error = cause instanceof Error ? cause.message : String(cause);}
finally {
  tunnel?.kill(); server.close();
  const result = {success: !error && Object.values(checks).every(Boolean) && checks.webhookDelivered === true, checks, error, notifications, elapsedSeconds: (Date.now() - started) / 1000};
  await mkdir('results/monitoring', {recursive: true});
  await writeFile(`results/monitoring/${started}.json`, JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify(result, null, 2));
  if (!result.success) process.exitCode = 1;
}
