import {releaseScenario} from './release-scenario.js';
import {piImage} from './pi-image.js';
import {implementationScenario} from './implementation.js';
import { readFile } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import { api,owner,root } from './environment.js';
import { grade } from './grader.js';
import type { Environment, Evidence, Expected, Scenario } from './types.js';
export async function loadScenario(path:string):Promise<Scenario> {
 const descriptor=JSON.parse(await readFile(`${path}/scenario.json`,'utf8'));
 if(descriptor.kind==='release-readiness')return releaseScenario(path);
 if(descriptor.kind==='issue-implementation')return implementationScenario(path);
 const expected:Expected=JSON.parse(await readFile(`${path}/expected-findings.json`,'utf8'));
 let env:Environment;let runId:number;
 const repoPath=()=>`/repos/${owner}/${env.repo}`;
 async function file(path:string,content:string,branch='main'){
  let existing;try{existing=await api(`${repoPath()}/contents/${path}?ref=${branch}`);}catch{}
  await api(`${repoPath()}/contents/${path}`,{branch,content:Buffer.from(content).toString('base64'),message:`Seed ${path}`,...(existing?{sha:existing.sha}:{})},existing?'PUT':'POST',env.signal);
 }
 return {
 async seed(e){env=e;env.kind=descriptor.kind;
  if(!['pr-review','release-review'].includes(env.kind))throw new Error(`Unsupported scenario kind: ${env.kind}`);
  await api(`/orgs/${owner}/repos`,{name:env.repo,private:true,auto_init:true,default_branch:'main'},'POST',env.signal);
  await api(repoPath(),{has_actions:true},'PATCH',env.signal);
  const script=(await readFile(`${root}infra/pi-agent.mjs`,'utf8'))+'\n'+await readFile(`${root}infra/review.mjs`,'utf8');
  const fields=['evaluation_id','base_sha','head_sha','issue','kind'];
  const workflow=`name: Foundry review ${env.repo}\non:\n  workflow_dispatch:\n    inputs:\n${fields.map(k=>`      ${k}:\n        required: true\n        type: string`).join('\n')}\njobs:\n  review:\n    runs-on: foundry\n    container:\n      image: ${piImage}\n    steps:\n      - name: Review immutable range\n        env:\n          REPOSITORY: ${owner}/${env.repo}\n${fields.map(k=>`          ${k.toUpperCase()}: \${{ inputs.${k} }}`).join('\n')}\n          FORGEJO_TOKEN: \${{ secrets.FOUNDRY_TOKEN }}\n          MODEL_API_KEY: \${{ secrets.MODEL_API_KEY }}\n          MODEL_BASE_URL: \${{ secrets.MODEL_BASE_URL }}\n          MODEL: \${{ secrets.MODEL }}\n        run: |\n          cd /opt/foundry\n          node --input-type=module <<'FOUNDRY_SCRIPT'\n${script.split('\n').map(l=>'          '+l).join('\n')}\n          FOUNDRY_SCRIPT\n`;
  await file('.forgejo/workflows/review.yaml',workflow);
  await api(`${repoPath()}/collaborators/foundry-bot`,{permission:'write'},'PUT',env.signal);
  const token=(await readFile(`${root}.local/bot-token`,'utf8')).trim();
  const spark=process.env.FOUNDRY_PROVIDER==='spark';
  for(const [key,data] of Object.entries({FOUNDRY_TOKEN:token,MODEL_API_KEY:spark?process.env.SPARK_API_KEY:process.env.OPENAI_API_KEY,MODEL_BASE_URL:spark?process.env.SPARK_BASE_URL:'https://api.openai.com/v1',MODEL:spark?process.env.SPARK_MODEL:process.env.OPENAI_MODEL})){
   if(!data)throw new Error(`Missing ${key}`);await api(`${repoPath()}/actions/secrets/${key}`,{data},'PUT',env.signal);
  }
  for(const [p,c] of Object.entries(descriptor.base as Record<string,string>))await file(p,c);
  env.baseSha=(await api(`${repoPath()}/branches/main`)).commit.id;
  await api(`${repoPath()}/tags`,{tag_name:'eval-base',target:env.baseSha});
  const branch=env.kind==='pr-review'?'candidate':'main';
  if(branch!=='main')await api(`${repoPath()}/branches`,{new_branch_name:branch,old_ref_name:env.baseSha});
  for(const [p,c] of Object.entries(descriptor.candidate as Record<string,string>))await file(p,c,branch);
  env.headSha=(await api(`${repoPath()}/branches/${branch}`)).commit.id;
  await api(`${repoPath()}/tags`,{tag_name:'eval-candidate',target:env.headSha});
  const prompt=await readFile(`${path}/PROMPT.md`,'utf8');
  const item=await api(`${repoPath()}/${env.kind==='pr-review'?'pulls':'issues'}`,{title:`${env.kind} ${env.id}`,body:prompt,...(env.kind==='pr-review'?{head:branch,base:'main'}:{})});env.issue=item.number;
 },
 async trigger(){const run=await api(`${repoPath()}/actions/workflows/review.yaml/dispatches`,{ref:'main',return_run_info:true,inputs:{evaluation_id:env.id,base_sha:env.baseSha,head_sha:env.headSha,issue:String(env.issue),kind:env.kind}},'POST',env.signal);runId=run.run_id ?? run.id;env.runId=runId;if(!runId)throw new Error('Dispatch returned no run ID');},
 async observe(_e,signal){
  for(;;){
   const run=await api(`${repoPath()}/actions/runs/${runId}`,undefined,'GET',signal);
   if(run.status==='completed' || ['success','failure','cancelled','skipped'].includes(run.status)){
    if(run.conclusion!=='success'&&run.status!=='success')throw new Error(`Workflow ${runId}: ${run.conclusion||run.status}`);
    const comments=await api(`${repoPath()}/issues/${env.issue}/comments`,undefined,'GET',signal);
    const found=comments.filter((x:any)=>x.body.startsWith(`<!-- foundry:${env.id} -->\n`));if(found.length!==1)throw new Error('Missing or ambiguous review report');
    const report=JSON.parse(found[0].body.split('\n').slice(1).join('\n'));
    const assets=await api(`${repoPath()}/issues/${env.issue}/assets`);
    let reviewSha;let reviewState;
    const attachment=assets.find((a:any)=>a.name==='review.json');
    const token=(await readFile(`${root}.local/token`,'utf8')).trim();
    const downloaded=attachment?await fetch(attachment.browser_download_url,{signal,headers:{Authorization:`token ${token}`}}):undefined;
    const attachmentVerified=!!downloaded?.ok && JSON.stringify(await downloaded.json())===JSON.stringify(report);
    if(env.kind==='pr-review'){const reviews=await api(`${repoPath()}/pulls/${env.issue}/reviews`);const review=reviews.find((r:any)=>r.body===JSON.stringify(report));reviewSha=review?.commit_id;reviewState=review?.state;}
    return {report,workflowCompleted:true,reviewSha,reviewState,attachmentVerified,attachments:assets.map((a:any)=>a.browser_download_url)} as Evidence;
   }
   await sleep(2000,undefined,{signal});
  }
 },
 async grade(evidence){return grade(evidence,expected,env,env.kind==='pr-review');}
 };
}
