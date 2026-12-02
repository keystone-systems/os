import {randomUUID} from 'node:crypto';
import {mkdir, writeFile} from 'node:fs/promises';
import {weeklyReleaseScenario} from '../harness/weekly-release.js';
import {provision, root} from '../harness/environment.js';
import type {Environment} from '../harness/types.js';

const signal = AbortSignal.timeout(600_000);
await provision(signal);
let passed = true;
for (const blocked of [false, true]) {
  const id = randomUUID();
  const env: Environment = {id, repo: `weekly-${id}`, baseSha: '', headSha: '', issue: 0, kind: 'release-review', signal};
  const scenario = weeklyReleaseScenario(blocked);
  let result: unknown;
  const started = Date.now();
  try {
    await scenario.seed(env);
    await scenario.trigger(env);
    const evidence = await scenario.observe(env, signal);
    const grade = await scenario.grade(evidence);
    passed &&= grade.success;
    result = {id, blocked, seconds: (Date.now() - started) / 1000, grade, evidence, runIds: env.runIds};
  } catch (error) {
    passed = false;
    result = {id, blocked, error: error instanceof Error ? error.message : String(error), runIds: env.runIds};
  }
  await mkdir(`${root}results/${id}`, {recursive: true});
  await writeFile(`${root}results/${id}/result.json`, JSON.stringify(result, null, 2) + '\n');
  console.log(JSON.stringify(result));
}
process.exitCode = passed ? 0 : 1;
