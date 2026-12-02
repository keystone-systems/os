import {registerAgent,type Agent} from '@vercel/agent-eval';
import { randomUUID } from 'node:crypto';
import { mkdir,writeFile } from 'node:fs/promises';
import { api,owner,root } from './environment.js';
import {loadScenario} from './scenario.js';
import type {Environment} from './types.js';
const definition={name:'forgejo-actions',displayName:'Forgejo automation',defaultModel:'default',o11yAgentName:'forgejo-actions',runnerPath:'/unused/custom-adapter',getApiKeyEnvVar:()=> 'OPENAI_API_KEY',install:()=>[],configFiles:()=>[],authEnv:()=>({})} satisfies Agent['definition'];
export const agent:Agent={name:definition.name,displayName:definition.displayName,getApiKeyEnvVar:definition.getApiKeyEnvVar,getDefaultModel:()=>definition.defaultModel,definition,
 async run(fixturePath,options){
 const start=Date.now();const id=randomUUID();const signal=AbortSignal.any([...(options.signal?[options.signal]:[]),AbortSignal.timeout(Math.max(1,options.timeout-15000))]);
 const env:Environment={id,repo:`eval-${id}`,baseSha:'',headSha:'',issue:0,kind:'pr-review',signal};
 let success=false;let output='';let error;let evidence;let grade;
 try{const scenario=await loadScenario(fixturePath);await scenario.seed(env);await scenario.trigger(env);evidence=await scenario.observe(env,signal);grade=await scenario.grade(evidence);success=grade.success;output=JSON.stringify({evaluationId:id,repository:`${owner}/${env.repo}`,evidence,grade});}
 catch(cause){error=cause instanceof Error?cause.message:String(cause);output=JSON.stringify({evaluationId:id,error});}
 finally{
  if(signal.aborted)for(const run of new Set([...(env.runIds??[]),...(env.runId?[env.runId]:[])]))try{await api(`/repos/${owner}/${env.repo}/actions/runs/${run}/cancel`,{},'POST',AbortSignal.timeout(5000));}catch{}
  // Retain native review/media artifacts by default. Cleanup is scoped to this run's repo.
  if(process.env.FOUNDRY_CLEANUP==='delete')try{await api(`/repos/${owner}/${env.repo}`,undefined,'DELETE',AbortSignal.timeout(10000));}catch{error='Repository cleanup failed';success=false;}
  await mkdir(`${root}results/${id}`,{recursive:true});await writeFile(`${root}results/${id}/result.json`,JSON.stringify({id,success,error,evidence,grade},null,2));
 }
 return {success,output,error,duration:Date.now()-start,testResult:{success,output},generatedFiles:{'foundry-result.json':Buffer.from(output)}};
 }};
registerAgent(agent);
