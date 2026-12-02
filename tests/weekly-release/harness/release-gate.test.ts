import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
const script=(await readFile(new URL('../infra/release-gate.mjs',import.meta.url),'utf8')).replace("import {createHash} from 'node:crypto';","const {createHash}=await import('node:crypto');");
const run=new (Object.getPrototypeOf(async function(){}).constructor)('process','fetch','console',script);
async function exercise(change:string){
 const evidence={success:true,base_sha:'base',head_sha:'head',media:[{name:'after.png',url:'image',sha256:'hash'},{name:'interaction.webm',url:'video',sha256:'hash'}]};
 const raw=JSON.stringify(evidence);const env={REPOSITORY:'org/repo',EVALUATION_ID:'eval',BASE_SHA:'base',HEAD_SHA:'head',ISSUE:'1',EVIDENCE_ID:'2',EVIDENCE_SHA256:createHash('sha256').update(raw).digest('hex'),RELEASE_TAG:'v2-rc.1'};
 const comments=['code','security','design'].map(kind=>({user:{login:'foundry-bot'},body:`<!-- readiness:eval:${kind} -->\n${JSON.stringify({kind,evaluation_id:'eval',base_sha:'base',head_sha:change==='stale'?'old':'head',decision:change==='blocked'?'block':'approve',evidence_id:'2'})}`}));
 if(change==='missing')comments.pop();if(change==='spoofed')comments[0].user.login='author';if(change==='hash')env.EVIDENCE_SHA256='bad';
 const published:any[]=[];
 const fetch=async(url:string,options:any={})=>{
  const body=options.body?JSON.parse(options.body):undefined;
  if(url.endsWith('/comments'))return new Response(JSON.stringify(body?{}:comments));
  if(url.endsWith('/assets'))return new Response(JSON.stringify([{id:2,uuid:'asset',browser_download_url:'http://forgejo:3000/attachments/asset'}]));
  if(url.endsWith('/attachments/asset'))return new Response(raw);
  if(url.includes('/tags/'))return new Response('',{status:change==='tag-exists'?200:404});
  if(url.endsWith('/releases')){published.push(body);return new Response(JSON.stringify({html_url:'release'}));}
  throw new Error(`Unexpected request ${url}`);
 };
 let error;try{await run({env},fetch,{log(){}});}catch(e){error=e;}
 return {published,error};
}
test('real release gate publishes the exact candidate only after all evidence passes',async()=>{
 const r=await exercise('clean');assert.equal(r.error,undefined);assert.equal(r.published.length,1);assert.equal(r.published[0].target_commitish,'head');assert.equal(r.published[0].prerelease,true);
});
test('real release gate refuses blocked, missing, spoofed, stale, corrupt or reused evidence',async()=>{
 for(const change of ['blocked','missing','spoofed','stale','hash','tag-exists']){const r=await exercise(change);assert.ok(r.error,change);assert.equal(r.published.length,0,change);}
});
