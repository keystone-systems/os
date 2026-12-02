import {test} from 'node:test';import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {gradeLoop,type LoopEvidence} from './loop-grade.js';
import {gradeImplementation,type ImplementationEvidence} from './implementation-grade.js';
const seed=JSON.parse(readFileSync(new URL('../docs/verification/issue-implementation-2026-11-27/paced-video-result.json',import.meta.url),'utf8')).metadata.evidence.implementation as ImplementationEvidence;
function passing():LoopEvidence{
 const e=structuredClone(seed);e.protection.block_on_outdated_branch=true;e.protection.apply_to_admins=true;
 const browser=structuredClone(e.browser);browser.media.forEach(m=>{if(m.name!=='before.png')m.revision='merge';});
 return {maxRepairs:3,attempts:[{round:0,evidence:e,grade:gradeImplementation(e),feedback:{}}],merge:{sha:'merge',testedHead:e.headSha,baseSha:e.baseSha,parents:[e.baseSha,e.headSha],treeMatches:true,mainSha:'merge',merged:true,issueClosed:true,browser,status:{state:'success',creator:'ncrmro',sha:'merge'}}};
}
test('requires exact approved parent and fresh merged UI evidence',()=>{
 assert.equal(gradeLoop(passing()).success,true);
 for(const property of ['treeMatches','merged','issueClosed'] as const){const l=passing();l.merge![property]=false;assert.equal(gradeLoop(l).success,false);}
 const l=passing();l.merge!.parents=['other'];assert.equal(gradeLoop(l).success,false);
 const m=passing();m.merge!.browser.media[0].revision=m.merge!.testedHead;assert.equal(gradeLoop(m).success,false);
});
test('failed check, rejected review, stale head and exhausted budget cannot authorize success',()=>{
 const variants=[(e:ImplementationEvidence)=>{e.statuses[0].state='failure';},(e:ImplementationEvidence)=>{e.reviewState='REQUEST_CHANGES';},(e:ImplementationEvidence)=>{e.currentHead='new';}];
 for(const mutate of variants){const l=passing();mutate(l.attempts[0].evidence);assert.equal(gradeLoop(l).checks.premerge,false);}
 const l=passing();l.merge=undefined;l.maxRepairs=0;l.attempts[0].evidence.browser.success=false;assert.equal(gradeLoop(l).success,false);
});
test('repairs must form a new agent-authored chain and preserve failed attempts',()=>{
 const l=passing();const final=l.attempts[0];const bad=structuredClone(final);bad.evidence.headSha='bad';bad.evidence.browser.success=false;bad.evidence.reviewState='REQUEST_CHANGES';bad.grade=gradeImplementation(bad.evidence);bad.repair={runId:42,previousSha:'bad',headSha:final.evidence.headSha,parentSha:'bad',author:'foundry-implementer'};l.attempts=[bad,{...final,round:1}];l.probe={sha:'bad',description:'Controlled test'};
 assert.equal(gradeLoop(l).success,true);
 bad.repair.author='ncrmro';assert.equal(gradeLoop(l).success,false);
});
test('post-merge failure never counts as successful completion',()=>{const l=passing();l.merge!.browser.success=false;l.merge!.status.state='failure';assert.equal(gradeLoop(l).success,false);});
import {sameTree} from './loop-grade.js';
test('tree comparison ignores ref-shaped facade SHA but rejects missing or changed entries',()=>{
 const t={truncated:false,total_count:1,tree:[{path:'index.html',mode:'100644',type:'blob',sha:'blob'}]};
 assert.equal(sameTree(t,structuredClone(t)),true);const changed=structuredClone(t);changed.tree[0].sha='other';assert.equal(sameTree(t,changed),false);assert.equal(sameTree({...t,truncated:true},t),false);assert.equal(sameTree({...t,total_count:2},t),false);
});
