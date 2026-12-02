import {agent} from '../harness/forgejo-agent.js';
import {root} from '../harness/environment.js';
const result=await agent.run(`${root}evals/${process.argv[2]||'pr-review-clean'}`,{prompt:'',timeout:900000,apiKey:process.env.OPENAI_API_KEY!});
console.log(JSON.stringify({...result,generatedFiles:undefined},null,2));process.exitCode=result.success?0:1;
