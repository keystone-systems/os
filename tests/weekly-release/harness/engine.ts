import {createHash} from 'node:crypto';
import {spawn} from 'node:child_process';
import {mkdir, open} from 'node:fs/promises';
import {request} from 'node:http';
import {setTimeout as sleep} from 'node:timers/promises';
import {resolve} from 'node:path';

function ping(socket: string): Promise<boolean> {
  return new Promise(resolve => {
    const req = request({socketPath: socket, path: '/_ping', timeout: 1000}, response => {
      response.resume();
      resolve(response.statusCode === 200);
    });
    req.on('error', () => resolve(false));
    req.on('timeout', () => req.destroy());
    req.end();
  });
}

export async function ensureEngine(signal: AbortSignal): Promise<void> {
  const socket = `/run/user/${process.getuid!()}/ks-${createHash('sha256').update(resolve('.')).digest('hex').slice(0, 10)}.sock`;
  if (process.env.CONTAINER_SOCKET !== socket) throw new Error('Run seed-env in this checkout before starting the isolated engine');
  if (await ping(socket)) return;
  await mkdir('.local', {recursive: true});
  const log = await open('.local/engine.log', 'a', 0o600);
  const environment = {...process.env};
  delete environment.CONTAINER_HOST;
  delete environment.DOCKER_HOST;
  const child = spawn('podman', [
    '--root', resolve('.local/engine-storage'), '--runroot', resolve('.local/engine-run'),
    'system', 'service', '--time=0', `unix://${socket}`,
  ], {env: environment, detached: true, stdio: ['ignore', log.fd, log.fd]});
  child.unref();
  await log.close();
  for (let attempt = 0; attempt < 40; attempt++) {
    signal.throwIfAborted();
    if (await ping(socket)) return;
    await sleep(250, undefined, {signal});
  }
  throw new Error('Dedicated Podman engine did not start. Inspect .local/engine.log');
}
