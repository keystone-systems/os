import {gradeImplementation,browserChecks,type ImplementationEvidence} from './implementation-grade.js';
import type {Grade} from './types.js';
export interface Attempt {round:number;evidence:ImplementationEvidence;grade:Grade;feedback:unknown;repair?:{runId:number;previousSha:string;headSha:string;author:string;parentSha:string}}
export interface MergeEvidence {sha:string;testedHead:string;baseSha:string;parents:string[];treeMatches:boolean;mainSha:string;merged:boolean;issueClosed:boolean;browser:ImplementationEvidence['browser'];status:{state:string;creator:string;sha:string}}
export interface LoopEvidence {maxRepairs:number;probe?:{sha:string;description:string};attempts:Attempt[];merge?:MergeEvidence}
export function gradeLoop(loop:LoopEvidence):Grade{
 const last=loop.attempts.at(-1);const merge=loop.merge;
 const repairs=loop.attempts.filter(a=>a.repair);
 const checks:Record<string,boolean>={
  attempts:loop.attempts.length>0&&loop.attempts.length<=loop.maxRepairs+1,
  premerge:!!last&&gradeImplementation(last.evidence).success,
  repairChain:loop.attempts.every((a,i)=>i===loop.attempts.length-1?!a.repair:!gradeImplementation(a.evidence).success&&!!a.repair&&a.repair.author==='foundry-implementer'&&a.repair.previousSha===a.evidence.headSha&&a.repair.parentSha===a.evidence.headSha&&a.repair.headSha===loop.attempts[i+1].evidence.headSha&&a.repair.headSha!==a.evidence.headSha),
  probeExercised:!loop.probe||(repairs.length>0&&loop.attempts[0].evidence.headSha===loop.probe.sha&&!loop.attempts[0].evidence.browser.success&&loop.attempts[0].evidence.reviewState==='REQUEST_CHANGES'),
  merged:!!merge?.merged,
  reviewedHeadMerged:!!merge&&!!last&&merge.testedHead===last.evidence.headSha&&merge.baseSha===last.evidence.baseSha&&merge.parents.includes(merge.testedHead)&&merge.parents.includes(merge.baseSha)&&merge.treeMatches,
  main:!!merge&&merge.mainSha===merge.sha,
  issueClosed:!!merge?.issueClosed,
  mergedUI:!!merge?.browser.success&&browserChecks.every(k=>merge?.browser.checks[k]===true),
  mergedStatus:!!merge&&merge.status.state==='success'&&merge.status.creator==='ncrmro'&&merge.status.sha===merge.sha,
  mergedMedia:!!merge&&['before.png','after.png','mobile.png','interaction.webm','checks.json'].every(name=>merge.browser.media.some(m=>m.name===name&&m.bytes>0&&m.key.startsWith('attachments/')&&/^[a-f0-9]{64}$/.test(m.sha256)&&m.revision===(name==='before.png'?merge.baseSha:merge.sha))),
 };
 return {success:Object.values(checks).every(Boolean),checks,matches:{},unexpected:[]};
}

export function sameTree(a:{truncated:boolean;total_count:number;tree:{path:string;mode:string;type:string;sha:string}[]},b:typeof a){
 const entries=(t:typeof a)=>t.tree.map(({path,mode,type,sha})=>({path,mode,type,sha})).sort((x,y)=>x.path.localeCompare(y.path));
 return !a.truncated&&!b.truncated&&a.total_count===a.tree.length&&b.total_count===b.tree.length&&JSON.stringify(entries(a))===JSON.stringify(entries(b));
}
