import {test} from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'node:http';
// @ts-expect-error trusted workflow module is JavaScript
import {runPi} from '../infra/pi-agent.mjs';
async function fixture(replies:any[],run:(env:any,requests:any[])=>Promise<void>){
 const requests:any[]=[];
 const server=createServer(async(req,res)=>{
  let body='';for await(const chunk of req)body+=chunk;
  requests.push(JSON.parse(body));
  assert.equal(req.headers.authorization,'Bearer test-key');
  const next=replies.shift()??{text:'Done'};
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  const delta=next.tool?{role:'assistant',tool_calls:[{index:0,id:`call_${requests.length}`,type:'function',function:{name:next.tool,arguments:JSON.stringify(next.args??{})}}]}:{role:'assistant',content:next.text};
  res.end(`data: ${JSON.stringify({id:'chat-test',object:'chat.completion.chunk',created:0,model:'fixture',choices:[{index:0,delta,finish_reason:null}]})}\n\ndata: ${JSON.stringify({id:'chat-test',object:'chat.completion.chunk',created:0,model:'fixture',choices:[{index:0,delta:{},finish_reason:next.tool?'tool_calls':'stop'}],usage:{prompt_tokens:10,completion_tokens:5,total_tokens:15}})}\n\ndata: [DONE]\n\n`);
 });
 await new Promise<void>(resolve=>server.listen(0,'127.0.0.1',resolve));
 try{await run({MODEL:'fixture',MODEL_API_KEY:'test-key',MODEL_BASE_URL:`http://127.0.0.1:${(server.address() as any).port}/v1`},requests);}finally{await new Promise<void>(resolve=>server.close(()=>resolve()));}
}
test('Pi executes read/write/submit tools without exposing filesystem, shell or credentials',async()=>{
 await fixture([{tool:'read_candidate'},{tool:'write_candidate',args:{html:'<html>new</html>'}},{tool:'submit_implementation',args:{title:'Feature',summary:'Implemented'}},{text:'Done'}],async(env,requests)=>{
  const result=await runPi({mode:'implement',input:{issue:'Feature'},source:'<html>old</html>',env});
  assert.equal(result.html,'<html>new</html>');assert.equal(requests.length,4);
  assert.deepEqual(requests[0].tools.map((t:any)=>t.function.name).sort(),['read_candidate','read_context','submit_implementation','write_candidate']);
  assert.ok(requests[1].messages.some((m:any)=>m.role==='tool'&&m.content.includes('<html>old</html>')));
  assert.ok(!JSON.stringify(requests).includes('test-key'));
 });
});
test('Pi review exposes no write tools and returns structured findings',async()=>{
 await fixture([{tool:'read_context'},{tool:'submit_review',args:{decision:'block',findings:[{path:'index.html',line:2,severity:'high',description:'Unsafe eval'}]}},{text:'Done'}],async(env,requests)=>{
  const result=await runPi({mode:'review',input:{diff:'+eval(data)'},env});assert.equal(result.findings[0].line,2);
  assert.deepEqual(requests[0].tools.map((t:any)=>t.function.name).sort(),['read_context','submit_review']);
 });
});
test('Pi cannot submit an implementation without writing a candidate',async()=>{
 await fixture([{tool:'submit_implementation',args:{title:'No change',summary:'No change'}},{text:'Done'}],async(env)=>{
  await assert.rejects(runPi({mode:'repair',input:{},source:'<html>old</html>',env}),/without submission/);
 });
});
test('Pi prose-only answers fail rather than being mistaken for completed operations',async()=>{
 await fixture([{text:'{"decision":"approve","findings":[]}'}],async(env)=>{await assert.rejects(runPi({mode:'review',input:{},env}),/without submission/);});
});
test('Pi sessions stop at the turn budget instead of looping indefinitely',async()=>{
 await fixture(Array.from({length:20},()=>({tool:'read_context'})),async(env,requests)=>{
  await assert.rejects(runPi({mode:'review',input:{},env}),/without submission|aborted/);
  assert.equal(requests.length,12);
 });
});
