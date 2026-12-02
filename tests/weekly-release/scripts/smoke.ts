import { chromium } from 'playwright';
import { readFile,mkdir,writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { S3Client,ListObjectsV2Command,GetObjectCommand } from '@aws-sdk/client-s3';
import {api,owner,baseUrl,root,upload} from '../harness/environment.js';
const repo=`media-smoke-${Date.now()}`;
await api(`/orgs/${owner}/repos`,{name:repo,private:true,auto_init:true});
const issue=await api(`/repos/${owner}/${repo}/issues`,{title:'UI evidence attachment smoke test',body:'Before: waiting for UI evidence.'});
const dir=`${root}.local/media/${repo}`;await mkdir(dir,{recursive:true});
const browser=await chromium.launch({executablePath:process.env.CHROME_PATH||'/etc/profiles/per-user/ncrmro/bin/google-chrome-stable',headless:true});
let videoPath:string;
try{
 const context=await browser.newContext({viewport:{width:1280,height:900},recordVideo:{dir}});
 const page=await context.newPage();await page.goto(`${baseUrl}/user/login`);
 await page.locator('input[name="user_name"]').fill(process.env.FORGEJO_USER!);
 await page.locator('input[name="password"]').fill(process.env.FORGEJO_PASSWORD!);
 await Promise.all([page.waitForURL(url=>!url.pathname.endsWith('/login')),page.locator('button.ui.primary.button').click()]);
 await page.goto(`${baseUrl}/${owner}/${repo}/issues/${issue.number}`);
 await page.screenshot({path:`${dir}/before.png`,fullPage:true});
 await api(`/repos/${owner}/${repo}/issues/${issue.number}/comments`,{body:'After: a visible UI change, captured with screenshot and video. This is a storage smoke test, not an implementation-agent result.'});
 await page.reload();await page.locator('p').filter({hasText:'After: a visible UI change'}).waitFor();
 await page.screenshot({path:`${dir}/after.png`,fullPage:true});
 const video=page.video()!;await context.close();videoPath=await video.path();
}finally{await browser.close();}
const s3=new S3Client({region:'us-east-1',endpoint:`http://127.0.0.1:${process.env.RUSTFS_PORT||19000}`,forcePathStyle:true,credentials:{accessKeyId:process.env.RUSTFS_ACCESS_KEY!,secretAccessKey:process.env.RUSTFS_SECRET_KEY!}});
const token=(await readFile(`${root}.local/token`,'utf8')).trim();
const proof=[];
for(const [name,path,mime] of [['before.png',`${dir}/before.png`,'image/png'],['after.png',`${dir}/after.png`,'image/png'],['ui-change.webm',videoPath!,'video/webm']]){
 const bytes=await readFile(path);const attachment=await upload(repo,issue.number,name,bytes,mime);
 const r=await fetch(attachment.browser_download_url,{headers:{Authorization:`token ${token}`}});if(!r.ok)throw new Error('Native attachment download failed');
 const hash=(b:Uint8Array)=>createHash('sha256').update(b).digest('hex');
 if(hash(new Uint8Array(await r.arrayBuffer()))!==hash(bytes))throw new Error('Native download bytes differ');
 let cursor:string|undefined;let key:string|undefined;
 do{const list=await s3.send(new ListObjectsV2Command({Bucket:'forgejo',Prefix:'attachments/',ContinuationToken:cursor}));key=list.Contents?.find(o=>o.Key?.includes(attachment.uuid))?.Key;cursor=list.NextContinuationToken;}while(!key&&cursor);
 if(!key)throw new Error('Attachment not found in RustFS');
 const obj=await s3.send(new GetObjectCommand({Bucket:'forgejo',Key:key}));if(hash(await obj.Body!.transformToByteArray())!==hash(bytes))throw new Error('RustFS bytes differ');
 proof.push({name,url:attachment.browser_download_url,key,sha256:hash(bytes),bytes:bytes.length});
}
await api(`/repos/${owner}/${repo}/issues/${issue.number}/comments`,{body:proof.map(p=>p.name.endsWith('.png')?`![${p.name}](${p.url})`:`[UI change video](${p.url})`).join('\n\n')});
await mkdir(`${root}results`,{recursive:true});await writeFile(`${root}results/media-smoke.json`,JSON.stringify({issue:`${baseUrl}/${owner}/${repo}/issues/${issue.number}`,proof},null,2));
console.log(JSON.stringify({issue:`${baseUrl}/${owner}/${repo}/issues/${issue.number}`,proof},null,2));
