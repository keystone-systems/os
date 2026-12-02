import type {ExperimentConfig} from '@vercel/agent-eval';
import '../harness/forgejo-agent.js';
export default {agent:'forgejo-actions',model:'default',evals:['issue-implementation','pr-review-defect','pr-review-clean','release-review-defect','release-review-clean'],runs:1,earlyExit:false,validation:'none',timeout:600,onRunComplete:async ({runData})=>{try{runData.result.metadata=JSON.parse(runData.outputContent?.eval || '{}');}catch{}}} satisfies ExperimentConfig;
