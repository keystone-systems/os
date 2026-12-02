import type { Evidence, Expected, Grade } from './types.js';
export function grade(e:Evidence,expected:Expected,range:{id:string;baseSha:string;headSha:string},pr=false):Grade {
 const used=new Set<number>(); const matches:Record<string,string>={};
 for(const want of expected.required){
  const indexes=e.report.findings.flatMap((f,i)=> f.path===want.path && (!want.line||f.line===want.line) && f.severity===want.severity && (!want.package||f.package===want.package) && (!want.advisory||f.advisory===want.advisory) && want.terms.every(t=>f.description.toLowerCase().includes(t.toLowerCase()))?[i]:[]);
  matches[want.id]=indexes.length===1?'matched':indexes.length?'ambiguous':'missing';
  if(indexes.length===1)used.add(indexes[0]);
 }
 const unexpected=e.report.findings.filter((_,i)=>!used.has(i));
 const checks={workflow:e.workflowCompleted,id:e.report.evaluation_id===range.id,base:e.report.base_sha===range.baseSha,head:e.report.head_sha===range.headSha,decision:e.report.decision===expected.expectedDecision,review:!pr||(e.reviewSha===range.headSha && e.reviewState===(expected.expectedDecision==='block'?'REQUEST_CHANGES':'APPROVED')),required:Object.values(matches).every(x=>x==='matched'),noUnexpected:unexpected.length===0,artifact:e.attachments.length>0 && e.attachmentVerified===true};
 return {success:Object.values(checks).every(Boolean),checks,matches,unexpected};
}
