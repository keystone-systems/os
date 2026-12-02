import {randomUUID} from 'node:crypto';
import {readFile, readdir, writeFile} from 'node:fs/promises';
import {execFile} from 'node:child_process';
import {resolve} from 'node:path';
import {api, owner} from '../harness/environment.js';
const repository = `nas-config-${randomUUID()}`;
await api(`/orgs/${owner}/repos`, {name: repository, private: true, auto_init: true, default_branch: 'main'});
await api(`/repos/${owner}/${repository}/collaborators/foundry-bot`, {permission: 'read'}, 'PUT');
if (!process.env.KEYSTONE_SERVICES_DIR) throw new Error('Set KEYSTONE_SERVICES_DIR to the services checkout');
const clusterRoot = resolve(process.env.KEYSTONE_SERVICES_DIR, 'examples/nas/cluster');
const paths: string[] = [];
for (const directory of ['platform', 'database', 'apps', 'fleet']) {
  for (const file of await readdir(`${clusterRoot}/${directory}`)) paths.push(`cluster/${directory}/${file}`);
}
const files = await Promise.all(paths.map(async path => ({operation: 'create', path, content: Buffer.from(await readFile(resolve(clusterRoot, path.slice("cluster/".length)))).toString('base64')})));
await api(`/repos/${owner}/${repository}/contents`, {branch: 'main', message: 'Seed NAS customer configuration', files});
const revision = (await api(`/repos/${owner}/${repository}/branches/main`)).commit.id;
const token = (await readFile('.local/bot-token', 'utf8')).trim();
const resources = {apiVersion: 'v1', kind: 'List', items: [
  {apiVersion: 'v1', kind: 'Secret', metadata: {name: 'customer-git', namespace: 'flux-system'}, stringData: {username: 'foundry-bot', password: token}},
  {apiVersion: 'source.toolkit.fluxcd.io/v1', kind: 'GitRepository', metadata: {name: 'customer', namespace: 'flux-system'}, spec: {
    interval: '1m', url: `http://10.0.2.2:${process.env.FORGEJO_PORT}/${owner}/${repository}.git`, ref: {commit: revision}, secretRef: {name: 'customer-git'},
  }},
  {apiVersion: 'kustomize.toolkit.fluxcd.io/v1', kind: 'Kustomization', metadata: {name: 'customer', namespace: 'flux-system'}, spec: {
    interval: '1m', path: './cluster/fleet', prune: true, sourceRef: {kind: 'GitRepository', name: 'customer'},
  }},
]};
const child = execFile('python3', ['scripts/twin.py', 'ssh', 'KUBECONFIG=/etc/rancher/k3s/k3s.yaml kubectl apply --server-side -f -']);
child.stdin!.end(JSON.stringify(resources));
await new Promise<void>((resolve, reject) => { child.once('error', reject); child.once('exit', code => code === 0 ? resolve() : reject(new Error(`Bootstrap failed: ${code}`))); });
await writeFile('.local/customer.json', JSON.stringify({repository, revision}, null, 2) + '\n');
console.log(`Flux customer source pinned to ${owner}/${repository}@${revision}`);
