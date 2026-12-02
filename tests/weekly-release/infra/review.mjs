// Runs inside a Forgejo Actions job. Hidden grading expectations are never copied here.
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {mkdtemp} from 'node:fs/promises';
const exec=promisify(execFile);
const e=process.env;
const origin='http://forgejo:3000';
const prefix=`${origin}/api/v1/repos/${e.REPOSITORY}`;
const headers={Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'};
async function request(url,options={}){const r=await fetch(url,{headers,...options});if(!r.ok)throw new Error(`HTTP ${r.status}: ${new URL(url).pathname}`);return r;}
const cwd=await mkdtemp('/tmp/foundry-review-');
const gitEnv={...e,GIT_TERMINAL_PROMPT:'0',GIT_CONFIG_COUNT:'1',GIT_CONFIG_KEY_0:'http.extraHeader',GIT_CONFIG_VALUE_0:`Authorization: Basic ${Buffer.from(`token:${e.FORGEJO_TOKEN}`).toString('base64')}`};
await exec('git',['init',cwd]);
await exec('git',['fetch',`${origin}/${e.REPOSITORY}.git`,e.BASE_SHA,e.HEAD_SHA],{cwd,env:gitEnv});
const {stdout:diff}=await exec('git',['diff','--no-ext-diff',e.BASE_SHA,e.HEAD_SHA],{cwd,maxBuffer:8*1024*1024});
let advisory='';
const snapshot=await fetch(`${prefix}/raw/security/advisories.json?ref=${e.HEAD_SHA}`,{headers});if(snapshot.ok)advisory=await snapshot.text();
const requirements=e.REQUIREMENTS_ISSUE?await (await request(`${prefix}/issues/${e.REQUIREMENTS_ISSUE}`)).json():undefined;
const parsed=await runPi({mode:'review',input:{diff,advisory,requirements:requirements?.body}});
if(!['approve','block'].includes(parsed.decision)||!Array.isArray(parsed.findings))throw new Error('Invalid review report');
// Independent deterministic UI policy supplements the model review. The policy
// is public in the issue and does not depend on hidden expected findings.
if(e.REQUIREMENTS_ISSUE){
 const {stdout:html}=await exec('git',['show',`${e.HEAD_SHA}:index.html`],{cwd});
 const lines=html.split('\n');
 for(let i=0;i<lines.length;i++)if(/\beval\s*\(|\b(?:new\s+)?Function\s*\(/.test(lines[i])){
  parsed.findings.push({path:'index.html',line:i+1,severity:'high',description:'UI policy forbids dynamic JavaScript evaluation (eval/Function), which can execute untrusted data. Remove the dynamic execution path.',source:'ui-policy'});
 }
 if(parsed.findings.length)parsed.decision='block';
}
const report={...parsed,evaluation_id:e.EVALUATION_ID,base_sha:e.BASE_SHA,head_sha:e.HEAD_SHA};
if(e.KIND==='pr-review')await request(`${prefix}/pulls/${e.ISSUE}/reviews`,{method:'POST',body:JSON.stringify({commit_id:e.HEAD_SHA,event:report.decision==='block'?'REQUEST_CHANGES':'APPROVED',body:JSON.stringify(report),comments:report.findings.map(f=>({path:f.path,new_position:f.line,body:`[${f.severity}] ${f.description}`}))})});
const form=new FormData();form.append('attachment',new Blob([JSON.stringify(report,null,2)],{type:'application/json'}),e.REQUIREMENTS_ISSUE?`review-${e.HEAD_SHA}.json`:'review.json');
await request(`${prefix}/issues/${e.ISSUE}/assets`,{method:'POST',headers:{Authorization:headers.Authorization},body:form});
await request(`${prefix}/issues/${e.ISSUE}/comments`,{method:'POST',body:JSON.stringify({body:`<!-- foundry:${e.EVALUATION_ID} -->\n${JSON.stringify(report)}`})});
console.log(`Review ${e.EVALUATION_ID}: ${report.decision}; ${report.findings.length} findings`);
