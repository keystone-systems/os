import {createPrivateKey, createPublicKey, sign, verify} from 'node:crypto';

export function validateManifest(manifest) {
  if (manifest.schema !== 1 || !/^weekly-\d{4}-\d{2}-\d{2}\.\d+$/.test(manifest.release)) {
    throw new Error('Invalid release identifier or schema');
  }
  const names = Object.keys(manifest.components).sort();
  if (names.join(',') !== 'desktop,os,services,terminal') throw new Error('Incomplete component set');
  for (const component of Object.values(manifest.components)) {
    if (!/^[a-zA-Z0-9_.-]+\/[a-zA-Z0-9_.-]+$/.test(component.repository)) throw new Error('Invalid repository');
    if (!/^[a-f0-9]{40}$/.test(component.revision)) throw new Error('Component must use an immutable revision');
    if (!component.requiredChecks?.length) throw new Error('Each component needs required checks');
  }
}

export function verifyManifest(bytes, signature, publicKey) {
  if (!verify(null, bytes, publicKey, Buffer.from(signature, 'base64'))) throw new Error('Invalid manifest signature');
  const manifest = JSON.parse(bytes.toString());
  validateManifest(manifest);
  return manifest;
}

export async function publish({url, token, repository, revision, manifest, privateKey, signal}) {
  validateManifest(manifest);
  const request = async (path, body, method = body === undefined ? 'GET' : 'POST') => {
    const response = await fetch(`${url}/api/v1${path}`, {
      method, signal, headers: {Authorization: `token ${token}`, 'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!response.ok) throw new Error(`${method} ${path}: HTTP ${response.status}`);
    return response.status === 204 ? null : response.json();
  };
  // Read checks at immutable revisions, including every named required context.
  for (const component of Object.values(manifest.components)) {
    const combined = await request(`/repos/${component.repository}/commits/${component.revision}/status`);
    for (const context of component.requiredChecks) {
      const status = combined.statuses.find(item => item.context === context);
      if (!status || status.status !== 'success') throw new Error(`Required check failed: ${component.repository} ${context}`);
    }
  }
  const bytes = Buffer.from(JSON.stringify(manifest, null, 2) + '\n');
  const key = createPrivateKey(privateKey);
  const signature = sign(null, bytes, key).toString('base64');
  verifyManifest(bytes, signature, createPublicKey(key));
  const releases = await request(`/repos/${repository}/releases?limit=100`);
  let release = releases.find(item => item.tag_name === manifest.release);
  if (release) {
    const tag = await request(`/repos/${repository}/tags/${manifest.release}`);
    if (tag.commit.sha !== revision) throw new Error('Release tag already identifies another revision');
  } else {
    release = await request(`/repos/${repository}/releases`, {
      tag_name: manifest.release, target_commitish: revision, name: manifest.release,
      body: `Validated component set for ${manifest.release}`, draft: true, prerelease: false,
    });
  }
  // Resume a partial draft, but never replace an existing artifact with different bytes.
  const assets = await request(`/repos/${repository}/releases/${release.id}/assets`);
  for (const [name, content] of [['manifest.json', bytes], ['manifest.json.sig', Buffer.from(signature)]]) {
    const existing = assets.find(asset => asset.name === name);
    if (existing) {
      const response = await fetch(`${url}${new URL(existing.browser_download_url).pathname}`, {signal, headers: {Authorization: `token ${token}`}});
      if (!response.ok || !Buffer.from(await response.arrayBuffer()).equals(content)) throw new Error(`Immutable release artifact conflict: ${name}`);
      continue;
    }
    const data = new FormData();
    data.append('attachment', new Blob([content]), name);
    const response = await fetch(`${url}/api/v1/repos/${repository}/releases/${release.id}/assets?name=${name}`, {
      method: 'POST', signal, headers: {Authorization: `token ${token}`}, body: data,
    });
    if (!response.ok) throw new Error(`Release artifact upload: HTTP ${response.status}`);
  }
  await request(`/repos/${repository}/releases/${release.id}`, {draft: false}, 'PATCH');
  return {release: manifest.release, revision, releaseId: release.id};
}
