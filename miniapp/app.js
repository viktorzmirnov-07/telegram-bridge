(() => {
 'use strict';
 const $=id=>document.getElementById(id),tg=window.Telegram?.WebApp;
 let state=null,catalog={models:[]},session='',sending=false,polling=false,activeTab='chat',gallery=[],galleryLimit=30,viewer=[],viewerIndex=0,viewerVersion=0,pendingSend=null;
 let suspended=false,viewerTrigger=null,resumeTimer,diskImages=null;
 let runtime=null,runtimePolling=false;
 const mediaCache=new Map(),pendingMedia=new Map(),turnNodes=new Map();
 const stages={queued:'Queued',thinking:'Thinking about your scene',answer:'Preparing reply',submitting:'Starting generation',watching:'Generating your image',delivering:'Sending original to Telegram',done:'Bridge',stopped:'Stopped',stopping:'Stopping',failed:'Request failed',uncertain:'Submission could not be confirmed'};
 const pending=t=>['queued','thinking','answer','submitting','watching','delivering','stopping'].includes(t.stage);
 const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
 function icon(name){const nodes=window.bridgeIconNodes?.[name]||window.bridgeIconNodes?.['image'];return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${(nodes||[]).map(([tag,attrs])=>`<${tag} ${Object.entries(attrs).map(([k,v])=>`${k}="${escape(v)}"`).join(' ')}></${tag}>`).join('')}</svg>`;}
 document.querySelectorAll('[data-icon]').forEach(node=>node.innerHTML=icon(node.dataset.icon));
 function notice(text=''){$('notice').textContent=text;$('notice').classList.toggle('hidden',!text);}
 function renderRuntime(){
  if(!runtime||!state)return;
  const labels={ready:'ComfyUI ready',starting:'Starting ComfyUI…',stopped:'ComfyUI stopped · auto-start on',failed:'ComfyUI startup failed',unavailable:'Bridge unavailable'};
  const subtitle=$('subtitle');subtitle.textContent=labels[runtime.state]||'Checking ComfyUI…';subtitle.title=runtime.message||'';subtitle.dataset.serviceState=runtime.state;
  const jobs=state.turns.filter(pending);
  if(jobs.length&&runtime.state==='starting')$('queueStatus').textContent='Starting ComfyUI · Your request is saved';
  else if(jobs.length&&runtime.state==='failed')$('queueStatus').textContent='ComfyUI startup failed · Retrying shortly';
 }
 async function refreshRuntime(){
  if(runtimePolling||document.hidden||suspended||!session)return;runtimePolling=true;
  try{runtime=await api('runtime');}catch{runtime={state:'unavailable',message:'Cannot reach Bridge. Your saved requests are safe.'};}
  finally{runtimePolling=false;renderRuntime();}
 }
 async function timedFetch(url,options={}){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),30000);try{return await fetch(url,{...options,signal:controller.signal});}finally{clearTimeout(timer);}}
 async function api(name,data){
  const response=await timedFetch('/api/'+name,{method:data===undefined?'GET':'POST',headers:{'Content-Type':'application/json','X-Mini-App':'1',...(session?{Authorization:'Bearer '+session}:{})},credentials:'same-origin',...(data===undefined?{}:{body:JSON.stringify(data)})});
  const body=await response.json();if(!response.ok){const error=new Error(body.error||'Request failed.');error.status=response.status;throw error;}return body;
 }
 async function media(url){
  if(mediaCache.has(url))return mediaCache.get(url);
  if(pendingMedia.has(url))return pendingMedia.get(url);
  const task=(async()=>{const download=async()=>{const response=await timedFetch(url,{headers:{Authorization:'Bearer '+session},credentials:'same-origin'});if(!response.ok)throw new Error('Image is unavailable.');return response.blob();};const blob=diskImages?await diskImages.get(url,download):await download();const value=URL.createObjectURL(blob);mediaCache.set(url,value);return value;})();
  pendingMedia.set(url,task);try{return await task;}finally{pendingMedia.delete(url);}
 }
 function hydrateImages(root){root.querySelectorAll('img[data-media]').forEach(img=>{if(img.dataset.loading)return;img.dataset.loading='1';media(img.dataset.media).then(url=>{if(img.isConnected)img.src=url;}).catch(()=>{img.alt='Image unavailable';delete img.dataset.loading;});});}
 const observer='IntersectionObserver' in window?new IntersectionObserver(entries=>entries.forEach(e=>{if(e.isIntersecting){hydrateImages(e.target);observer.unobserve(e.target);}}),{rootMargin:'300px'}):null;
 function observeImages(root){root.querySelectorAll('.result-image,.gallery-image').forEach(button=>observer?observer.observe(button):hydrateImages(button));}
 function render(){
  if(!state)return;
  $('roleToggle').classList.toggle('hidden',!state.canSwitchRole);
  $('roleToggle').setAttribute('aria-checked',String(state.owner));$('roleLabel').textContent=state.owner?'Admin':'User';
  $('subtitle').textContent=state.mode==='discuss'?'Develop your idea before generating':state.mode==='prompt'?'Straight from prompt to image':'Create, refine, repeat';
  $('modeButton').textContent={auto:'Auto generate',discuss:'Discussion',prompt:'Prompt only'}[state.mode];
  const model=catalog.models.find(m=>m.id===state.promptModel);
  $('modelLabel').textContent=model?.label.replace(' Heretic','').replace(' · ',' ')||state.promptModel;
  $('modelButton').title=model?.label||state.promptModel;
  $('reasoningButton').setAttribute('aria-pressed',String(state.reasoning));$('reasoningButton').disabled=!model?.reasoningAvailable;
  $('reasoningButton').title=model?.reasoningAvailable?'Reasoning '+(state.reasoning?'on':'off'):'Reasoning unavailable for this text model';
  document.querySelectorAll('.owner-only').forEach(el=>el.classList.toggle('hidden',!state.owner));
  document.querySelectorAll('.model-only').forEach(el=>el.classList.toggle('hidden',!state.canChooseModel));
  document.querySelector('.settings-tools').classList.toggle('hidden',!state.owner&&!state.canChooseModel);
  $('loraCount').textContent=Object.keys(state.loras||{}).length||'';
  const jobs=state.turns.filter(pending);$('queueStatus').textContent=jobs.length?`${jobs.length} request${jobs.length===1?'':'s'} saved · You can close the app`:'Saved on your server';
  renderRuntime();
  $('stop').classList.toggle('hidden',!jobs.length);$('stop').disabled=jobs.some(t=>t.stage==='stopping');
  $('generate').classList.toggle('hidden',state.mode==='prompt');$('generate').disabled=!state.currentPrompt||!!jobs.length||sending||!!$('message').value.trim();
  const list=$('messages'),atBottom=list.scrollHeight-list.scrollTop-list.clientHeight<100;
  if(!state.turns.length){turnNodes.clear();if(!list.querySelector('.empty'))list.innerHTML=`<div class="empty"><span class="eyebrow">Your personal image studio</span><h1>What do you<br>want to create?</h1><p>Start with an idea. Refine it together, then bring it to life.</p><div class="suggestions"><button data-suggestion="A quiet cafe on a rainy evening, warm window light, candid street photograph.">Rainy evening</button><button data-suggestion="An adult woman with wavy brown hair, a relaxed expression, photographed beside a large window in soft daylight.">Window-light portrait</button><button data-suggestion="A blue ceramic teapot on a rustic wooden table, morning light and gentle shadows.">Still life</button></div></div>`;return;}
  list.querySelector('.empty')?.remove();const ids=new Set(state.turns.map(t=>t.id));
  for(const [id,node] of turnNodes)if(!ids.has(id)){node.remove();turnNodes.delete(id);}
  for(const turn of state.turns){
   let node=turnNodes.get(turn.id);if(!node){node=document.createElement('article');node.className='turn';turnNodes.set(turn.id,node);list.append(node);}
   const signature=JSON.stringify(turn);if(node.dataset.signature===signature)continue;
   const opened=node.querySelector('details')?.open;node.dataset.signature=signature;
   node.innerHTML=`<div class="user-message">${escape(turn.message)}</div><div class="turn-status ${pending(turn)?'busy':''} ${['failed','uncertain'].includes(turn.stage)?'error':''}">${escape(stages[turn.stage]||turn.stage)}</div><div class="assistant-message">${escape(turn.reply)}</div>${turn.image?`<button class="result-image" data-view="${turn.id}" aria-label="Open generated image"><img data-media="${escape(turn.image+(turn.image.includes('?')?'&':'?')+'thumbnail=1')}" alt="Generated image"></button>`:''}${turn.prompt?`<details class="prompt-details" ${opened?'open':''}><summary>Prompt used</summary><p>${escape(turn.prompt)}</p></details>`:''}${turn.stage==='failed'?'<button class="text-button" data-retry="1">Retry request</button>':''}`;
   observeImages(node);
  }
  if(atBottom)list.scrollTop=list.scrollHeight;
 }
 async function refresh(){if(polling||document.hidden||suspended)return;polling=true;try{state=await api('state');render();notice();}catch(error){notice(error.status===401?'Session expired. Close and reopen the app in Telegram.':'Reconnecting… Your saved requests continue on the server.');}finally{polling=false;}}
 async function change(data){try{state=await api('settings',data);render();notice();return true;}catch(error){const errorNode=$('sheetContent').querySelector('.sheet-error');if(errorNode)errorNode.textContent=error.message;else notice(error.message);return false;}}
 async function send(generate=false){
  if(sending||!state)return;const text=generate?'':$('message').value.trim();if(!text&&!generate)return;
  const data={thread:state.thread,message:text,generateNow:generate};
  if(!pendingSend||JSON.stringify(pendingSend.data)!==JSON.stringify(data))pendingSend={data,key:crypto.randomUUID()};
  sending=true;$('send').disabled=true;render();
  try{await api('send',{...data,requestKey:pendingSend.key});pendingSend=null;if(!generate)$('message').value='';tg?.HapticFeedback?.impactOccurred('light');await refresh();$('messages').scrollTop=$('messages').scrollHeight;}
  catch(error){notice(error.message||'Connection lost. Tap Send to retry safely.');}
  finally{sending=false;$('send').disabled=false;render();}
 }
 function openSheet(title,content){$('sheetTitle').textContent=title;$('sheetContent').innerHTML=content+'<p class="sheet-error" role="status"></p>';$('settingsSheet').showModal();syncBack();}
 $('roleToggle').onclick=async()=>{
  if(!state?.canSwitchRole)return;const button=$('roleToggle');button.disabled=true;
  try{state=await api('role',{admin:!state.owner});catalog={models:[]};$('settingsSheet').close();render();
   try{catalog=await api('catalog');}catch{notice('Mode saved. Model controls will be available when Bridge reconnects.');}
   render();
  }catch(error){notice(error.message);}finally{button.disabled=false;}
 };
 $('closeSheet').onclick=()=>$('settingsSheet').close();
 $('modeButton').onclick=()=>{openSheet('How would you like to create?',[
  ['auto','Auto generate','Send feedback → revise the prompt → generate an image.'],['discuss','Discussion','Talk through the idea. Generate only when you are ready.'],['prompt','Prompt only','Generate directly from your exact words.']
 ].map(([id,label,help])=>`<button class="option ${state.mode===id?'selected':''}" data-mode="${id}"><span><strong>${label}</strong><small>${help}</small></span>${state.mode===id?'✓':''}</button>`).join(''));};
 $('modelButton').onclick=()=>{if(!state?.canChooseModel)return;openSheet('Text model',catalog.models.map(m=>`<button class="option ${state.promptModel===m.id?'selected':''}" data-model="${escape(m.id)}"><span><strong>${escape(m.label)}</strong><small>${m.reasoningAvailable?'Direct or reasoning':'Direct responses'}</small></span>${state.promptModel===m.id?'✓':''}</button>`).join('')+'<p>This model discusses and revises your prompts.</p>');};
 $('reasoningButton').onclick=()=>{if(state?.canChooseModel)change({reasoning:!state.reasoning});};
 $('imageButton').onclick=()=>{
  if(!state.owner)return;const image=state.image;
  const options=(items,value)=>items.map(o=>`<option value="${escape(o.id)}" ${o.id===value?'selected':''}>${escape(o.label)}</option>`).join('');
  openSheet('Image settings',`<p>Available in Admin mode. Changes apply to your next request.</p><label for="baseModel">Base model</label><select id="baseModel">${options((catalog.images?.models||[]).filter(m=>m.installed),image.model)}</select><label for="baseWorkflow">Base workflow</label><select id="baseWorkflow">${options(catalog.images?.workflows||[],image.workflow)}</select><label for="aspect">Aspect ratio</label><select id="aspect">${options(['1:1','4:3','3:4','16:9','9:16','3:2','2:3'].map(id=>({id,label:id})),image.aspectRatio||'1:1')}</select><label for="quality">Quality</label><select id="quality">${options([{id:'1024',label:'Standard · 1024'},{id:'1280',label:'Detailed · 1280'},{id:'1536',label:'Large · 1536'}],String(image.quality||1024))}</select><button id="saveImageSettings" class="wide-button primary">Save image settings</button>`);
 };
 $('loraButton').onclick=()=>{
  if(!state.owner)return;
  openSheet('LoRAs',`<p>${state.mode==='prompt'?'Used for your next image, then reset.':'Kept for this chat until changed or cleared.'} Set a strength to 0 to disable.</p><input type="search" id="findLora" placeholder="Find a LoRA…" aria-label="Find a LoRA"><div id="loraOptions">${(catalog.loras||[]).map(l=>`<div class="lora-row" data-search="${escape(l.label.toLowerCase())}"><label for="lora-${escape(l.key)}">${escape(l.label)}</label><input type="number" min="-2" max="2" step="0.1" id="lora-${escape(l.key)}" data-lora="${escape(l.key)}" value="${escape(state.loras?.[l.key]??state.image.loraWeights?.[l.key]??0)}"></div>`).join('')}</div><button id="saveLoras" class="wide-button primary">Apply LoRAs</button><button id="resetLoras" class="wide-button">Reset to workflow defaults</button>`);
 };
 $('sheetContent').addEventListener('input',event=>{if(event.target.id==='findLora')document.querySelectorAll('.lora-row').forEach(row=>row.classList.toggle('hidden',!row.dataset.search.includes(event.target.value.toLowerCase())));});
 $('sheetContent').onclick=async event=>{
  const button=event.target.closest('button');if(!button)return;button.disabled=true;let saved=false;
  try{
   if(button.dataset.mode)saved=await change({mode:button.dataset.mode});
   else if(button.dataset.model){const option=catalog.models.find(m=>m.id===button.dataset.model);saved=await change({promptModel:option.id,reasoning:option.reasoningAvailable&&(state.reasoning||!option.directAvailable)});}
   else if(button.id==='saveImageSettings')saved=await change({image:{model:$('baseModel').value,workflow:$('baseWorkflow').value,aspectRatio:$('aspect').value,quality:Number($('quality').value)}});
   else if(button.id==='resetLoras')saved=await change({loras:{}});
   else if(button.id==='saveLoras'){
    const choices={};document.querySelectorAll('[data-lora]').forEach(input=>{const key=input.dataset.lora,value=Number(input.value),base=state.image.loraWeights?.[key]??0;if(value!==base)choices[key]=value;});saved=await change({loras:choices});
   }else if(button.id==='confirmClear'){
    state=await api('clear',{thread:state.thread});$('message').value='';pendingSend=null;render();saved=true;notice('Chat cleared. Your gallery images are safe.');
   }
   if(saved)$('settingsSheet').close();
  }catch(error){$('sheetContent').querySelector('.sheet-error').textContent=error.message;}
  finally{button.disabled=false;}
 };
 $('clearChat').onclick=()=>openSheet('Start a new chat?','<p>This clears the current conversation and resets scene LoRAs. Your gallery images stay saved.</p><button id="confirmClear" class="wide-button primary">Clear chat and start fresh</button>');
 $('send').onclick=()=>send();$('generate').onclick=()=>send(true);
 $('message').addEventListener('input',()=>{render();});
 $('message').addEventListener('keydown',event=>{if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){event.preventDefault();send();}});
 $('stop').onclick=async()=>{const job=state.turns.find(t=>pending(t)&&t.stage!=='queued')||state.turns.find(pending);if(!job)return;try{state=await api('stop',{thread:state.thread,id:job.id});render();}catch(error){notice(error.message);}};
 $('messages').onclick=async event=>{const button=event.target.closest('button');if(!button)return;if(button.dataset.suggestion){$('message').value=button.dataset.suggestion;$('message').focus();render();}else if(button.dataset.view){viewer=state.turns.filter(t=>t.image).map(t=>({id:t.id,image:t.image}));await viewImage(Number(button.dataset.view));}else if(button.dataset.retry){try{state=await api('retry',{thread:state.thread});render();}catch(error){notice(error.message);}}};
 async function showGallery(){try{gallery=await api('gallery');renderGallery();notice();}catch(error){notice(error.message);}}
 function renderGallery(){
  $('imageCount').textContent=gallery.length+' images';
  $('galleryGrid').innerHTML=gallery.slice(0,galleryLimit).map(item=>`<button class="gallery-image" data-view="${item.id}" aria-label="Open image ${item.id}"><img data-media="${escape(item.thumbnail)}" alt="Generated image" loading="lazy"></button>`).join('')||'<p>No images yet. Your first creation will appear here.</p>';
  $('moreImages').classList.toggle('hidden',galleryLimit>=gallery.length);observeImages($('galleryGrid'));
 }
 $('moreImages').onclick=()=>{galleryLimit+=30;renderGallery();};
 function tab(name){activeTab=name;$('chatView').classList.toggle('hidden',name!=='chat');$('galleryView').classList.toggle('hidden',name!=='gallery');for(const id of ['chat','gallery']){$(id+'Tab').classList.toggle('active',name===id);$(id+'Tab').setAttribute('aria-current',name===id?'page':'false');}if(name==='gallery')showGallery();}
 $('chatTab').onclick=()=>tab('chat');$('galleryTab').onclick=()=>tab('gallery');
 $('galleryGrid').onclick=event=>{const button=event.target.closest('[data-view]');if(button){viewer=gallery;viewImage(Number(button.dataset.view));}};
 const imageZoom=window.BridgeImageZoom($('imageStage'),$('fullImage'),$('zoomReset'));
 $('zoomIn').onclick=()=>imageZoom.zoomIn();$('zoomReset').onclick=()=>imageZoom.reset();
 async function viewImage(id){
  imageZoom.reset();
  viewerIndex=viewer.findIndex(i=>i.id===id);if(viewerIndex<0)return;const version=++viewerVersion;
  if(!viewerOpen()){viewerTrigger=document.activeElement;document.activeElement?.blur();$('imageViewer').classList.remove('hidden');$('app').inert=true;$('closeViewer').focus({preventScroll:true});syncBack();syncViewport();}$('fullImage').removeAttribute('src');$('viewerPosition').textContent=`${viewerIndex+1} / ${viewer.length}`;
  $('previousImage').disabled=viewerIndex===0;$('nextImage').disabled=viewerIndex===viewer.length-1;
  try{const src=await media(viewer[viewerIndex].image);if(version===viewerVersion&&viewerOpen())$('fullImage').src=src;}catch(error){notice(error.message);}
 }
 $('previousImage').onclick=()=>viewImage(viewer[viewerIndex-1].id);$('nextImage').onclick=()=>viewImage(viewer[viewerIndex+1].id);
 function viewerOpen(){return !$('imageViewer').classList.contains('hidden');}
 function closeViewer(restoreFocus=true){
  if(!viewerOpen())return;imageZoom.reset();viewerVersion++;$('imageViewer').classList.add('hidden');$('fullImage').removeAttribute('src');$('app').inert=false;
  if(restoreFocus&&viewerTrigger?.isConnected)viewerTrigger.focus({preventScroll:true});viewerTrigger=null;syncBack();syncViewport();
 }
 function syncBack(){if(viewerOpen()||$('settingsSheet').open)tg?.BackButton?.show();else tg?.BackButton?.hide();}
 function back(){if(viewerOpen())closeViewer();else if($('settingsSheet').open)$('settingsSheet').close();}
 $('closeViewer').onclick=()=>closeViewer();
 $('settingsSheet').addEventListener('close',()=>{syncBack();syncViewport();});
 tg?.BackButton?.onClick(back);
 document.addEventListener('keydown',event=>{
  if(!viewerOpen())return;
  if(event.key==='Escape'){event.preventDefault();closeViewer();}
  if(event.key==='Tab'){
   const buttons=Array.from($('imageViewer').querySelectorAll('button')).filter(b=>!b.disabled),first=buttons[0],last=buttons[buttons.length-1];
   if(event.shiftKey&&document.activeElement===first){event.preventDefault();last.focus();}
   else if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first.focus();}
  }
 });
 $('downloadImage').onclick=async()=>{try{const item=viewer[viewerIndex],href=await media(item.image);const anchor=document.createElement('a');anchor.href=href;anchor.download='Bridge-'+item.id+'.png';anchor.click();}catch(error){notice(error.message);}};
 async function boot(){
  $('welcome').classList.remove('hidden');$('reconnect').classList.add('hidden');
  if(!tg?.initData){$('welcomeText').textContent='Open this Mini App using the Open app button in your Telegram bot.';return;}
  try{
   tg.ready();tg.expand();tg.setHeaderColor?.('#101215');tg.setBackgroundColor?.('#101215');
   const auth=await api('login',{initData:tg.initData});session=auth.session;diskImages=window.BridgeImageCache(auth.cacheScope);
   state=await api('state');try{catalog=await api('catalog');}catch{notice('Model controls are unavailable until Bridge and Ollama are running.');}render();refreshRuntime();$('welcome').classList.add('hidden');
  }catch(error){$('welcomeText').textContent=error.message;$('reconnect').classList.remove('hidden');}
 }
 function syncViewport(event){
  if(suspended||document.hidden)return;
  // Telegram can retain its minimized height after activated, even for a stable
  // viewport event. Never size the page from that cached native measurement.
  // visualViewport can also lag resume; use it only while an input owns focus.
  const visual=window.visualViewport;
  const editing=document.activeElement?.matches('textarea,input,[contenteditable="true"]');
  let height=window.innerHeight||document.documentElement.clientHeight;
  if(editing&&visual?.scale===1&&visual.height>0)height=Math.min(height,visual.height);
  if(Number.isFinite(height)&&height>0)document.documentElement.style.setProperty('--app-height',Math.round(height)+'px');
  for(const side of ['top','bottom','left','right'])document.documentElement.style.setProperty('--safe-'+side,Math.max(0,tg?.safeAreaInset?.[side]||0,tg?.contentSafeAreaInset?.[side]||0)+'px');
 }
 function suspend(){suspended=true;document.activeElement?.blur();clearTimeout(resumeTimer);closeViewer(false);if($('settingsSheet').open)$('settingsSheet').close();}
 function resume(){
  if(document.hidden)return;
  suspended=false;syncViewport();syncBack();clearTimeout(resumeTimer);resumeTimer=setTimeout(syncViewport,300);
  if(session){refresh();if(activeTab==='gallery')showGallery();}
 }
 tg?.onEvent?.('viewportChanged',syncViewport);
 for(const event of ['safeAreaChanged','contentSafeAreaChanged','fullscreenChanged'])tg?.onEvent?.(event,syncViewport);
 tg?.onEvent?.('activated',resume);tg?.onEvent?.('deactivated',suspend);
 window.addEventListener('resize',syncViewport);window.visualViewport?.addEventListener('resize',syncViewport);
 document.addEventListener('focusin',syncViewport);document.addEventListener('focusout',()=>setTimeout(syncViewport,0));
 window.addEventListener('pageshow',resume);window.addEventListener('focus',resume);
 window.addEventListener('pagehide',suspend);
 $('reconnect').onclick=boot;document.addEventListener('visibilitychange',()=>document.hidden?suspend():resume());syncViewport();
 setInterval(()=>{if(session){refreshRuntime();if(activeTab==='chat')refresh();}},2500);
 window.addEventListener('online',refresh);boot();
})();
