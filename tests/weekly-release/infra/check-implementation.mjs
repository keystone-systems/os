// Parse-only CI. Candidate JS is never executed in this credential-bearing job.
import {strict as assert} from 'node:assert';
const e=process.env;
const prefix=`http://forgejo:3000/api/v1/repos/${e.REPOSITORY}`;
const headers={Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'};
async function api(path,body){const r=await fetch(prefix+path,{method:body?'POST':'GET',headers,body:body?JSON.stringify(body):undefined});if(!r.ok)throw new Error(`HTTP ${r.status}`);return r.json();}
const status=state=>api(`/statuses/${e.HEAD_SHA}`,{state,context:'foundry/ci',description:'Trusted syntax and scope checks',target_url:`http://localhost:13000/${e.REPOSITORY}/pulls/${e.PR}`});
await status('pending');
const report={head_sha:e.HEAD_SHA,base_sha:e.BASE_SHA,success:false,error:null};
try{
 const pr=await api(`/pulls/${e.PR}`);assert.equal(pr.head.sha,e.HEAD_SHA);assert.equal(pr.base.sha,e.BASE_SHA);
 const files=await api(`/pulls/${e.PR}/files`);assert.deepEqual(files.map(f=>f.filename),['index.html']);
 const source=await api(`/contents/index.html?ref=${e.HEAD_SHA}`);const html=Buffer.from(source.content,'base64').toString('utf8');
 assert.match(html,/<html[\s>]/i);assert.match(html,/name=["']viewport["']/i);
 const scripts=[...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)];assert.ok(scripts.length>0,'Missing application JavaScript');
 for(const script of scripts)new Function(script[1]);
 assert.ok(!/<script[^>]+src\s*=/i.test(html),'External script is not allowed');
 report.success=true;
}catch(error){report.error=error.message;}
const form=new FormData();form.append('attachment',new Blob([JSON.stringify(report)],{type:'application/json'}),`ci-${e.HEAD_SHA}.json`);
const uploaded=await fetch(`${prefix}/issues/${e.PR}/assets`,{method:'POST',headers:{Authorization:headers.Authorization},body:form});
if(!uploaded.ok)throw new Error(`CI report upload failed: ${uploaded.status}`);
await status(report.success?'success':'failure');console.log(JSON.stringify(report));if(!report.success)process.exitCode=1;
