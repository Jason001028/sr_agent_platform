import type { AgentConfig, Shot } from './agentDemoTimeline';
import type { DemoRow } from './agentDemoMarkdown';

function fontFor(kind:DemoRow['kind'],k:number) {
  return (kind==='title'?'bold ':'')+(15*k)+'px '+(kind==='code'?'Consolas,monospace':'"Microsoft YaHei",sans-serif');
}
export function wrapShot(ctx:CanvasRenderingContext2D, shot:Shot, width:number) {
  const result:DemoRow[]=[];
  const rows=shot.rows??shot.body.split(/\r?\n/).map(text=>({text,kind:'body' as const}));
  for(const {text,kind} of rows) {
    ctx.font=fontFor(kind,1);
    let row='';
    for(const char of text) {
      if(row && ctx.measureText(row+char).width>width) {
        result.push({text:row,kind});row='';
      }
      row+=char;
    }
    if(row || kind==='code') result.push({text:row,kind});
  }
  return result;
}

export function agentCamera(cfg:AgentConfig) {
  let offset=0, from=0, target=0, since=0, focus='', previous='', zoomAt=0;
  const cache=new WeakMap<Shot,Map<number,DemoRow[]>>();
  return function render(ctx:CanvasRenderingContext2D, shots:Shot[], index:number, ms:number, left:number, overview:boolean, progress?:number) {
    const width=ctx.canvas.width-left, height=ctx.canvas.height;
    const scale=Math.min(width/440,height/580);
    const w=width/scale, h=height/scale;
    const active=shots[index];
    const id=overview?'overview':active?.id ?? '';
    if(id!==focus) {previous=focus;focus=id;zoomAt=ms;}
    const ease=(t:number)=>.5-.5*Math.cos(Math.PI*Math.min(1,Math.max(0,t)));
    const z=cfg.camera==='follow'?0:(cfg.zoom-1)*ease((ms-zoomAt)/cfg.speed);
    ctx.save();
    ctx.translate(left,0);ctx.scale(scale,scale);
    ctx.fillStyle='#f3f7f6'; ctx.fillRect(0,0,w,h);
    ctx.fillStyle='#174e47'; ctx.font='600 17px "Microsoft YaHei",sans-serif';
    ctx.fillText(cfg.replay?'Agent · 轨迹回放':'Agent · 实时轨迹',22,34);
    ctx.font='13px "Microsoft YaHei",sans-serif';
    ctx.fillStyle='#526b65';ctx.textAlign='right';
    ctx.fillText(overview?'本轮概览':cfg.replay?'按节点回放':cfg.compress?'精简模式':'实时',w-22,33);
    ctx.textAlign='left';
    ctx.beginPath();ctx.rect(0,52,w,h-52);ctx.clip();
    const compact=overview && shots.length>4;
    if (compact && shots.length>Math.floor((h-74)/34)) {
      const capacity=Math.floor((h-74)/34);
      shots=[shots[0],{id:'omitted',title:'另有 '+(shots.length-capacity+2)+' 个节点',state:'…',body:''},...shots.slice(2-capacity)];
    }
    let y=62;
    const cards=shots.map((s,i)=>{
      const k=overview?1:1+(i===index?z:s.id===previous && cfg.camera!=='follow'?cfg.zoom-1-z:0);
      const font=15*k;
      const activeCard=i===index && !overview;
      const maxZoom=activeCard && cfg.camera!=='follow'?Math.max(1,cfg.zoom):1;
      const wrapWidth=(w-88)/maxZoom;
      let layouts=cache.get(s);
      if(!layouts) {layouts=new Map();cache.set(s,layouts);}
      if(!compact && !layouts.has(wrapWidth)) layouts.set(wrapWidth,wrapShot(ctx,s,wrapWidth));
      const rows=compact?[]:layouts.get(wrapWidth)!;
      const limit=activeCard?Math.max(3,Math.min(12,Math.floor(((h-100)/maxZoom-46)/22.5))):3;
      const pages=Math.ceil(rows.length/limit);
      const page=activeCard?Math.min(Math.max(0,pages-1),Math.floor(progress==null?(ms-zoomAt)/2400:progress*pages)):0;
      const body=rows.slice(page*limit,(page+1)*limit);
      if(!activeCard && pages>1) body[limit-1]={...body[limit-1],text:body[limit-1].text+'…'};
      const size=compact?Math.min(54,Math.max(28,(h-74)/shots.length-6)):46*k+body.length*font*1.5;
      const card={s,k,body,size,y,pageLabel:activeCard&&pages>1?` · ${page+1}/${pages}`:''};
      y+=size+(compact?6:12);
      return card;
    });
    const card=cards[index];
    if(card) {
      const center=card.y+card.size/2;
      const max=Math.max(0,y-h+8);
      const safe=center-target>h*.2 && center-target<h*.8 && card.y+card.size-target<h-10 && card.y-target>=54;
      const wanted=overview?max:Math.max(0,Math.min(max,center-h*cfg.position/100));
      if(ms===0) {offset=from=target=wanted;}
      else if(overview || !safe || target>max) {
        if(Math.abs(wanted-target)>12) {from=offset;target=wanted;since=ms;}
      }
      offset=from+(target-from)*ease((ms-since)/cfg.speed);
    }
    ctx.translate(0,-offset);
    const first=cards[0], last=cards[cards.length-1];
    if (first && last) {
      ctx.fillStyle='#bed3cd';
      const top=first.y+first.size/2;
      ctx.fillRect(22,top,2,last.y+last.size/2-top);
    }
    cards.forEach(({s,k,body,size,y,pageLabel},i)=>{
      if(y+size<offset+50 || y>offset+h) return;
      const selected=i===index && !overview && cfg.highlight;
      const color=/失败|异常/.test(s.state+s.title)?'#a52f38':selected?'#006d61':'#35655f';
      ctx.fillStyle=color;ctx.beginPath();ctx.arc(23,y+size/2,selected?6:4,0,Math.PI*2);ctx.fill();
      const issue=/失败|异常/.test(s.state+s.title);
      ctx.fillStyle=selected?(issue?'#fff1ef':'#def3ec'):'#fff';
      ctx.beginPath();ctx.roundRect(38,y,w-54,size,9);ctx.fill();
      ctx.strokeStyle=selected?(issue?'#c56967':'#4b9d8d'):'#d8e4df';ctx.stroke();
      ctx.fillStyle=color;
      const baseline=y+(compact?size/2+5:26*k);
      ctx.font='13px "Microsoft YaHei",sans-serif';
      const reserved=ctx.measureText(s.state).width;
      ctx.fillText(s.state,w-30-reserved,baseline);
      ctx.font='600 '+(compact?14:16*k)+'px "Microsoft YaHei",sans-serif';
      ctx.fillText(s.title+pageLabel,52,baseline,w-94-reserved);
      body.forEach(({text,kind},j)=>{
        const base=y+(49+j*22.5)*k;
        ctx.font=fontFor(kind,k);
        if(kind==='code'||kind==='table'||kind==='quote') {
          ctx.fillStyle=kind==='code'?'#e7edee':'#eff5f4';
          ctx.fillRect(48,base-16*k,w-74,22.5*k);
        }
        ctx.fillStyle=kind==='title'?'#006052':kind==='quote'?'#476c65':'#233e39';
        ctx.fillText(text,52,base,w-88);
      });
    });
    if(!shots.length) {ctx.fillStyle='#526b65';ctx.fillText('等待新的会话事件…',24,100);}
    ctx.restore();
  };
}
