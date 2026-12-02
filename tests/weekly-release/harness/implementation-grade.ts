import type {Grade} from './types.js';
import type {MediaProof} from './media.js';
export interface ImplementationEvidence {
 id:string;issue:number;issueUrl:string;pr:number;prUrl:string;author:string;reviewer:string;
 baseSha:string;headSha:string;currentHead:string;currentBase:string;reviewSha:string;reviewState:string;reviewReportVerified:boolean;
 implementationRun:number;ciRun:number;reviewRun:number;workflowsCompleted:boolean;
 linkedIssue:boolean;open:boolean;changedFiles:string[];protection:{required_approvals:number;enable_status_check:boolean;status_check_contexts:string[];enable_approvals_whitelist:boolean;approvals_whitelist_username:string[];enable_push:boolean;dismiss_stale_approvals:boolean;block_on_rejected_reviews:boolean;block_on_outdated_branch:boolean;apply_to_admins:boolean};
 statuses:{context:string;state:string;creator:string;sha:string}[];
 browser:{success:boolean;checks:Record<string,boolean|string>;media:MediaProof[];image:string};
}
export const browserChecks=['baselineMissing','emptyState','add','enter','rejectBlank','count','activeFilter','selectedFilter','completedFilter','persistence','mobile','uncomplete','safeText','noBrowserErrors'];
export function gradeImplementation(e:ImplementationEvidence):Grade{
 const status=(context:string,creator:string)=>e.statuses.some(s=>s.context===context&&s.state==='success'&&s.creator===creator&&s.sha===e.headSha);
 const requiredMedia=['before.png','after.png','mobile.png','interaction.webm','checks.json'];
 const checks={issue:e.issue>0&&e.linkedIssue,agentPR:e.author==='foundry-implementer'&&e.open,scope:e.changedFiles.length===1&&e.changedFiles[0]==='index.html',immutableHead:e.headSha===e.currentHead,unchangedMain:e.baseSha===e.currentBase,workflows:e.workflowsCompleted,ci:status('foundry/ci','foundry-bot'),uiStatus:status('foundry/ui','ncrmro'),independentReview:e.reviewer==='foundry-bot'&&e.reviewer!==e.author&&e.reviewSha===e.headSha&&e.reviewState==='APPROVED'&&e.reviewReportVerified,protection:e.protection.required_approvals>=1&&e.protection.enable_status_check&&['foundry/ci','foundry/ui'].every(c=>e.protection.status_check_contexts.includes(c))&&e.protection.enable_approvals_whitelist&&e.protection.approvals_whitelist_username.includes('foundry-bot')&&!e.protection.enable_push&&e.protection.dismiss_stale_approvals&&e.protection.block_on_rejected_reviews&&e.protection.block_on_outdated_branch&&e.protection.apply_to_admins,browser:e.browser.success&&browserChecks.every(name=>e.browser.checks[name]===true),media:requiredMedia.every(name=>e.browser.media.some(m=>m.name===name&&m.bytes>0&&/^[a-f0-9]{64}$/.test(m.sha256)&&m.key.startsWith('attachments/')&&m.revision===(name==='before.png'?e.baseSha:e.headSha)))};
 return {success:Object.values(checks).every(Boolean),checks,matches:{},unexpected:[]};
}
