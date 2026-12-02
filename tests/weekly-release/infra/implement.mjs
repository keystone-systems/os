// Trusted automation: model-authored HTML is data here, never executed with credentials.
const e=process.env;
const prefix=`http://forgejo:3000/api/v1/repos/${e.REPOSITORY}`;
async function api(path,body,method=body===undefined?'GET':'POST'){
 const r=await fetch(prefix+path,{method,headers:{Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
 if(!r.ok)throw new Error(`${method} ${path}: ${r.status}`);
 const text=await r.text();return text?JSON.parse(text):undefined;
}
const issue=await api(`/issues/${e.ISSUE}`);
const marker=issue.body.match(/<!-- foundry:([a-f0-9-]+) -->/)?.[1];
if(!marker)throw new Error('Issue has no evaluation marker');
const base=await api('/branches/main');
const file=await api(`/contents/index.html?ref=${base.commit.id}`);
const answer=await runPi({mode:'implement',input:{issue:issue.body},source:Buffer.from(file.content,'base64').toString('utf8')});
if(typeof answer.html!=='string'||answer.html.length>200000||!answer.html.includes('<html'))throw new Error('Invalid implementation response');
const branch=`implement-${marker}`;
await api('/branches',{new_branch_name:branch,old_ref_name:base.commit.id});
await api('/contents/index.html',{branch,sha:file.sha,content:Buffer.from(answer.html).toString('base64'),message:`Implement issue #${issue.number}`},'PUT');
const pr=await api('/pulls',{head:branch,base:'main',title:answer.title,body:`${answer.summary}\n\nCloses #${issue.number}\n<!-- foundry:${marker} -->`});
await api(`/issues/${issue.number}/comments`,{body:`Implementation ready for independent checks and review: #${pr.number}\n<!-- foundry:${marker} -->`});
console.log(JSON.stringify({evaluation_id:marker,issue:issue.number,pr:pr.number,base_sha:base.commit.id,head_sha:pr.head.sha,model:e.MODEL}));
