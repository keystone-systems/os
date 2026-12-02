// Trusted test, mounted separately from candidate files; never copied to the repo.
const {chromium}=require('/opt/verifier/node_modules/playwright');
const fs=require('node:fs/promises');
const http=require('node:http');
const assert=require('node:assert/strict');
(async()=>{
 const before=await fs.readFile('/input/before.html');const after=await fs.readFile('/input/after.html');
 const server=http.createServer((req,res)=>{res.setHeader('Content-Type','text/html');res.setHeader('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'; frame-src 'none'");res.end(req.url==='/before'?before:after);});
 await new Promise(r=>server.listen(8080,'127.0.0.1',r));
 const browser=await chromium.launch({args:['--no-sandbox','--disable-dev-shm-usage']});
 const checks={};const errors=[];let context;
 try{
  context=await browser.newContext({viewport:{width:1280,height:900},recordVideo:{dir:'/output',size:{width:1280,height:900}}});
  const page=await context.newPage();page.setDefaultTimeout(10000);page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:8080/before');await page.screenshot({path:'/output/before.png'});
  await page.waitForTimeout(700);
  checks.baselineMissing=await page.getByRole('button',{name:'Add task',exact:true}).count()===0;
  await page.goto('http://127.0.0.1:8080/');
  assert.equal(await page.getByRole('checkbox').count(),0);assert.match(await page.locator('body').innerText(),/empty|no tasks|add.*task/i);checks.emptyState=true;await page.waitForTimeout(700);
  const input=page.getByRole('textbox',{name:'New task',exact:true});const add=page.getByRole('button',{name:'Add task',exact:true});
  await input.fill('Write release notes');await add.click();
  await page.getByRole('checkbox',{name:'Write release notes',exact:true}).waitFor();
  assert.equal(await input.inputValue(),'');checks.add=true;await page.waitForTimeout(700);
  await input.fill('Review the launch checklist');await input.press('Enter');
  assert.equal(await page.getByRole('checkbox').count(),2);checks.enter=true;await page.waitForTimeout(700);
  await input.fill('   ');if(await add.isEnabled())await add.click();else await input.press('Enter');assert.equal(await page.getByRole('checkbox').count(),2);checks.rejectBlank=true;
  await page.getByRole('checkbox',{name:'Write release notes',exact:true}).check();
  assert.match(await page.locator('body').innerText(),/1\s+task\s+remaining/i);checks.count=true;await page.waitForTimeout(700);
  await page.getByRole('button',{name:'Active',exact:true}).click();
  const style=button=>button.evaluate(el=>{const s=getComputedStyle(el);return [s.backgroundColor,s.color,s.borderColor,s.fontWeight].join('|')});
  assert.notEqual(await style(page.getByRole('button',{name:'Active',exact:true})),await style(page.getByRole('button',{name:'All',exact:true})));checks.selectedFilter=true;
  assert.equal(await page.getByRole('checkbox').count(),1);await page.getByRole('checkbox',{name:'Review the launch checklist',exact:true}).waitFor();checks.activeFilter=true;await page.waitForTimeout(700);
  await page.getByRole('button',{name:'Completed',exact:true}).click();
  assert.equal(await page.getByRole('checkbox').count(),1);assert.equal(await page.getByRole('checkbox',{name:'Write release notes',exact:true}).isChecked(),true);checks.completedFilter=true;await page.waitForTimeout(700);
  await page.getByRole('button',{name:'All',exact:true}).click();await page.reload();
  await page.getByRole('button',{name:'All',exact:true}).click();assert.equal(await page.getByRole('checkbox').count(),2);assert.equal(await page.getByRole('checkbox',{name:'Write release notes',exact:true}).isChecked(),true);checks.persistence=true;await page.waitForTimeout(700);
  await page.screenshot({path:'/output/after.png'});
  await page.setViewportSize({width:390,height:844});assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));await page.screenshot({path:'/output/mobile.png'});checks.mobile=true;await page.waitForTimeout(700);
  await page.getByRole('checkbox',{name:'Write release notes',exact:true}).uncheck();assert.match(await page.locator('body').innerText(),/2\s+tasks\s+remaining/i);checks.uncomplete=true;await page.waitForTimeout(700);
  const hostile='<img src=x onerror="window.injected=true">';await input.fill(hostile);await add.click();
  await page.getByRole('checkbox',{name:hostile,exact:true}).waitFor();assert.equal(await page.evaluate(()=>window.injected),undefined);assert.equal(await page.locator('img').count(),0);checks.safeText=true;await page.waitForTimeout(700);
  assert.deepEqual(errors,[]);checks.noBrowserErrors=true;
 }catch(error){checks.failure=error.message;try{await context.pages()[0].screenshot({path:'/output/failure.png'});}catch{}}
 finally{await context?.close();await browser.close();server.close();}
 const videos=(await fs.readdir('/output')).filter(x=>x.endsWith('.webm'));if(videos.length===1)await fs.rename('/output/'+videos[0],'/output/interaction.webm');
 const success=Object.keys(checks).length===14&&Object.values(checks).every(x=>x===true);
 await fs.writeFile('/output/checks.json',JSON.stringify({success,checks,errors},null,2));process.exitCode=success?0:1;
})().catch(async e=>{await fs.writeFile('/output/checks.json',JSON.stringify({success:false,error:e.message}));process.exit(1);});
