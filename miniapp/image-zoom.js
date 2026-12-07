(() => {
 'use strict';
 window.BridgeImageZoom=function(stage,img,label){
  let scale=1,x=0,y=0,lastTap=null,tap=null,pinched=false;
  const pointers=new Map(),clamp=(v,min,max)=>Math.max(min,Math.min(max,v));
  function paint(){
   const rect=stage.getBoundingClientRect(),iw=img.naturalWidth||rect.width||1,ih=img.naturalHeight||rect.height||1,fit=Math.min(rect.width/iw,rect.height/ih);
   const limitX=Math.max(0,(iw*fit*scale-rect.width)/2),limitY=Math.max(0,(ih*fit*scale-rect.height)/2);
   x=clamp(x,-limitX,limitX);y=clamp(y,-limitY,limitY);
   img.style.transform=`translate(${x}px, ${y}px) scale(${scale})`;
   label.textContent=Math.round(scale*100)+'%';
  }
  function at(next,cx=0,cy=0){next=clamp(next,1,6);const ratio=next/scale;x=cx-(cx-x)*ratio;y=cy-(cy-y)*ratio;scale=next;paint();}
  function point(event){const r=stage.getBoundingClientRect();return {x:event.clientX-r.left-r.width/2,y:event.clientY-r.top-r.height/2};}
  function pair(){const [a,b]=Array.from(pointers.values());return {x:(a.x+b.x)/2,y:(a.y+b.y)/2,d:Math.hypot(a.x-b.x,a.y-b.y)};}
  stage.addEventListener('pointerdown',event=>{
   if(event.pointerType==='mouse'&&event.button!==0)return;
   event.preventDefault();const p=point(event);pointers.set(event.pointerId,p);stage.setPointerCapture?.(event.pointerId);
   if(pointers.size===1){tap={...p,time:Date.now(),moved:false};pinched=false;}
   else{pinched=true;lastTap=null;}
  });
  stage.addEventListener('pointermove',event=>{
   if(!pointers.has(event.pointerId))return;event.preventDefault();
   const old=pointers.get(event.pointerId),before=pointers.size>=2?pair():null,p=point(event);pointers.set(event.pointerId,p);
   if(tap&&Math.hypot(p.x-tap.x,p.y-tap.y)>8)tap.moved=true;
   if(before){const after=pair(),next=clamp(scale*after.d/Math.max(1,before.d),1,6),ratio=next/scale;x=after.x-(before.x-x)*ratio;y=after.y-(before.y-y)*ratio;scale=next;}
   else if(scale>1){x+=p.x-old.x;y+=p.y-old.y;}
   paint();
  });
  function finish(event){
   if(!pointers.has(event.pointerId))return;pointers.delete(event.pointerId);
   if(event.type==='pointerup'&&!pinched&&tap&&!tap.moved&&Date.now()-tap.time<300){
    const p=point(event),now=Date.now();
    if(lastTap&&now-lastTap.time<350&&Math.hypot(lastTap.x-p.x,lastTap.y-p.y)<30){at(scale>1?1:2.5,p.x,p.y);lastTap=null;}else lastTap={...p,time:now};
   }
   if(!pointers.size)tap=null;
  }
  for(const event of ['pointerup','pointercancel','lostpointercapture'])stage.addEventListener(event,finish);
  stage.addEventListener('wheel',event=>{event.preventDefault();const p=point(event);at(scale*Math.exp(-event.deltaY*.002),p.x,p.y);},{passive:false});
  img.addEventListener('load',paint);window.addEventListener('resize',paint);
  return {reset(){pointers.clear();lastTap=null;tap=null;pinched=false;scale=1;x=y=0;paint();},zoomIn(){at(scale>=6?1:scale*1.5);}};
 };
})();
