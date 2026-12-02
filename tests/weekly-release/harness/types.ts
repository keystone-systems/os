import type {LoopEvidence} from './loop-grade.js';
import type {ImplementationEvidence} from './implementation-grade.js';
export interface Finding { path:string; line:number; severity:string; description:string; package?:string; advisory?:string }
export interface Report { evaluation_id:string; base_sha:string; head_sha:string; decision:'approve'|'block'; findings:Finding[] }
export interface Evidence { releaseReadiness?:any; loop?:LoopEvidence; implementation?:ImplementationEvidence; report:Report; workflowCompleted:boolean; reviewSha?:string; reviewState?:string; attachmentVerified?:boolean; attachments:string[] }
export interface Expected { required:{id:string;path:string;line?:number;severity:string;terms:string[];package?:string;advisory?:string}[]; expectedDecision:'approve'|'block' }
export interface Grade { success:boolean; checks:Record<string,boolean>; matches:Record<string,string>; unexpected:Finding[] }
export interface Environment { id:string; repo:string; baseSha:string; headSha:string; issue:number; kind:'pr-review'|'release-review'|'issue-implementation'; runId?:number; runIds?:number[]; signal:AbortSignal }
export interface Scenario { seed(env:Environment):Promise<void>; trigger(env:Environment):Promise<void>; observe(env:Environment,signal:AbortSignal):Promise<Evidence>; grade(evidence:Evidence):Promise<Grade> }
