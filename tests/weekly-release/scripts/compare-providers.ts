import {spawn,execFileSync,execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {createWriteStream} from 'node:fs';
import {mkdir,readdir,readFile,writeFile,stat} from 'node:fs/promises';
import {api,root,owner,baseUrl,provision} from '../harness/environment.js';
const timeoutSeconds=Number(process.env.FOUNDRY_EVAL_TIMEOUT_SECONDS||900);
const timestamp=new Date().toISOString().replaceAll(':','-');
const destination=`${root}results/comparisons/${timestamp}`;
await mkdir(destination,{recursive:true});await mkdir(`${root}.local`,{recursive:true});
await provision(AbortSignal.timeout(300000));
const seconds=(a:string,b:string)=>{if(!a||!b||a.startsWith('0001')||b.startsWith('0001'))return null;const n=(Date.parse(b)-Date.parse(a))/1000;return Number.isFinite(n)&&n>=0?n:null;};
async function files(dir:string):Promise<string[]>{const items=await readdir(dir,{withFileTypes:true}).catch(()=>[]);return (await Promise.all(items.map(i=>i.isDirectory()?files(`${dir}/${i.name}`):Promise.resolve([`${dir}/${i.name}`])))).flat();}
const results:any[]=[];
const source=execFileSync('git',['rev-parse','HEAD'],{cwd:root,encoding:'utf8'}).trim();
for(const provider of ['spark','openai']){
 const experiment=`implementation-${provider}`;
 const model=process.env[provider==='spark'?'SPARK_MODEL':'OPENAI_MODEL'];
 const started=new Date().toISOString();
 await writeFile(`${destination}/progress.json`,JSON.stringify({provider,model,started,completed:results.map(r=>r.provider)},null,2));
 console.log(`Starting ${provider} (${model}); ${started}`);
 const log=createWriteStream(`${root}.local/comparison-${provider}-${timestamp}.log`);
 const child=spawn(`${root}node_modules/.bin/agent-eval`,[experiment,'--force'],{cwd:root,env:{...process.env,FOUNDRY_PROVIDER:provider},stdio:['ignore','pipe','pipe']});
 child.stdout.pipe(log,{end:false});child.stderr.pipe(log,{end:false});
 const exitCode=await new Promise<number>(resolve=>child.once('close',code=>resolve(code??1)));log.end();
 const finished=new Date().toISOString();
 const candidates=(await files(`${root}results/${experiment}`)).filter(f=>f.endsWith('/issue-implementation/run-1/result.json'));
 const ordered=await Promise.all(candidates.map(async path=>({path,mtime:(await stat(path)).mtimeMs})));
 const latest=ordered.sort((a,b)=>b.mtime-a.mtime)[0];
 const result=latest?JSON.parse(await readFile(latest.path,'utf8')):undefined;
 const id=result?.metadata?.evaluationId;
 const loop=id?JSON.parse(await readFile(`${root}results/${id}/loop.json`,'utf8').catch(()=>'null')):undefined;
 const repo=id?`eval-${id}`:undefined;
 let workflows:any[]=[];let prs:any[]=[];
 if(repo){
  const list=await api(`/repos/${owner}/${repo}/actions/runs?limit=100`);
  workflows=list.workflow_runs.map((r:any)=>({id:r.id,workflow:r.workflow_id,event:r.event,status:r.status,created:r.created,started:r.started,stopped:r.stopped,queueSeconds:seconds(r.created,r.started),executionSeconds:seconds(r.started,r.stopped),url:r.html_url}));
  const token=(await readFile(`${root}.local/token`,'utf8')).trim();
  for(const w of workflows){
   try{
    const response=await fetch(`${baseUrl}/api/v1/repos/${owner}/${repo}/actions/runs/${w.id}/logs`,{headers:{Authorization:`token ${token}`},signal:AbortSignal.timeout(30000)});
    if(!response.ok)throw new Error(`Log HTTP ${response.status}`);
    const zip=`${root}.local/comparison-job-${w.id}-${timestamp}.zip`;await writeFile(zip,Buffer.from(await response.arrayBuffer()));
    const {stdout}=await promisify(execFile)('unzip',['-p',zip],{maxBuffer:8*1024*1024});
    w.modelCalls=stdout.split('\n').flatMap(line=>{const at=line.indexOf('{"kind":"model-timing"');if(at<0)return [];try{const t=JSON.parse(line.slice(at));return [{model:t.model,elapsedSeconds:t.elapsed_ms/1000,finishReason:t.finish_reason,usage:t.usage}];}catch{return [];}});
    w.piSessions=stdout.split('\n').flatMap(line=>{const at=line.indexOf('{"kind":"pi-session"');if(at<0)return [];try{const t=JSON.parse(line.slice(at));return [{mode:t.mode,model:t.model,elapsedSeconds:t.elapsed_ms/1000,turns:t.turns,toolCalls:t.toolCalls,toolNames:t.toolNames,success:t.success,submitted:t.submitted,expired:t.expired,usage:t.usage}];}catch{return [];}});
    w.failureSignals=['UND_ERR_HEADERS_TIMEOUT','Model request deadline exceeded','Invalid implementation response','Invalid repair response','SyntaxError','Model HTTP 429','Model HTTP 500','Model HTTP 502','fetch failed',"exitcode '137'",'no such container','Pi session deadline exceeded','Pi session ended without submission','Pi session error','Pi session aborted'].filter(signal=>stdout.includes(signal));
   }catch(error){w.logExtractionError=error instanceof Error?error.message:String(error);}
  }
  prs=(await api(`/repos/${owner}/${repo}/pulls?state=all`)).map((p:any)=>({number:p.number,url:p.html_url,state:p.state,merged:p.merged,mergeSha:p.merge_commit_sha,headSha:p.head.sha}));
 }
 const record={agentHarness:'pi',provider,model,sourceCommit:source,started,finished,wallSeconds:seconds(started,finished),evalSeconds:result?.duration,exitCode,evaluationId:id,result,loop,workflows,prs,repository:repo?`${baseUrl}/${owner}/${repo}`:undefined};
 results.push(record);await writeFile(`${destination}/${provider}.json`,JSON.stringify(record,null,2));
 console.log(JSON.stringify({provider,exitCode,wallSeconds:record.wallSeconds,evalSeconds:record.evalSeconds,status:result?.status,attempts:loop?.attempts.length,merged:loop?.merge?.merged,error:result?.metadata?.error}));
}
await writeFile(`${destination}/comparison.json`,JSON.stringify({timestamp,sourceCommit:source,method:'Pi SDK agent sessions; one sequential trial per provider; identical controlled-regression fixture, 3 repairs, 900s timeout. Workflow times include API, model and artifact operations, not isolated inference.',results},null,2));
console.log(`Comparison saved: ${destination}`);
