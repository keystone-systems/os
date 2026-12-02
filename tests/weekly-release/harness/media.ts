import {readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {S3Client,ListObjectsV2Command,GetObjectCommand} from '@aws-sdk/client-s3';
import {root,upload} from './environment.js';
export interface MediaProof {name:string;url:string;key:string;sha256:string;bytes:number;revision:string}
export async function attachVerified(repo:string,index:number,path:string,name:string,mime:string,revision:string):Promise<MediaProof>{
 const bytes=await readFile(path);const asset=await upload(repo,index,name,bytes,mime);
 const token=(await readFile(`${root}.local/token`,'utf8')).trim();
 const downloaded=await fetch(asset.browser_download_url,{headers:{Authorization:`token ${token}`},signal:AbortSignal.timeout(30000)});
 const hash=(data:Uint8Array)=>createHash('sha256').update(data).digest('hex');
 if(!downloaded.ok||hash(new Uint8Array(await downloaded.arrayBuffer()))!==hash(bytes))throw new Error('Native attachment content mismatch');
 const s3=new S3Client({region:'us-east-1',endpoint:`http://127.0.0.1:${process.env.RUSTFS_PORT||19000}`,forcePathStyle:true,credentials:{accessKeyId:process.env.RUSTFS_ACCESS_KEY!,secretAccessKey:process.env.RUSTFS_SECRET_KEY!}});
 try{let cursor:string|undefined;let key:string|undefined;
 do{const list=await s3.send(new ListObjectsV2Command({Bucket:'forgejo',Prefix:'attachments/',ContinuationToken:cursor}));key=list.Contents?.find(o=>o.Key?.includes(asset.uuid))?.Key;cursor=list.NextContinuationToken;}while(!key&&cursor);
 if(!key)throw new Error('Attachment missing from RustFS');const object=await s3.send(new GetObjectCommand({Bucket:'forgejo',Key:key}));if(hash(await object.Body!.transformToByteArray())!==hash(bytes))throw new Error('RustFS content mismatch');
 return {name,url:asset.browser_download_url,key,sha256:hash(bytes),bytes:bytes.length,revision};
 }finally{s3.destroy();}
}
