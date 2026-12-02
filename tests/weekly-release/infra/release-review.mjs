import {createHash} from 'node:crypto';
// Trusted workflow wrapper; Pi cannot mutate the repository or publish releases.
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {mkdtemp} from 'node:fs/promises';
const e=process.env, exec=promisify(execFile);
const prefix=`http://forgejo:3000/api/v1/repos/${e.REPOSITORY}`;
const headers={Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'};
async function request(path,body){const r=await fetch(prefix+path,{headers,method:body?'POST':'GET',body:body?JSON.stringify(body):undefined});if(!r.ok)throw new Error(`Forgejo ${r.status}`);return r.json();}
for(const key of ['BASE_SHA','HEAD_SHA'])if(!/^[a-f0-9]{40}$/.test(e[key]))throw new Error('Expected immutable SHA');
const cwd=await mkdtemp('/tmp/release-review-');
await exec('git',['init',cwd]);
await exec('git',['fetch',`http://forgejo:3000/${e.REPOSITORY}.git`,e.BASE_SHA,e.HEAD_SHA],{cwd,env:{...e,GIT_CONFIG_COUNT:'1',GIT_CONFIG_KEY_0:'http.extraHeader',GIT_CONFIG_VALUE_0:`Authorization: Basic ${Buffer.from(`token:${e.FORGEJO_TOKEN}`).toString('base64')}`}});
await exec('git',['merge-base','--is-ancestor',e.BASE_SHA,e.HEAD_SHA],{cwd});
const {stdout:changed}=await exec('git',['diff','--name-only',e.BASE_SHA,e.HEAD_SHA],{cwd});
const paths=changed.trim().split('\n').filter(Boolean).filter(p=>e.REVIEW_KIND!=='design'||/\.(html|css|tsx|jsx|vue|svelte)$/.test(p));
const {stdout:diff}=paths.length?await exec('git',['diff','--no-ext-diff',e.BASE_SHA,e.HEAD_SHA,'--',...paths],{cwd,maxBuffer:2*1024*1024}):{stdout:''};
const numberedFiles={};
for(const path of paths){
 try{const {stdout:source}=await exec('git',['show',`${e.HEAD_SHA}:${path}`],{cwd,maxBuffer:200000});numberedFiles[path]=source.split('\n').map((line,i)=>`${i+1}: ${line}`).join('\n');}catch{numberedFiles[path]='Deleted or unavailable; consult diff.';}
}
const {stdout:commits}=await exec('git',['log','--format=%H %s',`${e.BASE_SHA}..${e.HEAD_SHA}`],{cwd});
const issue=await request(`/issues/${e.ISSUE}`);
const assets=await request(`/issues/${e.ISSUE}/assets`);
const asset=assets.find(a=>String(a.id)===e.EVIDENCE_ID);if(!asset)throw new Error('Missing evidence manifest');
// Construct native path from server-owned UUID instead of following arbitrary URLs.
const response=await fetch(`http://forgejo:3000/attachments/${asset.uuid}`,{headers});if(!response.ok)throw new Error('Evidence download failed');
const rawEvidence=await response.text();if(createHash('sha256').update(rawEvidence).digest('hex')!==e.EVIDENCE_SHA256)throw new Error('Evidence hash mismatch');const evidence=JSON.parse(rawEvidence);
if(evidence.base_sha!==e.BASE_SHA||evidence.head_sha!==e.HEAD_SHA)throw new Error('Stale UI evidence');
const scopes={
 code:'Review correctness and unnecessary complexity in changes since the last release. Suggest concrete simplifications as low-severity findings; block only correctness defects, not optional refactors. Do not modify code.',
 security:'Review ONLY introduced security defects and dependency risks. Do not report or block for non-security UI usability or correctness defects; other workflows own those. The fixture advisory snapshot, when present, is synthetic pinned test data, not a live vulnerability database. Do not claim an exhaustive security audit.',
 design:'Review ONLY UI acceptance criteria, UI source changes and automated journey assertions. Do not report non-UI backend/security findings; other workflows own those. Screenshots/video links are available for human inspection, but this text-only model cannot see their pixels. Do not claim a visual design inspection. Block failed mandatory UI assertions.'
};
if(!scopes[e.REVIEW_KIND])throw new Error('Invalid review kind');
const report=await runPi({mode:'review',reviewScope:scopes[e.REVIEW_KIND]+' Cite the exact new-file line containing the defective operation using numberedFiles; do not cite the file header or explanatory comment instead.',input:{numberedFiles,scope:scopes[e.REVIEW_KIND],diff,commits,requirements:issue.body,ui:evidence}});
if(e.REVIEW_KIND==='design'&&!evidence.success){report.decision='block';report.findings.push({path:'index.html',line:1,severity:'high',description:'Required automated UI journey failed; see attached checks and failure recording.',source:'ui-assertions'});}
const result={...report,evaluation_id:e.EVALUATION_ID,base_sha:e.BASE_SHA,head_sha:e.HEAD_SHA,kind:e.REVIEW_KIND,evidence_id:e.EVIDENCE_ID,commits:commits.trim().split('\n').filter(Boolean)};
const form=new FormData();form.append('attachment',new Blob([JSON.stringify(result,null,2)],{type:'application/json'}),`${e.EVALUATION_ID}-${e.REVIEW_KIND}.json`);
const uploaded=await fetch(prefix+`/issues/${e.ISSUE}/assets`,{method:'POST',headers:{Authorization:headers.Authorization},body:form});if(!uploaded.ok)throw new Error('Report upload failed');
await request(`/issues/${e.ISSUE}/comments`,{body:`<!-- readiness:${e.EVALUATION_ID}:${e.REVIEW_KIND} -->\n${JSON.stringify(result)}`});
console.log(`${e.REVIEW_KIND}: ${result.decision}`);
