(() => {
 'use strict';
 // Scoped by the authenticated server response, never by a client-supplied user ID.
 window.BridgeImageCache=function(scope){
  if(!/^[a-f0-9]{64}$/.test(scope||'')||!window.caches)return null;
  const maxBytes=128*1024*1024,maxCount=160,ttl=7*86400000;
  let writes=Promise.resolve();
  const opened=caches.open('bridge-images-v1-'+scope).catch(()=>null);
  async function prune(cache){
   const keys=await cache.keys();let bytes=0,count=0;
   for(const key of keys.reverse()){
    const response=await cache.match(key);if(!response)continue;
    const size=Number(response.headers.get('X-Image-Bytes'))||0,stamp=Number(response.headers.get('X-Image-Cached'))||0;
    if(Date.now()-stamp>ttl||count>=maxCount||bytes+size>maxBytes){await cache.delete(key);continue;}
    bytes+=size;count++;
   }
  }
  return {async get(url,download){
   const key=new URL(url,location.origin);
   if(key.origin!==location.origin||!/^\/media\/\d+$/.test(key.pathname))throw new Error('Invalid image address.');
   const cache=await opened;
   if(cache)try{
    const hit=await cache.match(key.href);
    if(hit&&Date.now()-Number(hit.headers.get('X-Image-Cached'))<ttl)return await hit.blob();
    if(hit)await cache.delete(key.href);
   }catch{}
   const blob=await download();
   if(cache&&blob.size<=maxBytes){
    writes=writes.then(async()=>{
     try{await cache.put(key.href,new Response(blob,{headers:{'Content-Type':blob.type||'application/octet-stream','X-Image-Cached':String(Date.now()),'X-Image-Bytes':String(blob.size)}}));await prune(cache);}catch{/* Storage denied/full: retain the normal network path. */}
    });await writes;
   }
   return blob;
  }};
 };
})();
