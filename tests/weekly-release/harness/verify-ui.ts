import {randomUUID} from 'node:crypto';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {mkdir,mkdtemp,writeFile,readFile,chmod,readdir} from 'node:fs/promises';
import {api,root,owner} from './environment.js';
import {attachVerified,type MediaProof} from './media.js';
import type {Environment} from './types.js';
const exec=promisify(execFile);
const imageTag='localhost/foundry-ui-verifier:1.56.1';
export async function ensureVerifier(signal?:AbortSignal){
 try{await exec('docker',['image','inspect',imageTag]);}catch{await exec('docker',['build','-f',`${root}infra/verifier.Dockerfile`,'-t',imageTag,root],{signal,timeout:600000,maxBuffer:4*1024*1024});}
 return (await exec('docker',['image','inspect',imageTag,'--format','{{.Id}}'])).stdout.trim();
}
export async function verifyUI(env:Environment,pr:number,phase='', verifierScript='verify-ui.cjs'){
 const image=await ensureVerifier(env.signal);
 await mkdir(`${root}.local/implementation`,{recursive:true});
 const dir=await mkdtemp(`${root}.local/implementation/${env.id}-`);await mkdir(`${dir}/input`,{recursive:true});await mkdir(`${dir}/output`,{recursive:true});await chmod(`${dir}/output`,0o777);await chmod(`${dir}/input`,0o755);
 await writeFile(`${dir}/input/verify-ui.cjs`,await readFile(`${root}infra/${verifierScript}`));await chmod(`${dir}/input/verify-ui.cjs`,0o644);
 for(const [name,sha]of [['before',env.baseSha],['after',env.headSha]]){
  const file=await api(`/repos/${owner}/${env.repo}/contents/index.html?ref=${sha}`,undefined,'GET',env.signal);
  await writeFile(`${dir}/input/${name}.html`,Buffer.from(file.content,'base64'));await chmod(`${dir}/input/${name}.html`,0o644);
 }
 const name=`foundry-verify-${env.id}-${randomUUID().slice(0,8)}`;
 try{
  await exec('docker',['run','--name',name,'--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--memory','1g','--cpus','2','--pids-limit','256','--shm-size','256m','--tmpfs','/tmp:rw,size=512m','-e','HOME=/tmp','-v',`${dir}/input:/input:ro`,'-v',`${dir}/output:/output:rw`,'-v',`${dir}/input/verify-ui.cjs:/verify-ui.cjs:ro`,'--entrypoint','node',image,'/verify-ui.cjs'],{signal:env.signal,timeout:120000,maxBuffer:1024*1024});
 }catch(error){await writeFile(`${dir}/verifier-error.log`,String((error as {stderr?:string}).stderr??error));env.signal.throwIfAborted();if(!await readFile(`${dir}/output/checks.json`,'utf8').catch(()=>''))throw new Error('Isolated browser verifier failed before producing checks');}
 finally{await exec('docker',['rm','-f',name],{timeout:15000}).catch(()=>{});}
 const result=JSON.parse(await readFile(`${dir}/output/checks.json`,'utf8'));
 const media:MediaProof[]=[];
 for(const file of (await readdir(`${dir}/output`)).filter(x=>/\.(png|webm|json)$/.test(x))){
  const proof=await attachVerified(env.repo,pr,`${dir}/output/${file}`,phase?`${phase}-${file}`:file,file.endsWith('.png')?'image/png':file.endsWith('.webm')?'video/webm':'application/json',file==='before.png'?env.baseSha:env.headSha);
  media.push({...proof,name:file});
 }
 return {...result,media,image};
}
