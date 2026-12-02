import {generateKeyPairSync, verify} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {api, owner, root} from './environment.js';
import {dispatch, waitRun} from './automation.js';
import {piImage} from './pi-image.js';
import type {Environment, Scenario} from './types.js';

export function weeklyReleaseScenario(blocked: boolean): Scenario {
  let environment: Environment;
  let manifest: any;
  let publicKey: string;
  let runId: number;
  const repoPath = () => `/repos/${owner}/${environment.repo}`;
  async function put(repository: string, path: string, content: string) {
    return api(`/repos/${owner}/${repository}/contents/${path}`, {
      branch: 'main', content: Buffer.from(content).toString('base64'), message: `Seed ${path}`,
    }, 'POST', environment.signal);
  }
  return {
    async seed(env) {
      environment = env;
      env.kind = 'release-review';
      const keys = generateKeyPairSync('ed25519');
      publicKey = keys.publicKey.export({type: 'spki', format: 'pem'}).toString();
      const privateKey = keys.privateKey.export({type: 'pkcs8', format: 'pem'}).toString();
      manifest = {schema: 1, release: 'weekly-2026-11-30.1', components: {}};
      for (const component of ['os', 'terminal', 'desktop', 'services']) {
        const name = `${env.repo}-${component}`;
        await api(`/orgs/${owner}/repos`, {name, private: true, auto_init: true, default_branch: 'main'});
        await api(`/repos/${owner}/${name}/collaborators/foundry-bot`, {permission: 'read'}, 'PUT');
        const branch = await api(`/repos/${owner}/${name}/branches/main`);
        const revision = branch.commit.id;
        // These are controlled component-status fixtures. Publication itself runs in Actions.
        await api(`/repos/${owner}/${name}/statuses/${revision}`, {
          context: 'component/verify', state: blocked && component === 'os' ? 'failure' : 'success',
          description: 'Deterministic release-policy fixture',
        });
        manifest.components[component] = {repository: `${owner}/${name}`, revision, requiredChecks: ['component/verify']};
      }
      await api(`/orgs/${owner}/repos`, {name: env.repo, private: true, auto_init: true, default_branch: 'main'});
      await api(repoPath(), {has_actions: true}, 'PATCH');
      await api(`${repoPath()}/collaborators/foundry-bot`, {permission: 'write'}, 'PUT');
      const token = (await readFile(`${root}.local/bot-token`, 'utf8')).trim();
      for (const [key, data] of Object.entries({RELEASE_TOKEN: token, RELEASE_KEY: privateKey})) {
        await api(`${repoPath()}/actions/secrets/${key}`, {data}, 'PUT');
      }
      const source = await readFile(`${root}release/publish.mjs`, 'utf8');
      const script = `${source}\nconsole.log(JSON.stringify(await publish({\n` +
        `url: 'http://forgejo:3000', token: process.env.RELEASE_TOKEN, repository: process.env.REPOSITORY,\n` +
        `revision: process.env.REVISION, manifest: JSON.parse(process.env.MANIFEST), privateKey: process.env.RELEASE_KEY,\n` +
        `signal: AbortSignal.timeout(120000)\n})));`;
      const workflow = `name: Publish weekly release\non:\n  workflow_dispatch:\n    inputs:\n      revision:\n        required: true\n        type: string\njobs:\n  publish:\n    runs-on: foundry\n    container:\n      image: ${piImage}\n    steps:\n      - name: Validate and publish immutable release\n        env:\n          RELEASE_TOKEN: \${{ secrets.RELEASE_TOKEN }}\n          RELEASE_KEY: \${{ secrets.RELEASE_KEY }}\n          REPOSITORY: ${owner}/${env.repo}\n          REVISION: \${{ inputs.revision }}\n          MANIFEST: '${JSON.stringify(manifest)}'\n        run: |\n          node --input-type=module <<'RELEASE_SCRIPT'\n${script.split('\n').map(line => '          ' + line).join('\n')}\n          RELEASE_SCRIPT\n`;
      await put(env.repo, '.forgejo/workflows/weekly.yaml', workflow);
      env.headSha = (await api(`${repoPath()}/branches/main`)).commit.id;
      env.baseSha = env.headSha;
    },
    async trigger() {
      runId = await dispatch(environment, 'weekly.yaml', {revision: environment.headSha});
    },
    async observe(_env, signal) {
      const first = await waitRun(environment, runId, true);
      let duplicateStatus: string | undefined;
      if (!blocked) {
        const duplicate = await dispatch(environment, 'weekly.yaml', {revision: environment.headSha});
        duplicateStatus = (await waitRun(environment, duplicate, true)).status;
      }
      const jobs = await api(`${repoPath()}/actions/runs/${runId}/jobs`);
      const tokenForLogs = (await readFile(`${root}.local/token`, 'utf8')).trim();
      const jobLog = await fetch(`http://127.0.0.1:${process.env.FORGEJO_PORT}${'/api/v1'}${repoPath()}/actions/jobs/${jobs[0].id}/logs`, {signal, headers: {Authorization: `token ${tokenForLogs}`}});
      if (!jobLog.ok) throw new Error('Cannot verify workflow failure reason');
      const expectedFailure = /Required check failed: .*?-os component\/verify/.test(await jobLog.text());
      const releases = await api(`${repoPath()}/releases`);
      const published = releases.filter((release: any) => !release.draft);
      let signatureVerified = false;
      let manifestMatches = false;
      if (published.length === 1) {
        const assets = await api(`${repoPath()}/releases/${published[0].id}/assets`);
        const token = (await readFile(`${root}.local/token`, 'utf8')).trim();
        const download = async (name: string) => {
          const asset = assets.find((item: any) => item.name === name);
          if (!asset) throw new Error(`Missing ${name}`);
          const response = await fetch(asset.browser_download_url, {signal, headers: {Authorization: `token ${token}`}});
          if (!response.ok) throw new Error(`Download failed: ${response.status}`);
          return Buffer.from(await response.arrayBuffer());
        };
        const bytes = await download('manifest.json');
        const signature = await download('manifest.json.sig');
        signatureVerified = verify(null, bytes, publicKey, Buffer.from(signature.toString(), 'base64'));
        manifestMatches = JSON.stringify(JSON.parse(bytes.toString())) === JSON.stringify(manifest);
      }
      return {
        report: {evaluation_id: environment.id, base_sha: environment.baseSha, head_sha: environment.headSha, decision: blocked ? 'block' : 'approve', findings: []},
        workflowCompleted: true, attachments: [],
        releaseReadiness: {firstStatus: first.status, expectedFailure, duplicateStatus, published: published.length, signatureVerified, manifestMatches},
      };
    },
    async grade(evidence) {
      const result = evidence.releaseReadiness;
      const checks: Record<string, boolean> = blocked ? {
        failedCheckBlocksWorkflow: result.firstStatus === 'failure' && result.expectedFailure, unpublished: result.published === 0,
      } : {
        workflowPassed: result.firstStatus === 'success', duplicatePassed: result.duplicateStatus === 'success',
        singleRelease: result.published === 1, signatureVerified: result.signatureVerified, manifestMatches: result.manifestMatches,
      };
      return {success: Object.values(checks).every(Boolean), checks, matches: {}, unexpected: []};
    },
  };
}
