import {workflow} from './automation.js';
export const releaseInputs=['evaluation_id','base_sha','head_sha','issue','evidence_id','evidence_sha256','release_tag'];
export function reviewWorkflow(script:string,repo:string,kind:string){
 const base=workflow(`process.env.REVIEW_KIND=${JSON.stringify(kind)};\n${script}`,repo,releaseInputs);
 const inputs=releaseInputs.map(k=>`      ${k}:\n        required: true\n        type: string`).join('\n');
 return base.replace('  workflow_dispatch:',`  workflow_call:\n    inputs:\n${inputs}\n  workflow_dispatch:`);
}
export function prereleaseWorkflow(script:string,repo:string){
 const gate=workflow(script,repo,releaseInputs).replace('  automation:','  publish:\n    needs: [code, security, design]');
 const jobs=['code','security','design'].map(kind=>`  ${kind}:\n    uses: ./.forgejo/workflows/${kind}-review.yaml\n    secrets: inherit\n    with:\n${releaseInputs.map(k=>`      ${k}: \${{ inputs.${k} }}`).join('\n')}`).join('\n');
 return gate.replace('jobs:\n',`jobs:\n${jobs}\n`);
}
