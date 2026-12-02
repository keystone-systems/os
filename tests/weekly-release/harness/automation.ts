import {piImage} from './pi-image.js';
import {readFile} from 'node:fs/promises';
import {readFileSync} from 'node:fs';
import {setTimeout as sleep} from 'node:timers/promises';
import {api,owner,root} from './environment.js';
import type {Environment} from './types.js';
export function workflow(script:string,repo:string,inputs:string[],mode:'issue'|'dispatch'='dispatch',actor:'reviewer'|'implementer'='reviewer'){
 script=readFileSync(`${root}infra/pi-agent.mjs`,'utf8')+'\n'+script;
 const event=mode==='issue'?"  issues:\n    types: [opened]":`  workflow_dispatch:\n    inputs:\n${inputs.map(k=>`      ${k}:\n        required: true\n        type: string`).join('\n')}`;
 return `name: Foundry automation ${repo}\non:\n${event}\njobs:\n  automation:\n    runs-on: foundry\n    container:\n      image: ${piImage}\n    steps:\n      - name: Run trusted automation\n        env:\n          REPOSITORY: ${owner}/${repo}\n${inputs.map(k=>`          ${k.toUpperCase()}: \${{ ${mode==='issue'?'github.event.issue.number':`inputs.${k}`} }}`).join('\n')}\n          FORGEJO_TOKEN: \${{ secrets.${mode==='issue'||actor==='implementer'?'IMPLEMENTER_TOKEN':'FOUNDRY_TOKEN'} }}\n          MODEL_API_KEY: \${{ secrets.MODEL_API_KEY }}\n          MODEL_BASE_URL: \${{ secrets.MODEL_BASE_URL }}\n          MODEL: \${{ secrets.MODEL }}\n        run: |\n          cd /opt/foundry\n          node --input-type=module <<'FOUNDRY_SCRIPT'\n${script.split('\n').map(l=>'          '+l).join('\n')}\n          FOUNDRY_SCRIPT\n`;
}
export async function dispatch(env:Environment,name:string,inputs:Record<string,string>){
 const run=await api(`/repos/${owner}/${env.repo}/actions/workflows/${name}/dispatches`,{ref:'main',return_run_info:true,inputs},'POST',env.signal);
 const id=run.run_id??run.id;if(!id)throw new Error('No workflow run ID');(env.runIds??=[]).push(id);return id as number;
}
export async function waitRun(env:Environment,id:number,allowFailure=false){
 for(;;){const run=await api(`/repos/${owner}/${env.repo}/actions/runs/${id}`,undefined,'GET',env.signal);
 if(['success','failure','cancelled','skipped'].includes(run.status)){if(run.status!=='success'&&!allowFailure)throw new Error(`Workflow ${id}: ${run.status}`);return run;}
 await sleep(1000,undefined,{signal:env.signal});}
}
export async function seedSecrets(env:Environment){
 const prefix=`/repos/${owner}/${env.repo}`;
 for(const name of ['foundry-bot','foundry-implementer'])await api(`${prefix}/collaborators/${name}`,{permission:'write'},'PUT',env.signal);
 const spark=process.env.FOUNDRY_PROVIDER==='spark';
 const secrets={FOUNDRY_TOKEN:(await readFile(`${root}.local/bot-token`,'utf8')).trim(),IMPLEMENTER_TOKEN:(await readFile(`${root}.local/implementer-token`,'utf8')).trim(),MODEL_API_KEY:spark?process.env.SPARK_API_KEY:process.env.OPENAI_API_KEY,MODEL_BASE_URL:spark?process.env.SPARK_BASE_URL:'https://api.openai.com/v1',MODEL:spark?process.env.SPARK_MODEL:process.env.OPENAI_MODEL};
 for(const [key,data]of Object.entries(secrets)){if(!data)throw new Error(`Missing ${key}`);await api(`${prefix}/actions/secrets/${key}`,{data},'PUT',env.signal);}
}
