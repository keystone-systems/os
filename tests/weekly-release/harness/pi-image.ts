import {createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {mkdtemp, copyFile, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
const root=new URL('../',import.meta.url).pathname;
const hash=createHash('sha256');
for(const name of ['infra/pi.Dockerfile','pnpm-lock.yaml','.npmrc'])hash.update(readFileSync(root+name));
export const piImage=`localhost/foundry-pi:${hash.digest('hex').slice(0,16)}`;
export async function ensurePiImage(signal:AbortSignal){
 const exec=promisify(execFile);
 try{await exec('docker',['image','inspect',piImage],{signal});return;}catch{}
 const context = await mkdtemp(join(tmpdir(), 'keystone-pi-'));
 try {
  for (const file of ['package.json', 'pnpm-lock.yaml', '.npmrc']) await copyFile(root + file, join(context, file));
  await copyFile(root + 'infra/pi.Dockerfile', join(context, 'Dockerfile'));
  await exec('docker',['build','-t',piImage,context],{signal,maxBuffer:8*1024*1024});
 } finally { await rm(context, {recursive: true, force: true}); }
}
