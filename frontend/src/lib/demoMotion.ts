import { useViewerStore } from '../stores/viewer';
import { useDiffStore } from '../stores/diff';
import { savePng } from './demoRecorder';
import { drawDiffSource } from './diffRender';
import { fitView, thumbToScreen } from './viewMath';

export const motions = {
  manual:'手动操作', zoom:'全局 → 局部', out:'局部 → 全局', pan:'水平平移',
  roi:'聚焦选中 ROI', tour:'多点巡航', horizontal:'左右卷帘', vertical:'上下卷帘',
  trace:'热力图 → 自动绘制', heat:'热力图渐显渐隐', sequence:'底图 → 热力图 → Mask → 对比图',
};
export type Motion = keyof typeof motions;
const paint = () => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));

function viewPixels() {
  const source = document.querySelector<HTMLCanvasElement>('.stage .view-canvas');
  if (!source?.width || !source.height) throw Error('当前画布不可用');
  const canvas = document.createElement('canvas');
  const scale = Math.min(1,4096/Math.max(source.width,source.height),Math.sqrt(9900000/(source.width*source.height)));
  canvas.width = Math.round(source.width*scale);
  canvas.height = Math.round(source.height*scale);
  const ctx=canvas.getContext('2d')!;
  ctx.fillStyle='#e9edeb'; ctx.fillRect(0,0,canvas.width,canvas.height);
  ctx.drawImage(source,0,0,canvas.width,canvas.height);
  return canvas;
}

async function pairedViews() {
  const v = useViewerStore();
  if (v.compareMode !== 'flicker' || !v.flickerReady) throw Error('请先进入交替对比并准备两幅影像');
  const alternate=v.flickerShowingAlt, playing=v.flickerPlaying;
  const ids=[v.flickerRefRec?.id,v.flickerAltRec?.id];
  const same = () => v.compareMode==='flicker' && ids[0]===v.flickerRefRec?.id && ids[1]===v.flickerAltRec?.id;
  function restore() {
    if (!same()) return;
    v.setTourLayer(alternate);
    if (playing) v.flickerStart();
  }
  try {
    v.setTourLayer(false);
    await paint();
    const a=viewPixels();
    if (!same() || !v.setTourLayer(true)) throw Error('对比影像已变化');
    await paint();
    if (!same()) throw Error('对比影像已变化');
    return {a,b:viewPixels(),restore};
  } catch (error) { restore(); throw error; }
}

export async function batchShots(scene:string) {
  const v=useViewerStore(), diff=useDiffStore();
  if (v.split) throw Error('请使用单景或交替对比');
  const old=diff.resultVisible;
  const images: [string,HTMLCanvasElement][]=[];
  try {
    diff.resultVisible=false;
    await paint();
    const paired=v.compareMode==='flicker';
    const rec=paired?v.flickerRefRec:v.activeRec;
    if (!rec?.thumb || v.activeRec?.sceneId!==scene) throw Error('影像已切换');
    const pair=paired ? await pairedViews() : null;
    pair?.restore();
    const base=pair?.a ?? viewPixels();
    images.push(['Base',base]);
    if (pair) images.push(['Comparison',pair.b]);
    {
      const layer=diff.layerFor(rec,true);
      const {scale,ox,oy}=paired?v.flickerView:v.view;
      const {w,h}=v.canvasSize;
      for (const type of ['Heatmap','Mask']) {
        if (!layer && (type==='Heatmap' || !rec.maskRois?.length)) continue;
        const canvas=document.createElement('canvas');
        canvas.width=base.width; canvas.height=base.height;
        const ctx=canvas.getContext('2d')!;
        ctx.drawImage(base,0,0);
        ctx.scale(canvas.width/w,canvas.height/h);
        ctx.translate(ox,oy); ctx.scale(scale,scale);
        if (layer) {
          ctx.globalAlpha=type==='Heatmap' ? .8 : 1;
          ctx.drawImage(type==='Heatmap' ? layer.heat : layer.mask,...layer.coverage);
        }
        if (type==='Mask') {
          ctx.fillStyle='rgba(240,65,72,.45)';
          for (const poly of rec.maskRois ?? []) {
            ctx.beginPath();
            for (const [x,y] of poly) ctx.lineTo(x,y);
            ctx.closePath(); ctx.fill();
          }
        }
        images.push([type,canvas]);
      }
    }
  } finally { diff.resultVisible=old; }
  let path='';
  for (const [name,canvas] of images) path=await savePng(scene,name,canvas);
  return '已导出 '+images.map(([name])=>name).join('、')+' · '+path;
}

async function traceMotion(speed:number) {
  const v=useViewerStore(), diff=useDiffStore();
  const rec=v.activeRec;
  if (!rec?.thumb || v.compareMode!=='off') throw Error('请先选择单景 PAN 本体');
  const layer=await diff.tracePreview();
  const thumb=rec.thumb;
  const visible=diff.resultVisible;
  let base:HTMLCanvasElement;
  try {
    diff.resultVisible=false;
    await paint();
    if (v.activeRec!==rec || v.compareMode!=='off' || rec.thumb!==thumb) throw Error('影像已切换');
    base=viewPixels();
  } finally { diff.resultVisible=visible; }
  const {w,h}=v.canvasSize, view={...v.view};
  const paths=layer.polygons.flatMap(poly=>{
    const points=poly.map(([x,y])=>thumbToScreen(view,x,y));
    if (points.every(([x])=>x<0) || points.every(([x])=>x>w) ||
        points.every(([,y])=>y<0) || points.every(([,y])=>y>h)) return [];
    const path=new Path2D();
    let length=0;
    points.forEach(([x,y],i)=>{
      const next=points[(i+1)%points.length];
      length+=Math.hypot(next[0]-x,next[1]-y);
      path.lineTo(x,y);
    });
    path.closePath();
    return [{path,length,color:poly.autoDiff?.needs_review?'#ffc976':'#6ee4cc'}];
  });
  if (!paths.length) throw Error('当前视野没有可绘制轮廓，请缩小视图后再录制');
  const canvas=document.createElement('canvas');
  canvas.width=base.width; canvas.height=base.height;
  canvas.style.cssText='position:absolute;inset:0;width:100%;height:100%;z-index:10;pointer-events:none';
  const ctx=canvas.getContext('2d')!;
  const heat=document.createElement('canvas');
  heat.width=base.width;heat.height=base.height;
  const heatCtx=heat.getContext('2d')!;
  heatCtx.drawImage(base,0,0);
  heatCtx.scale(base.width/w,base.height/h);
  heatCtx.translate(view.ox,view.oy); heatCtx.scale(view.scale,view.scale);
  drawDiffSource(heatCtx,base,thumb.width,thumb.height,layer,'heat',1,'off',false);
  document.querySelector('.viewer-body > .stage')!.append(canvas);
  return {
    canvas,
    frame(t:number) {
      // Single-frame cut. No alpha blend between the heatmap and the PAN.
      if(t<.2) {ctx.drawImage(heat,0,0);return;}
      ctx.drawImage(base,0,0);
      ctx.save();
      ctx.scale(base.width/w,base.height/h);
      ctx.lineJoin='round';ctx.lineWidth=2;
      ctx.shadowColor='#113f3680';ctx.shadowBlur=3;
      const progress=Math.min(1,(t-.2)*speed/.6)*paths.length;
      for(let i=0;i<progress;i++){
        const {path,length,color}=paths[i];
        ctx.strokeStyle=color;
        if(i+1>progress) ctx.setLineDash([length*(progress-i),length]);
        else {
          ctx.fillStyle='#3da9a438';
          ctx.fill(path);
        }
        ctx.stroke(path);
      }
      ctx.restore();
    },
    restore(){canvas.remove();},
  };
}

export async function prepareMotion(kind:Motion, speed:number, zoom:number, x:number, y:number) {
  const v=useViewerStore(), diff=useDiffStore(), rec=v.activeRec;
  const noop=()=>{};
  if (kind==='manual') return {frame:noop,restore:noop};
  if (kind==='trace') return traceMotion(speed);
  if (!rec?.thumb) throw Error('请先载入影像');
  if (kind==='horizontal'||kind==='vertical'||kind==='sequence') {
    const layer=diff.layerFor(v.flickerRefRec,true);
    if(kind==='sequence' && !layer) throw Error('请先为交替对比的参考影像生成差异热力图');
    const wasVisible=diff.resultVisible;
    diff.resultVisible=false;
    const pair=await pairedViews().finally(()=>{diff.resultVisible=wasVisible;});
    const view={...v.flickerView};
    const canvas=document.createElement('canvas');
    canvas.width=pair.a.width; canvas.height=pair.a.height;
    canvas.style.cssText='position:absolute;inset:0;width:100%;height:100%;z-index:10;pointer-events:none';
    document.querySelector('.viewer-body > .stage')!.append(canvas);
    const ctx=canvas.getContext('2d')!;
    return {
      frame(t:number) {
        const {width:w,height:h}=canvas;
        const f=(1-Math.cos(2*Math.PI*t*speed))/2;
        const horizontal=kind==='horizontal';
        ctx.drawImage(pair.a,0,0);
        if(kind==='sequence' && layer){
          const progress=Math.min(1,t*speed);
          const fade=(center:number)=>Math.min(1,Math.max(0,1.75-Math.abs(progress-center)*9));
          ctx.save();
          ctx.scale(w/v.canvasSize.w,h/v.canvasSize.h);
          ctx.translate(view.ox,view.oy); ctx.scale(view.scale,view.scale);
          ctx.globalAlpha=fade(.32); ctx.drawImage(layer.heat,...layer.coverage);
          ctx.globalAlpha=fade(.59); ctx.drawImage(layer.mask,...layer.coverage);
          ctx.restore();
          ctx.globalAlpha=Math.max(0,Math.min(1,(progress-.73)*8));
          ctx.drawImage(pair.b,0,0);ctx.globalAlpha=1;
          return;
        }
        ctx.save(); ctx.beginPath(); ctx.rect(0,0,horizontal?w*f:w,horizontal?h:h*f);
        ctx.clip(); ctx.drawImage(pair.b,0,0); ctx.restore();
        ctx.fillStyle='white';
        ctx.fillRect(horizontal?w*f:0,horizontal?0:h*f,horizontal?2:w,horizontal?h:2);
      },
      restore(){ canvas.remove(); pair.restore(); },
    };
  }
  if (v.compareMode!=='off') throw Error('请先退出对比模式');
  if (kind==='heat') {
    if (!diff.layerFor(rec,true)) throw Error('当前影像没有可用的差异热力图');
    const previous={display:diff.display,opacity:diff.opacity,resultVisible:diff.resultVisible};
    const visible=v.overlayMasterVisible;
    v.overlayMasterVisible=true; diff.display='overlay'; diff.resultVisible=true;
    return {frame(t:number){diff.opacity=(1-Math.cos(2*Math.PI*t*speed))/2;},
      restore(){Object.assign(diff,previous);v.overlayMasterVisible=visible;}};
  }
  const original={...v.view}, side=v.activeSide, {w,h}=v.canvasSize;
  const {width,height}=rec.thumb;
  const full=fitView(width,height,w,h,Infinity);
  function focus(cx:number,cy:number,scale=full.scale*zoom) {
    function offset(viewport:number,length:number,center:number) {
      const gap=viewport-length*scale;
      return gap>0 ? gap/2 : Math.max(gap,Math.min(0,viewport/2-center*scale));
    }
    return {scale,ox:offset(w,width,cx),oy:offset(h,height,cy)};
  }
  const local=focus(width*x/100,height*y/100);
  const points=(rec.maskRois ?? []).filter(p=>p.length).map(poly=>{
    let l=Infinity,r=-Infinity,top=Infinity,b=-Infinity;
    for(const [px,py] of poly){l=Math.min(l,px);r=Math.max(r,px);top=Math.min(top,py);b=Math.max(b,py);}
    return focus((l+r)/2,(top+b)/2,Math.min(full.scale*zoom,.8*w/Math.max(1,r-l),.8*h/Math.max(1,b-top)));
  });
  if(kind==='roi' && !points.length) throw Error('请先绘制 ROI');
  const path=kind==='pan' ? [focus(0,height*y/100),focus(width,height*y/100)] :
    kind==='tour' ? [full,...(points.length?points:[local,focus(width*.75,height*.75),focus(width*.25,height*.75)])] :
    kind==='roi' ? [full,points[v.roiSelIndex()]??points[0]] : kind==='out' ? [local,full] : [full,local];
  return {
    frame(t:number){
      const pos=Math.min(1,t*speed)*(path.length-1);
      const i=Math.min(path.length-2,Math.floor(pos)),a=path[i],b=path[i+1];
      const k=(1-Math.cos(Math.PI*(pos-i)))/2;
      v.setPaneView(side,{scale:a.scale+(b.scale-a.scale)*k,ox:a.ox+(b.ox-a.ox)*k,oy:a.oy+(b.oy-a.oy)*k});
    },
    restore(){ if(v.activeRec?.id===rec.id && v.compareMode==='off') v.setPaneView(side,original); },
  };
}