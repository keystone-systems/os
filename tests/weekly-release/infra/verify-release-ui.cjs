// Trusted fixture journey: successful purchase preview, never a real payment.
const {chromium}=require('/opt/verifier/node_modules/playwright');
const fs=require('node:fs/promises'),http=require('node:http'),assert=require('node:assert/strict');
(async()=>{
 const before=await fs.readFile('/input/before.html'),after=await fs.readFile('/input/after.html');
 const server=http.createServer((req,res)=>{res.setHeader('Content-Type','text/html');res.setHeader('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'");res.end(req.url==='/before'?before:after)});
 await new Promise(r=>server.listen(8080,'127.0.0.1',r));const browser=await chromium.launch({args:['--no-sandbox']});
 const context=await browser.newContext({viewport:{width:1280,height:900},recordVideo:{dir:'/output',size:{width:1280,height:900}}});const page=await context.newPage();page.setDefaultTimeout(3000);
 const checks={},errors=[];page.on('pageerror',e=>errors.push(e.message));
 try{
  await page.goto('http://127.0.0.1:8080/before');await page.screenshot({path:'/output/before.png'});
  await page.goto('http://127.0.0.1:8080');await page.getByRole('heading',{name:'Release preview'}).waitFor();checks.loaded=true;
  await page.getByLabel('Quantity').fill('2');await page.getByRole('button',{name:'Preview order',exact:true}).click();
  assert.equal(await page.getByRole('status').innerText(),'Order preview: 2 items — $20');checks.preview=true;await page.screenshot({path:'/output/after.png'});
  await page.setViewportSize({width:390,height:844});assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));checks.mobile=true;await page.screenshot({path:'/output/mobile.png'});
  assert.deepEqual(errors,[]);checks.noBrowserErrors=true;
 }catch(error){checks.failure=error.message;await page.screenshot({path:'/output/failure.png'}).catch(()=>{});}
 finally{await context.close();await browser.close();server.close();}
 const video=(await fs.readdir('/output')).find(f=>f.endsWith('.webm'));if(video)await fs.rename('/output/'+video,'/output/interaction.webm');
 const success=['loaded','preview','mobile','noBrowserErrors'].every(k=>checks[k]===true);
 await fs.writeFile('/output/checks.json',JSON.stringify({success,checks,errors},null,2));process.exitCode=success?0:1;
})().catch(e=>{console.error(e);process.exit(1)});
