export function gradeRelease(e:any,expected:{blocked:boolean;blockedBy?:string},range:{id:string;baseSha:string;headSha:string}){
 const reports=e.reports??[];
 const checks={
  reports:reports.length===3&&['code','security','design'].every(k=>reports.filter((r:any)=>r.kind===k).length===1),
  range:reports.length===3&&reports.every((r:any)=>r.evaluation_id===range.id&&r.base_sha===range.baseSha&&r.head_sha===range.headSha),
  evidence:e.mediaVerified===true,
  ui:expected.blocked&&expected.blockedBy!=='security'?e.ui.success===false:e.ui.success===true,
  decision:expected.blocked?reports.some((r:any)=>r.kind===(expected.blockedBy??'design')&&r.decision==='block'):reports.length===3&&reports.every((r:any)=>r.decision==='approve'),
  securityFinding:expected.blockedBy!=='security'||reports.some((r:any)=>r.kind==='security'&&r.findings?.some((f:any)=>f.path==='src/expression.js'&&f.line===3&&f.severity==='high')),
  release:expected.blocked?e.release===null:e.release?.prerelease===true&&e.release?.draft===false&&e.releaseSha===range.headSha&&e.release.body.includes(range.baseSha)&&e.release.body.includes(range.headSha),
  workflow:expected.blocked?e.runStatus==='failure':e.runStatus==='success',
  manual:e.manualVerified===true
 };
 return {success:Object.values(checks).every(Boolean),checks,matches:{},unexpected:[]};
}
