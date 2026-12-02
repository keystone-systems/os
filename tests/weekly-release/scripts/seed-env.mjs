import {access, readFile, writeFile} from 'node:fs/promises';
import {randomBytes, createHash} from 'node:crypto';
import {resolve} from 'node:path';
import {parse} from 'dotenv';
try {
  await access('.env');
  console.log('Existing environment preserved.');
  process.exit(0);
} catch (error) {
  if (error.code !== 'ENOENT') throw error;
}
const sourceIndex = process.argv.indexOf('--providers-from');
const providers = sourceIndex >= 0 ? parse(await readFile(process.argv[sourceIndex + 1])) : {};
const secret = () => randomBytes(24).toString('hex');
const socket = `/run/user/${process.getuid()}/ks-${createHash('sha256').update(resolve('.')).digest('hex').slice(0, 10)}.sock`;
const values = {
  COMPOSE_PROJECT_NAME: 'keystone-automation',
  FORGEJO_PORT: '23200', FORGEJO_AUTO_LOGIN_PORT: '23201',
  RUSTFS_PORT: '29200', RUSTFS_CONSOLE_PORT: '29201',
  FORGEJO_USER: 'ncrmro', FORGEJO_EMAIL: 'ncrmro@example.test', FORGEJO_ORG: 'keystone-evals',
  FORGEJO_PASSWORD: secret(), FORGEJO_BOT_PASSWORD: secret(), POSTGRES_PASSWORD: secret(),
  RUSTFS_ACCESS_KEY: 'keystone-lab', RUSTFS_SECRET_KEY: secret(),
  RUNNER_SECRET: randomBytes(20).toString('hex'), AUTO_LOGIN_HEADER_SECRET: secret(),
  CONTAINER_SOCKET: socket, CONTAINER_HOST: `unix://${socket}`, DOCKER_HOST: `unix://${socket}`,
  OPENAI_API_KEY: providers.OPENAI_API_KEY || '', OPENAI_MODEL: providers.OPENAI_MODEL || 'gpt-4.1-mini',
  SPARK_BASE_URL: providers.SPARK_BASE_URL || '', SPARK_MODEL: providers.SPARK_MODEL || '',
  SPARK_API_KEY: providers.SPARK_API_KEY || '',
};
await writeFile('.env', Object.entries(values).map(([key, value]) => `${key}=${JSON.stringify(value)}`).join('\n') + '\n', {mode: 0o600, flag: 'wx'});
console.log('Created fresh lab credentials and isolated engine configuration.');
