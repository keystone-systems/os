import {readFile,writeFile} from 'node:fs/promises';
const dir=process.argv[2];if(!dir)throw new Error('Pass a results/comparisons directory');
const data=JSON.parse(await readFile(`${dir}/comparison.json`,'utf8'));
const f=(n:number|null|undefined)=>n==null?'—':`${n.toFixed(1)} s`;
const stages=['implement.yaml','check.yaml','review.yaml','repair.yaml'];
let text='# Spark versus OpenAI: full repair and merge loop\n\n'+data.method+' Wall time excludes shared-stack provisioning. Model generation, transport and API operations are included in workflow execution time. Provider order was Spark then OpenAI; external service load is uncontrolled.\n\n';
text+='| Measure | '+data.results.map((r:any)=>r.provider).join(' | ')+' |\n|---|'+data.results.map(()=>'---').join('|')+'|\n';
for(const [label,get] of [
 ['Model',(r:any)=>r.model],['Eval result',(r:any)=>r.result?.status??'no result'],['Full eval time',(r:any)=>f(r.evalSeconds)],['CLI wall time',(r:any)=>f(r.wallSeconds)],['Repair commits',(r:any)=>String(r.loop?.attempts.filter((a:any)=>a.repair).length??0)],['Merged',(r:any)=>r.prs.some((p:any)=>p.merged)?'yes':'no'],['Post-merge UI',(r:any)=>r.loop?.merge?.browser?.success?'14 checks passed':'not verified'],
 ...stages.map(stage=>[`${stage} execution total`,(r:any)=>f(r.workflows.filter((w:any)=>w.workflow===stage).reduce((n:number,w:any)=>n+(w.executionSeconds??0),0))]),
 ['Workflow queue total',(r:any)=>f(r.workflows.reduce((n:number,w:any)=>n+(w.queueSeconds??0),0))],
] as [string,(r:any)=>string][]){text+=`| ${label} | ${data.results.map(get).join(' | ')} |\n`;}
for(const r of data.results){
 text+=`\n## ${r.provider}: ${r.model}\n\n`;
 text+=r.prs.map((p:any)=>`[PR #${p.number}](${p.url}) — ${p.merged?'merged':'unmerged'}, head \`${p.headSha}\`${p.mergeSha?`, merge \`${p.mergeSha}\``:''}.`).join('\n')+'\n';
 if(r.result?.metadata?.error)text+=`\nRun error: ${r.result.metadata.error}\n`;
 if(!r.loop?.attempts?.length)text+='\nNo completed verification rounds were recorded.\n';
 for(const a of r.loop?.attempts??[]){
  text+=`\n- Round ${a.round}: head \`${a.evidence.headSha}\`; CI ${a.feedback.ci.success?'passed':'failed'}, UI ${a.evidence.browser.success?'passed':'failed'}, review **${a.evidence.reviewState}**, gates ${a.grade.success?'passed':'failed'}.`;
  if(a.evidence.browser.checks.failure)text+=` Browser diagnostic: ${JSON.stringify(a.evidence.browser.checks.failure)}.`;
  if(a.feedback.review.findings.length)text+=` Review findings: ${a.feedback.review.findings.map((x:any)=>`${x.path}:${x.line} ${x.description}`).join('; ')}.`;
  if(a.repair)text+=` Repaired by ${a.repair.author} in \`${a.repair.headSha}\`.`;
 }
 text+='\n\n### UI evidence\n\n';
 const groups=[...(r.loop?.attempts??[]).map((a:any)=>({name:`Round ${a.round}`,media:a.evidence.browser.media})),...(r.loop?.merge?[{name:'Merged revision',media:r.loop.merge.browser.media}]:[])];
 for(const g of groups)text+=`- ${g.name}: ${g.media.map((m:any)=>`[${m.name}](${m.url})`).join(' · ')||'none'}\n`;
 if(!groups.length)text+='No UI evidence was produced before this run stopped.\n';
 text+='\n### Workflow timing\n\n| Workflow | Result | Queue | Execution | Model response | Tokens (prompt / completion) |\n|---|---|---:|---:|---:|---|\n';
 for(const w of [...r.workflows].sort((a:any,b:any)=>a.id-b.id))text+=`| [${w.workflow} #${w.id}](${w.url}) | ${w.status} | ${f(w.queueSeconds)} | ${f(w.executionSeconds)} | ${(w.modelCalls??[]).map((m:any)=>f(m.elapsedSeconds)).join(', ')||'—'} | ${(w.modelCalls??[]).map((m:any)=>`${m.usage?.prompt_tokens??'?'} / ${m.usage?.completion_tokens??'?'}`).join(', ')||'—'} |\n`;
 for(const w of [...r.workflows].sort((a:any,b:any)=>a.id-b.id))for(const p of w.piSessions??[])text+=`\nPi ${p.mode} #${w.id}: ${f(p.elapsedSeconds)}, ${p.turns} turns, ${p.toolCalls} tool calls (${p.toolNames?.join(', ')}), completed ${p.success}, tokens input/output ${p.usage?.input}/${p.usage?.output}.\n`;
 for(const w of r.workflows)if(w.failureSignals?.length)text+=`\nWorkflow ${w.id} failure signals: ${w.failureSignals.join(', ')}.\n`;
}
text+='\nBoth trials use the same controlled regression probe. Initial failures caused by that probe are expected and must not be attributed to the implementation model. Subsequent failures and unrepaired review findings are retained. This single paired run cannot establish general provider reliability or speed.\n';
await writeFile(`${dir}/README.md`,text);console.log(`${dir}/README.md`);
