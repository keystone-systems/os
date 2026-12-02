import { compose, provision, baseUrl, owner } from '../harness/environment.js';
if(process.argv[2]==='down')await compose(['--profile','runner','down']);
else {await provision(AbortSignal.timeout(300_000)); console.log(`Ready: ${baseUrl}; organization ${owner}`);}
