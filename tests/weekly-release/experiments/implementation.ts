import config from './forgejo.js';
const timeout=Number(process.env.FOUNDRY_EVAL_TIMEOUT_SECONDS||900);
if(!Number.isInteger(timeout)||timeout<60||timeout>7200)throw new Error('FOUNDRY_EVAL_TIMEOUT_SECONDS must be an integer from 60 to 7200');
export default {...config,evals:['issue-implementation'],timeout};
