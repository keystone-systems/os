import type {ExperimentConfig} from '@vercel/agent-eval';
import '../harness/forgejo-agent.js';
export default {agent:'forgejo-actions',model:'default',evals:['release-readiness-clean','release-readiness-blocked','release-readiness-security'],runs:1,earlyExit:false,validation:'none',timeout:900,onRunComplete:async ({runData})=>{try{runData.result.metadata=JSON.parse(runData.outputContent?.eval || '{}');}catch{}}} satisfies ExperimentConfig;
