import {ensureEngine} from './engine.js';
import {ensurePiImage} from './pi-image.js';
import { randomBytes } from 'node:crypto';
import { config } from 'dotenv';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
config({quiet:true});
const exec = promisify(execFile);
export const root = new URL('../', import.meta.url).pathname;
export const baseUrl = `http://127.0.0.1:${process.env.FORGEJO_PORT || 23200}`;
export const owner = process.env.FORGEJO_ORG || 'keystone-evals';
export async function compose(args:string[], signal?:AbortSignal) {
 try { return await exec('docker-compose',args,{cwd:root,signal,maxBuffer:4*1024*1024}); }
 catch { throw new Error(`Compose operation failed: ${args.slice(0,2).join(' ')}; inspect docker compose logs locally`); }
}
export async function api(path:string, body?:unknown, method = body === undefined?'GET':'POST', signal?:AbortSignal):Promise<any> {
 const token = (await readFile(`${root}.local/token`,'utf8')).trim();
 const r = await fetch(`${baseUrl}/api/v1${path}`,{method,signal,headers:{Authorization:`token ${token}`,...(body===undefined?{}:{'Content-Type':'application/json'})},body:body===undefined?undefined:JSON.stringify(body)});
 if(!r.ok) throw new Error(`${method} ${path}: HTTP ${r.status}`);
 const text=await r.text(); return text?JSON.parse(text):undefined;
}
export async function upload(repo:string,index:number,name:string,bytes:Uint8Array,mime:string) {
 const token = (await readFile(`${root}.local/token`,'utf8')).trim();
 const form=new FormData();form.append('attachment',new Blob([Uint8Array.from(bytes)],{type:mime}),name);
 const r=await fetch(`${baseUrl}/api/v1/repos/${owner}/${repo}/issues/${index}/assets`,{method:'POST',headers:{Authorization:`token ${token}`},body:form});
 if(!r.ok)throw new Error(`Attachment upload: HTTP ${r.status}`);
 return r.json();
}
export async function provision(signal:AbortSignal) {
 await ensureEngine(signal);
 await ensurePiImage(signal);
 await mkdir(`${root}.local`,{recursive:true});
 await compose(['up','-d','postgres','queue','rustfs','forgejo','auto-login'],signal);
 for(;;){signal.throwIfAborted();try{if((await fetch(`${baseUrl}/api/healthz`,{signal})).ok)break;}catch{}await sleep(2000,undefined,{signal});}
 const user=process.env.FORGEJO_USER!;
 const basic=Buffer.from(`${user}:${process.env.FORGEJO_PASSWORD}`).toString('base64');
 const exists=await fetch(`${baseUrl}/api/v1/users/${user}`,{signal});
 if(exists.status===404) await compose(['exec','-T','--user','git', '-e',`SEED_PASSWORD=${process.env.FORGEJO_PASSWORD}`,'forgejo','sh','-c',`forgejo admin user create --username '${user}' --password "$SEED_PASSWORD" --email '${process.env.FORGEJO_EMAIL}' --admin --must-change-password=false`],signal);
 let valid=false;
 try{await api('/user');valid=true;}catch{}
 if(!valid){
 const r=await fetch(`${baseUrl}/api/v1/users/${user}/tokens`,{method:'POST',signal,headers:{Authorization:`Basic ${basic}`,'Content-Type':'application/json'},body:JSON.stringify({name:`foundry-${Date.now()}`,scopes:['all']})});
 if(!r.ok)throw new Error(`Token provisioning: ${r.status}`);
 await writeFile(`${root}.local/token`,(await r.json()).sha1,{mode:0o600});
 }
 try{await api(`/orgs/${owner}`);}catch{await api('/orgs',{username:owner,visibility:'private'});}
 const bot='foundry-bot';
 const botExists=await fetch(`${baseUrl}/api/v1/users/${bot}`,{signal});
 if(botExists.status===404)await api('/admin/users',{username:bot,email:'bot@example.test',password:process.env.FORGEJO_BOT_PASSWORD,must_change_password:false});
 try{await readFile(`${root}.local/bot-token`);}catch{
  const r=await fetch(`${baseUrl}/api/v1/users/${bot}/tokens`,{method:'POST',signal,headers:{Authorization:`Basic ${Buffer.from(`${bot}:${process.env.FORGEJO_BOT_PASSWORD}`).toString('base64')}`,'Content-Type':'application/json'},body:JSON.stringify({name:`foundry-${Date.now()}`,scopes:['write:repository','write:issue']})});
  if(!r.ok)throw new Error(`Bot token provisioning: ${r.status}`);
  await writeFile(`${root}.local/bot-token`,(await r.json()).sha1,{mode:0o600});
 }
 const implementer='foundry-implementer';
 let implementerPassword=await readFile(`${root}.local/implementer-password`,'utf8').catch(()=> '');
 if(!implementerPassword){implementerPassword=randomBytes(24).toString('hex');await writeFile(`${root}.local/implementer-password`,implementerPassword,{mode:0o600});}
 const implementerExists=await fetch(`${baseUrl}/api/v1/users/${implementer}`,{signal});
 if(implementerExists.status===404)await api('/admin/users',{username:implementer,email:'implementer@example.test',password:implementerPassword,must_change_password:false});
 try{await readFile(`${root}.local/implementer-token`);}catch{
  const r=await fetch(`${baseUrl}/api/v1/users/${implementer}/tokens`,{method:'POST',signal,headers:{Authorization:`Basic ${Buffer.from(`${implementer}:${implementerPassword}`).toString('base64')}`,'Content-Type':'application/json'},body:JSON.stringify({name:`foundry-${Date.now()}`,scopes:['write:repository','write:issue']})});
  if(!r.ok)throw new Error(`Implementer token provisioning: ${r.status}`);
  await writeFile(`${root}.local/implementer-token`,(await r.json()).sha1,{mode:0o600});
 }
 const secret=process.env.RUNNER_SECRET!;
 const previousConfiguration = await readFile(`${root}.local/runner.yaml`, 'utf8').catch(() => '');
 if (previousConfiguration) {
  await compose(['--profile','runner','up','-d','runner'],signal);
  return;
 }
 const registered=await compose(['exec','-T','--user','git','forgejo','forgejo','forgejo-cli','actions','register','--name','foundry-runner','--scope',owner,'--secret',secret],signal);
 const uuid=registered.stdout.match(/[0-9a-f]{8}-[0-9a-f-]{27,}/)?.[0];
 if(!uuid)throw new Error('Runner registration returned no UUID');
 const runnerConfiguration = `log:\n  level: info\nrunner:\n  capacity: 2\n  timeout: 15m\n  labels:\n    - 'foundry:docker://node:22-bookworm'\ncontainer:\n  network: ${process.env.COMPOSE_PROJECT_NAME||'keystone-automation'}_default\n  docker_host: unix:///var/run/docker.sock\nserver:\n  connections:\n    forgejo:\n      url: http://forgejo:3000\n      uuid: ${uuid}\n      token: ${secret}\n`;
 await writeFile(`${root}.local/runner.yaml`, runnerConfiguration, {mode:0o600});
 await compose(['--profile','runner','up','-d','runner'],signal);
}
