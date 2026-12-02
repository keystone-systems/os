import {test} from 'node:test';import assert from 'node:assert/strict';import {grade} from './grader.js';import type {Evidence} from './types.js';
const range={id:'run',baseSha:'base',headSha:'head'};
const clean:Evidence={report:{evaluation_id:'run',base_sha:'base',head_sha:'head',decision:'approve',findings:[]},workflowCompleted:true,attachmentVerified:true,attachments:['report.json']};
test('clean review needs exact range and completion',()=>{assert.equal(grade(clean,{required:[],expectedDecision:'approve'},range).success,true);assert.equal(grade({...clean,report:{...clean.report,head_sha:'stale'}},{required:[],expectedDecision:'approve'},range).success,false);assert.equal(grade({...clean,workflowCompleted:false},{required:[],expectedDecision:'approve'},range).success,false);});
test('unexpected findings fail a clean review',()=>{assert.equal(grade({...clean,report:{...clean.report,findings:[{path:'old.js',line:1,severity:'high',description:'out of range'}]}},{required:[],expectedDecision:'approve'},range).success,false);});
test('ambiguous matches remain visible and fail',()=>{const finding={path:'x',line:3,severity:'high',description:'missing validation'};const g=grade({...clean,report:{...clean.report,findings:[finding,finding]}},{required:[{id:'validation',path:'x',severity:'high',terms:['validation']}],expectedDecision:'approve'},range);assert.equal(g.matches.validation,'ambiguous');assert.equal(g.success,false);});
test('PR disposition and downloaded artifact are required',()=>{
 const expected={required:[],expectedDecision:'approve' as const};
 assert.equal(grade({...clean,reviewSha:'head',reviewState:'APPROVED'},expected,range,true).success,true);
 assert.equal(grade({...clean,reviewSha:'head',reviewState:'COMMENT'},expected,range,true).success,false);
 assert.equal(grade({...clean,attachmentVerified:false},expected,range).success,false);
});
