import {spawn} from 'node:child_process';
import {provision,compose,root} from '../harness/environment.js';
// One shared lifecycle per batch; adapters only own scenario repositories.
try{
 await provision(AbortSignal.timeout(300000));
 const child=spawn(`${root}node_modules/.bin/agent-eval`,[process.env.FOUNDRY_EXPERIMENT||'forgejo',...process.argv.slice(2)],{cwd:root,stdio:'inherit',env:process.env});
 process.exitCode=await new Promise<number>(resolve=>child.once('exit',code=>resolve(code??1)));
}finally{if(process.env.FOUNDRY_STOP_AFTER_EVAL==='1')await compose(['--profile','runner','down']);}
