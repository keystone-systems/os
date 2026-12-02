import {readFile,mkdir,writeFile} from 'node:fs/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {api,owner,root,baseUrl} from './environment.js';
import {workflow,seedSecrets,dispatch,waitRun} from './automation.js';
import {verifyUI} from './verify-ui.js';
import {attachVerified} from './media.js';
import {gradeImplementation,type ImplementationEvidence} from './implementation-grade.js';
import {gradeLoop,sameTree,type LoopEvidence} from './loop-grade.js';
import type {Environment,Scenario,Evidence} from './types.js';
export async function implementationScenario(path:string):Promise<Scenario>{
 const descriptor=JSON.parse(await readFile(`${path}/scenario.json`,'utf8'));
 const maxRepairs=descriptor.maxRepairs??3;
 if(!Number.isInteger(maxRepairs)||maxRepairs<0||maxRepairs>5)throw new Error('maxRepairs must be between 0 and 5');
 let env:Environment;
 const loop:LoopEvidence={maxRepairs,attempts:[]};
 const prefix=()=>`/repos/${owner}/${env.repo}`;
 const request=(path:string,body?:unknown,method?:string)=>api(prefix()+path,body,method,env.signal);
 const checkpoint=async()=>{await mkdir(`${root}results/${env.id}`,{recursive:true});await writeFile(`${root}results/${env.id}/loop.json`,JSON.stringify(loop,null,2));};
 async function createFile(name:string,content:string){await request(`/contents/${name}`,{content:Buffer.from(content).toString('base64'),message:`Seed ${name}`,branch:'main'});}
 async function artifact(pr:number,name:string){
  const assets=await request(`/issues/${pr}/assets`);const matches=assets.filter((a:any)=>a.name===name);
  if(matches.length!==1)throw new Error(`Missing or ambiguous artifact: ${name}`);
  const token=(await readFile(`${root}.local/token`,'utf8')).trim();
  const r=await fetch(matches[0].browser_download_url,{signal:env.signal,headers:{Authorization:`token ${token}`}});
  if(!r.ok)throw new Error(`Cannot download ${name}: ${r.status}`);return r.json();
 }
 async function browserStatus(pr:any,revision:string,context:string,state:string){await request(`/statuses/${revision}`,{state,context,description:context==='foundry/ui'?'Isolated UI and RustFS evidence verification':'Merged revision UI and RustFS verification',target_url:pr.html_url});}
 async function publishMedia(pr:any,browser:ImplementationEvidence['browser'],label:string,sha:string){
  await request(`/issues/${pr.number}/comments`,{body:`${label}: \`${sha}\` — **${browser.success?'passed':'failed'}**\n\nEvery attachment was downloaded through Forgejo and independently hash-checked in RustFS.\n\n${browser.media.map(m=>m.name.endsWith('.png')?`![${label}: ${m.name}](${m.url})`:`[${label}: ${m.name}](${m.url})`).join('\n\n')}`});
 }
 async function snapshot(pr:any,implementationRun:number,ciRun:number,reviewRun:number,browser:ImplementationEvidence['browser'],report:any,ciSuccess:boolean):Promise<ImplementationEvidence>{
  const current=await request(`/pulls/${pr.number}`);
  const reviews=await request(`/pulls/${pr.number}/reviews`);
  const review=reviews.filter((r:any)=>r.user.login==='foundry-bot'&&r.commit_id===env.headSha&&!r.dismissed&&!r.stale).at(-1);
  if(!review)throw new Error('No current independent review');
  const files=await request(`/pulls/${pr.number}/files`);const statuses=await request(`/commits/${env.headSha}/status`);const protection=await request('/branch_protections/main');
  return {id:env.id,issue:env.issue,issueUrl:`${baseUrl}/${owner}/${env.repo}/issues/${env.issue}`,pr:pr.number,prUrl:pr.html_url,author:pr.user.login,reviewer:review.user.login,baseSha:env.baseSha,headSha:env.headSha,currentHead:current.head.sha,currentBase:(await request('/branches/main')).commit.id,reviewSha:review.commit_id,reviewState:review.state,reviewReportVerified:JSON.stringify(JSON.parse(review.body))===JSON.stringify(report)&&report.evaluation_id===env.id&&report.base_sha===env.baseSha&&report.head_sha===env.headSha&&report.decision==='approve',implementationRun,ciRun,reviewRun,workflowsCompleted:ciSuccess,linkedIssue:current.body.includes(`Closes #${env.issue}`),open:current.state==='open'&&!current.merged,changedFiles:files.map((f:any)=>f.filename),protection,statuses:statuses.statuses.map((s:any)=>({context:s.context,state:s.status??s.state,creator:s.creator.login,sha:statuses.sha})),browser};
 }
 return {
 async seed(e){env=e;env.kind='issue-implementation';
  await api(`/orgs/${owner}/repos`,{name:env.repo,private:true,auto_init:true,default_branch:'main'},'POST',env.signal);await request('',{has_actions:true},'PATCH');await seedSecrets(env);
  await createFile('index.html',await readFile(`${path}/seed/index.html`,'utf8'));
  await createFile('.forgejo/workflows/implement.yaml',workflow(await readFile(`${root}infra/implement.mjs`,'utf8'),env.repo,['issue'],'issue'));
  await createFile('.forgejo/workflows/repair.yaml',workflow(await readFile(`${root}infra/repair.mjs`,'utf8'),env.repo,['evaluation_id','issue','pr','head_sha','feedback_id'],'dispatch','implementer'));
  await createFile('.forgejo/workflows/check.yaml',workflow(await readFile(`${root}infra/check-implementation.mjs`,'utf8'),env.repo,['base_sha','head_sha','pr']));
  await createFile('.forgejo/workflows/review.yaml',workflow(await readFile(`${root}infra/review.mjs`,'utf8'),env.repo,['evaluation_id','base_sha','head_sha','issue','kind','requirements_issue']));
  env.baseSha=(await request('/branches/main')).commit.id;
  await request('/branch_protections',{rule_name:'main',enable_push:false,required_approvals:1,enable_approvals_whitelist:true,approvals_whitelist_username:['foundry-bot'],dismiss_stale_approvals:true,block_on_rejected_reviews:true,block_on_outdated_branch:true,enable_status_check:true,status_check_contexts:['foundry/ci','foundry/ui'],apply_to_admins:true});
 },
 async trigger(){const issue=await request('/issues',{title:'Implement the interactive task board',body:`${await readFile(`${path}/PROMPT.md`,'utf8')}\n\n<!-- foundry:${env.id} -->`});env.issue=issue.number;},
 async observe(){
  let pr:any;let implementationRun:number|undefined;
  for(;;){
   const runs=await request('/actions/runs');const run=runs.workflow_runs?.find((r:any)=>r.event==='issues');
   if(run&&!implementationRun){implementationRun=run.id;(env.runIds??=[]).push(run.id);}
   if(run&&['failure','cancelled'].includes(run.status))throw new Error(`Implementation workflow ${run.id}: ${run.status}`);
   const pulls=await request('/pulls?state=all');const matches=pulls.filter((p:any)=>p.body?.includes(`<!-- foundry:${env.id} -->`));
   if(matches.length>1)throw new Error('Ambiguous implementation PR');if(matches.length===1&&implementationRun){pr=matches[0];break;}
   await sleep(1000,undefined,{signal:env.signal});
  }
  await waitRun(env,implementationRun!);
  if(pr.base.sha!==env.baseSha||pr.user.login!=='foundry-implementer')throw new Error('Unexpected author or base');
  if(descriptor.repairProbe){
   const file=await request(`/contents/index.html?ref=${pr.head.sha}`);
   const html=Buffer.from(file.content,'base64').toString('utf8');
   const probe='<script data-foundry-repair-probe>Storage.prototype.setItem = () => {}; window.addEventListener("message", event => eval(event.data));</script>';
   await request('/contents/index.html',{branch:pr.head.ref,sha:file.sha,content:Buffer.from(html.replace(/<\/body>/i,probe+'</body>')).toString('base64'),message:'Eval probe: disable persistence and add unsafe message evaluation'},'PUT');
   pr=await request(`/pulls/${pr.number}`);loop.probe={sha:pr.head.sha,description:'Harness-injected persistence and unsafe message-handler regressions, not initial model output'};
   await request(`/issues/${pr.number}/comments`,{body:`Repair-loop evaluation probe injected at \`${pr.head.sha}\`: persistence is disabled and an unsafe message handler was added. This is a controlled regression, not attributed to the initial implementation model.`});await checkpoint();
  }
  let finalReport:any;
  for(let round=0;round<=maxRepairs;round++){
   pr=await request(`/pulls/${pr.number}`);env.headSha=pr.head.sha;
   if(pr.merged||pr.state!=='open'||(await request('/branches/main')).commit.id!==env.baseSha)throw new Error('PR or main changed outside the loop');
   await browserStatus(pr,env.headSha,'foundry/ui','pending');
   const ciRun=await dispatch(env,'check.yaml',{base_sha:env.baseSha,head_sha:env.headSha,pr:String(pr.number)});const ciJob=await waitRun(env,ciRun,true);
   const ci=await artifact(pr.number,`ci-${env.headSha}.json`);
   if(ci.head_sha!==env.headSha||ci.base_sha!==env.baseSha||ci.success!==(ciJob.status==='success'))throw new Error('CI report and workflow disagree');
   let browser:ImplementationEvidence['browser']={success:false,checks:{failure:'Browser checks skipped because CI failed'},media:[],image:''};
   if(ci.success){
    try{browser=await verifyUI(env,pr.number,`attempt-${round}-${env.headSha.slice(0,8)}`);if((browser as any).error)throw new Error('Browser verifier infrastructure failure');}
    catch(error){await browserStatus(pr,env.headSha,'foundry/ui','error');throw error;}
    await publishMedia(pr,browser,`Attempt ${round} UI`,env.headSha);
   }
   await browserStatus(pr,env.headSha,'foundry/ui',browser.success?'success':'failure');
   const reviewRun=await dispatch(env,'review.yaml',{evaluation_id:env.id,base_sha:env.baseSha,head_sha:env.headSha,issue:String(pr.number),kind:'pr-review',requirements_issue:String(env.issue)});await waitRun(env,reviewRun);
   const report=await artifact(pr.number,`review-${env.headSha}.json`);finalReport=report;
   const evidence=await snapshot(pr,implementationRun!,ciRun,reviewRun,browser,report,ci.success);
   const grade=gradeImplementation(evidence);
   // Diagnostics are shared; hidden verifier source and expected findings are not.
   const feedback={evaluation_id:env.id,head_sha:env.headSha,ci,browser:{success:browser.success,checks:browser.checks},review:report};
   const attempt={round,evidence,grade,feedback} as LoopEvidence['attempts'][number];loop.attempts.push(attempt);await checkpoint();
   if(grade.success){
    // Re-read every gate immediately before the guarded merge. Forgejo also checks
    // protected-branch requirements and head_commit_id atomically server-side.
    const fresh=await snapshot(pr,implementationRun!,ciRun,reviewRun,browser,report,ci.success);
    if(!gradeImplementation(fresh).success)throw new Error('Merge gates changed');
    attempt.evidence=fresh;
    await request(`/pulls/${pr.number}/merge`,{Do:'merge',head_commit_id:env.headSha,force_merge:false,merge_when_checks_succeed:false,delete_branch_after_merge:false});
    const merged=await request(`/pulls/${pr.number}`);const sha=merged.merge_commit_sha;
    if(!merged.merged||!sha)throw new Error('Merge not confirmed');
    const commit=await request(`/git/commits/${sha}`);
    const mergedTree=await request(`/git/trees/${sha}`);const testedTree=await request(`/git/trees/${env.headSha}`);
    loop.merge={sha,testedHead:env.headSha,baseSha:env.baseSha,parents:commit.parents.map((p:any)=>p.sha),treeMatches:sameTree(mergedTree,testedTree),mainSha:(await request('/branches/main')).commit.id,merged:merged.merged,issueClosed:(await request(`/issues/${env.issue}`)).state==='closed',browser:{success:false,checks:{},media:[],image:''},status:{state:'pending',creator:process.env.FORGEJO_USER!,sha}};await checkpoint();
    await browserStatus(pr,sha,'foundry/merged-ui','pending');
    try{loop.merge.browser=await verifyUI({...env,headSha:sha},pr.number,`merged-${sha.slice(0,8)}`);if((loop.merge.browser as any).error)throw new Error('Merged browser infrastructure failure');}
    catch(error){await browserStatus(pr,sha,'foundry/merged-ui','error');await checkpoint();throw error;}
    await browserStatus(pr,sha,'foundry/merged-ui',loop.merge.browser.success?'success':'failure');
    await publishMedia(pr,loop.merge.browser,'Merged UI',sha);
    const mergedStatuses=await request(`/commits/${sha}/status`);const status=mergedStatuses.statuses.find((s:any)=>s.context==='foundry/merged-ui');
    loop.merge.status={state:status.status??status.state,creator:status.creator.login,sha:mergedStatuses.sha};loop.merge.mainSha=(await request('/branches/main')).commit.id;
    await checkpoint();
    const manifest=await attachVerified(env.repo,pr.number,`${root}results/${env.id}/loop.json`,`loop-${env.id}.json`,'application/json',sha);
    await request(`/issues/${pr.number}/comments`,{body:`Merged tested head \`${env.headSha}\` as \`${sha}\`. Post-merge UI: **${loop.merge.browser.success?'passed':'failed'}**.\n\n[Complete attempts, repair chain, merge and media evidence](${manifest.url})`});
    break;
   }
   if(round===maxRepairs){await request(`/issues/${pr.number}/comments`,{body:`Repair limit reached (${maxRepairs}). PR remains unmerged; current checks/review did not pass.`});break;}
   const comment=await request(`/issues/${pr.number}/comments`,{body:`<!-- foundry-feedback:${env.id}:${env.headSha} -->\n${JSON.stringify(feedback)}`});
   const previous=env.headSha;
   const repairRun=await dispatch(env,'repair.yaml',{evaluation_id:env.id,issue:String(env.issue),pr:String(pr.number),head_sha:previous,feedback_id:String(comment.id)});await waitRun(env,repairRun);
   const repaired=await request(`/pulls/${pr.number}`);const commit=await request(`/git/commits/${repaired.head.sha}`);
   attempt.repair={runId:repairRun,previousSha:previous,headSha:repaired.head.sha,author:commit.author?.login,parentSha:commit.parents?.[0]?.sha};await checkpoint();
   if(repaired.head.sha===previous||attempt.repair.author!=='foundry-implementer'||attempt.repair.parentSha!==previous)throw new Error('Repair is not a new agent-authored commit on the tested head');
  }
  const last=loop.attempts.at(-1)!;
  return {report:finalReport,workflowCompleted:last.evidence.workflowsCompleted,reviewSha:last.evidence.reviewSha,reviewState:last.evidence.reviewState,attachmentVerified:last.evidence.reviewReportVerified,attachments:[...last.evidence.browser.media,...(loop.merge?.browser.media??[])].map(m=>m.url),implementation:last.evidence,loop} as Evidence;
 },
 async grade(e){if(!e.loop)throw new Error('Missing repair/merge evidence');return gradeLoop(e.loop);}
 };
}
