// A fresh Pi session repairs the existing branch using published diagnostics.
// Candidate HTML remains data; this job never executes it with credentials.
const e=process.env;
const prefix=`http://forgejo:3000/api/v1/repos/${e.REPOSITORY}`;
async function api(path,body,method=body===undefined?'GET':'POST'){
 const r=await fetch(prefix+path,{method,headers:{Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
 if(!r.ok)throw new Error(`${method} ${path}: ${r.status}`);const text=await r.text();return text?JSON.parse(text):undefined;
}
const pr=await api(`/pulls/${e.PR}`);
if(pr.state!=='open'||pr.merged||pr.head.sha!==e.HEAD_SHA)throw new Error('Repair head is stale or PR is closed');
const issue=await api(`/issues/${e.ISSUE}`);
const comment=await api(`/issues/comments/${e.FEEDBACK_ID}`);
const marker=`<!-- foundry-feedback:${e.EVALUATION_ID}:${e.HEAD_SHA} -->\n`;
if(!comment.body.startsWith(marker))throw new Error('Feedback does not identify this revision');
const feedback=JSON.parse(comment.body.slice(marker.length));
const file=await api(`/contents/index.html?ref=${e.HEAD_SHA}`);
const answer=await runPi({mode:'repair',input:{issue:issue.body,feedback},source:Buffer.from(file.content,'base64').toString('utf8')});
if(typeof answer.html!=='string'||answer.html.length>200000||!answer.html.includes('<html'))throw new Error('Invalid repair response');
if((await api(`/pulls/${e.PR}`)).head.sha!==e.HEAD_SHA)throw new Error('Head changed while model was repairing');
await api('/contents/index.html',{branch:pr.head.ref,sha:file.sha,content:Buffer.from(answer.html).toString('base64'),message:`Repair issue #${e.ISSUE}: checks and review feedback`},'PUT');
const updated=await api(`/pulls/${e.PR}`);
if(updated.head.sha===e.HEAD_SHA)throw new Error('Repair produced no new revision');
await api(`/issues/${e.PR}/comments`,{body:`Repair of \`${e.HEAD_SHA}\` committed as \`${updated.head.sha}\`.\n\n${answer.summary}\n\nFresh checks and independent review are required.`});
console.log(JSON.stringify({evaluation_id:e.EVALUATION_ID,previous_sha:e.HEAD_SHA,head_sha:updated.head.sha,pr:Number(e.PR)}));
