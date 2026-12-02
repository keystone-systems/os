import {readFile,writeFile,mkdir} from 'node:fs/promises';
import {api,owner,root} from './environment.js';
import {seedSecrets,dispatch,waitRun} from './automation.js';
import {reviewWorkflow,prereleaseWorkflow} from './release-workflows.js';
import {verifyUI} from './verify-ui.js';
import {attachVerified} from './media.js';
import {gradeRelease} from './release-grade.js';
import type {Environment,Evidence,Scenario} from './types.js';
export async function releaseScenario(path:string):Promise<Scenario>{
 const descriptor=JSON.parse(await readFile(`${path}/scenario.json`,'utf8'));
 let env:Environment,ui:any,inputs:Record<string,string>,runId:number;
 const prefix=()=>`/repos/${owner}/${env.repo}`;
 const report=async(id:string,kind:string)=>{
  const comments=await api(`${prefix()}/issues/${env.issue}/comments`);
  const matches=comments.filter((c:any)=>c.user.login==='foundry-bot'&&c.body.startsWith(`<!-- readiness:${id}:${kind} -->\n`));
  if(matches.length!==1)throw new Error('Missing or ambiguous review');return JSON.parse(matches[0].body.split('\n').slice(1).join('\n'));
 };
 async function file(p:string,content:string){let existing;try{existing=await api(`${prefix()}/contents/${p}`);}catch{}
 await api(`${prefix()}/contents/${p}`,{branch:'main',content:Buffer.from(content).toString('base64'),message:`Seed ${p}`,...(existing?{sha:existing.sha}:{})},existing?'PUT':'POST',env.signal);}
 return {
 async seed(e){env=e;env.kind='release-review';
  await api(`/orgs/${owner}/repos`,{name:env.repo,private:true,auto_init:true,default_branch:'main'});await api(prefix(),{has_actions:true},'PATCH');await seedSecrets(env);
  const script=await readFile(`${root}infra/release-review.mjs`,'utf8');
  for(const kind of ['code','security','design'])await file(`.forgejo/workflows/${kind}-review.yaml`,reviewWorkflow(script,env.repo,kind));
  await file('.forgejo/workflows/prerelease.yaml',prereleaseWorkflow(await readFile(`${root}infra/release-gate.mjs`,'utf8'),env.repo));
  for(const [p,c]of Object.entries(descriptor.base))await file(p,c as string);
  const base=(await api(`${prefix()}/branches/main`)).commit.id;
  await api(`${prefix()}/releases`,{tag_name:'v1.0.0',target_commitish:base,name:'Last stable release',draft:false,prerelease:false});
  // Resolve the latest published stable release once; never review against a moving ref.
  const latest=await api(`${prefix()}/releases/latest`);if(latest.prerelease||latest.draft)throw new Error('Expected stable release');
  env.baseSha=(await api(`${prefix()}/tags/${encodeURIComponent(latest.tag_name)}`)).commit.sha;
  if(env.baseSha!==base)throw new Error('Last release resolution mismatch');
  for(const [p,c]of Object.entries(descriptor.candidate))await file(p,c as string);
  env.headSha=(await api(`${prefix()}/branches/main`)).commit.id;
  env.issue=(await api(`${prefix()}/issues`,{title:`Pre-release review ${env.id}`,body:await readFile(`${path}/PROMPT.md`,'utf8')})).number;
  ui=await verifyUI(env,env.issue,'prerelease','verify-release-ui.cjs');
  const manifest={evaluation_id:env.id,base_sha:env.baseSha,head_sha:env.headSha,...ui};
  await mkdir(`${root}results/${env.id}`,{recursive:true});const manifestPath=`${root}results/${env.id}/ui-evidence.json`;await writeFile(manifestPath,JSON.stringify(manifest,null,2));
  const proof=await attachVerified(env.repo,env.issue,manifestPath,'ui-evidence.json','application/json',env.headSha);
  const assets=await api(`${prefix()}/issues/${env.issue}/assets`);const asset=assets.find((a:any)=>a.browser_download_url===proof.url);if(!asset)throw new Error('Manifest missing');
  inputs={evaluation_id:env.id,base_sha:env.baseSha,head_sha:env.headSha,issue:String(env.issue),evidence_id:String(asset.id),evidence_sha256:proof.sha256,release_tag:'v1.1.0-rc.1'};
 },
 async trigger(){runId=await dispatch(env,'prerelease.yaml',inputs);},
 async observe(){
  const run=await waitRun(env,runId,true);const reports=await Promise.all(['code','security','design'].map(k=>report(env.id,k)));
  // Exercise the same reusable workflows through independent manual dispatches.
  let manualVerified=true;
  for(const kind of ['code','security','design']){
   const id=`${env.id}-manual-${kind}`;const manual=await dispatch(env,`${kind}-review.yaml`,{...inputs,evaluation_id:id});await waitRun(env,manual);
   const r=await report(id,kind);manualVerified&&=r.base_sha===env.baseSha&&r.head_sha===env.headSha&&r.evidence_id===inputs.evidence_id&&(!descriptor.blocked?r.decision==='approve':kind===(descriptor.blockedBy??'design')?r.decision==='block':true);
  }
  const assets=await api(`${prefix()}/issues/${env.issue}/assets`);const token=(await readFile(`${root}.local/token`,'utf8')).trim();
  for(const r of reports){const asset=assets.find((a:any)=>a.name===`${env.id}-${r.kind}.json`);if(!asset)throw new Error('Missing review attachment');
   const fetched=await fetch(asset.browser_download_url,{headers:{Authorization:`token ${token}`},signal:env.signal});if(!fetched.ok||JSON.stringify(await fetched.json())!==JSON.stringify(r))throw new Error('Review attachment mismatch');}
  const releases=await api(`${prefix()}/releases`);const release=releases.find((r:any)=>r.tag_name===inputs.release_tag)??null;
  const releaseSha=release?(await api(`${prefix()}/tags/${inputs.release_tag}`)).commit.sha:null;
  return {releaseReadiness:{reports,ui,release,releaseSha,runStatus:run.status,manualVerified,mediaVerified:ui.media.length>=3&&ui.media.every((m:any)=>m.sha256&&m.bytes>0),runIds:env.runIds},report:reports[0],workflowCompleted:true,attachments:assets.map((a:any)=>a.browser_download_url)} as Evidence;
 },
 async grade(e){return gradeRelease(e.releaseReadiness,{blocked:descriptor.blocked,blockedBy:descriptor.blockedBy},env);}
 };
}
