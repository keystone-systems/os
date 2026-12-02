import {verifyManifest} from './publish.mjs';

// Customer-owned files remain outside this one generated lock. The returned PR
// still needs the customer's build, twin, migration and review policies.
export async function proposeRelease({url, token, repository, bytes, signature, publicKey, signal}) {
  const manifest = verifyManifest(bytes, signature, publicKey);
  const request = async (path, body, method = body === undefined ? 'GET' : 'POST') => {
    const response = await fetch(`${url}/api/v1/repos/${repository}${path}`, {
      method, signal, headers: {Authorization: `token ${token}`, 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`Customer update ${method} ${path}: HTTP ${response.status}`);
    return response.status === 204 ? null : response.json();
  };
  const branch = `updates/${manifest.release}`;
  const branches = await request('/branches?limit=100');
  if (!branches.some(item => item.name === branch)) {
    await request('/branches', {old_branch_name: 'main', new_branch_name: branch});
  }
  const current = await request(`/contents/release.lock.json?ref=${encodeURIComponent(branch)}`);
  const content = Buffer.from(JSON.stringify(manifest, null, 2) + '\n').toString('base64');
  if (Buffer.from(current.content, 'base64').toString('base64') !== content) {
    await request('/contents/release.lock.json', {branch, sha: current.sha, content, message: `chore: follow ${manifest.release}`}, 'PUT');
  }
  const open = await request('/pulls?state=open&limit=100');
  const existing = open.find(item => item.head.ref === branch && item.base.ref === 'main');
  if (existing) return {number: existing.number, url: existing.html_url};
  const pr = await request('/pulls', {head: branch, base: 'main', title: `Follow ${manifest.release}`, body:
    `## Goals\n\nFollow the signed weekly Keystone release.\n\n## Changes\n\nUpdate only release.lock.json. Customer hardware, secrets and overrides remain customer-owned.\n\n## Demo\n\nRun customer evaluation, closure builds, digital-twin upgrade and migration/restore checks before merging.\n`});
  return {number: pr.number, url: pr.html_url};
}
