import {test} from 'node:test';
import assert from 'node:assert/strict';
import {gradeRelease} from './release-grade.js';
const range={id:'eval',baseSha:'base',headSha:'head'};
function evidence(){return {reports:['code','security','design'].map(kind=>({kind,evaluation_id:'eval',base_sha:'base',head_sha:'head',decision:'approve'})),mediaVerified:true,manualVerified:true,ui:{success:true},release:{prerelease:true,draft:false,body:'base..head'},releaseSha:'head',runStatus:'success'};}
test('release requires exact reviewed revision, all reviews, UI evidence and manual workflows',()=>{
 assert.equal(gradeRelease(evidence(),{blocked:false},range).success,true);
 for(const change of [{releaseSha:'stale'},{reports:evidence().reports.slice(1)},{mediaVerified:false},{manualVerified:false},{ui:{success:false}},{runStatus:'failure'},{release:null}])assert.equal(gradeRelease({...evidence(),...change},{blocked:false},range).success,false);
});
test('blocked UI must stop publication and retain explicit design rejection',()=>{
 const e={...evidence(),ui:{success:false},release:null,runStatus:'failure'};e.reports[2].decision='block';
 assert.equal(gradeRelease(e,{blocked:true},range).success,true);
 assert.equal(gradeRelease({...e,release:{prerelease:true}},{blocked:true},range).success,false);
 assert.equal(gradeRelease({...e,reports:[]},{blocked:true},range).success,false);
});
test('security fixture requires the dangerous operation at the correct location',()=>{
 const e={...evidence(),release:null,runStatus:'failure'};
 e.reports[1]={...e.reports[1],decision:'block',findings:[{path:'src/expression.js',line:3,severity:'high'}]} as any;
 assert.equal(gradeRelease(e,{blocked:true,blockedBy:'security'},range).success,true);
 (e.reports[1] as any).findings[0].line=1;
 assert.equal(gradeRelease(e,{blocked:true,blockedBy:'security'},range).success,false);
});
