import {createHash} from 'node:crypto';
// Gate consumes all three reviews and trusted UI evidence before publishing a prerelease.
const e=process.env,prefix=`http://forgejo:3000/api/v1/repos/${e.REPOSITORY}`;
const headers={Authorization:`token ${e.FORGEJO_TOKEN}`,'Content-Type':'application/json'};
async function api(path,body){const r=await fetch(prefix+path,{headers,method:body?'POST':'GET',body:body?JSON.stringify(body):undefined});if(!r.ok)throw new Error(`Forgejo ${r.status}`);return r.json();}
const comments=await api(`/issues/${e.ISSUE}/comments`);
const reports=['code','security','design'].map(kind=>{
 const matches=comments.filter(c=>c.user.login==='foundry-bot'&&c.body.startsWith(`<!-- readiness:${e.EVALUATION_ID}:${kind} -->\n`));
 if(matches.length!==1)throw new Error('Missing or ambiguous review');
 const r=JSON.parse(matches[0].body.split('\n').slice(1).join('\n'));
 if(r.kind!==kind||r.evaluation_id!==e.EVALUATION_ID||r.base_sha!==e.BASE_SHA||r.head_sha!==e.HEAD_SHA||r.evidence_id!==e.EVIDENCE_ID)throw new Error('Review identity mismatch');return r;
});
const assets=await api(`/issues/${e.ISSUE}/assets`);const asset=assets.find(a=>String(a.id)===e.EVIDENCE_ID);if(!asset)throw new Error('Missing UI evidence');
const response=await fetch(`http://forgejo:3000/attachments/${asset.uuid}`,{headers});if(!response.ok)throw new Error('Evidence unavailable');const rawEvidence=await response.text();if(createHash('sha256').update(rawEvidence).digest('hex')!==e.EVIDENCE_SHA256)throw new Error('Evidence hash mismatch');const evidence=JSON.parse(rawEvidence);
const allowed=reports.every(r=>r.decision==='approve')&&evidence.success===true&&evidence.head_sha===e.HEAD_SHA&&evidence.base_sha===e.BASE_SHA&&evidence.media.some(m=>m.name.endsWith('.png'))&&evidence.media.some(m=>m.name.endsWith('.webm'));
const body=`Pre-release review ${e.EVALUATION_ID}\nRange: ${e.BASE_SHA}..${e.HEAD_SHA}\n\n${reports.map(r=>`${r.kind}: ${r.decision}`).join('\n')}\n\nUI evidence: ${asset.browser_download_url}\n${evidence.media.map(m=>`[${m.name}](${m.url}) SHA-256: ${m.sha256}`).join('\n')}`;
if(!allowed){await api(`/issues/${e.ISSUE}/comments`,{body:`Release blocked.\n${body}`});throw new Error('Release gate blocked');}
// No moving branch target: the release tag is created at the reviewed commit.
const existing=await fetch(prefix+`/tags/${encodeURIComponent(e.RELEASE_TAG)}`,{headers});if(existing.status!==404)throw new Error('Release tag already exists or cannot be checked');
const release=await api('/releases',{tag_name:e.RELEASE_TAG,target_commitish:e.HEAD_SHA,name:e.RELEASE_TAG,body,draft:false,prerelease:true});
await api(`/issues/${e.ISSUE}/comments`,{body:`Published prerelease: ${release.html_url}\n${body}`});
console.log(`Published ${e.RELEASE_TAG}`);
