import { computed, effectScope } from 'vue';
import { useChatStore } from '../stores/chat';
import { useViewerStore } from '../stores/viewer';
import { agentCamera } from './agentDemoMotion';
import { dwell, projectShots, ratios, replayPosition, type AgentConfig, type Shot } from './agentDemoTimeline';
import { markdownRows } from './agentDemoMarkdown';
import { demoText, recorder, type DemoOptions } from './demoRecorder';

export function agentStage(scene:string,cfg:AgentConfig,opts:DemoOptions) {
  const chat=useChatStore();
  const linked=!cfg.replay && cfg.layout!=='solo';
  const [width,height]=ratios[linked?'16:9':cfg.ratio];
  const camera=agentCamera(opts.png ? {...cfg,compress:false} : cfg);
  const viewer=linked ? useViewerStore() : null;
  let renderTick=viewer?.renderTick;
  const canvas=linked ? recorder('Canvas',scene,'PNG',1,{privacy:opts.privacy,names:opts.names}) : null;
  const scope=effectScope();
  const projection=scope.run(()=>computed(()=>projectShots(chat.messages,chat.sending&&!chat.recovery,cfg,chat.activity.label)))!;
  let shots:Shot[]=[];
  let pageProgress=0;
  let current=-1, ms=0, focusedAt=0, changedAt=0, finishedAt=-1;
  let signature='', overview=false, started=chat.sending;
  let session=chat.sessionId;
  const initialCount=chat.messages.length;
  let previous:Shot[]|undefined, focusedId='';
  let turn=chat.messages.map(m=>m.role).lastIndexOf('user');
  function update(time:number,progress:number) {
    ms=time;
    if(!session) session=chat.sessionId;
    if(session!==chat.sessionId) return 'changed';
    const projected=cfg.replay && previous ? previous : projection.value;
    if(projected!==previous) {
      previous=projected;
      shots=projected.map(s=>({...s,body:demoText(s.body,opts),title:demoText(s.title,opts),
        rows:s.markdown?markdownRows(s.body,text=>demoText(text,opts)):undefined}));
      const next=JSON.stringify(shots);
      if(next!==signature) {signature=next;changedAt=ms;}
    }
    if(cfg.replay) {
      overview=progress>=.86;
      const position=replayPosition(shots,cfg,Math.min(1,progress/.86));
      current=position.index;
      pageProgress=position.progress;
      return 'frame';
    }
    const latest=chat.messages.map(m=>m.role).lastIndexOf('user');
    if(latest!==turn) {
      turn=latest;
      current=-1;
      finishedAt=-1;
    }
    if(chat.sending || chat.messages.length>initialCount) started=true;
    const last=shots.length-1;
    if(current<0 || current>last || !started || shots[current]?.id!==focusedId) {
      current=started && cfg.camera!=='follow' && last>=0 ? Math.max(0,Math.min(current,last)) : last;
      if(shots[current]?.id!==focusedId) focusedAt=ms;
    } else if(current<last && ms-focusedAt>=dwell(shots[current],cfg)*1000) {
      current=cfg.camera==='follow'?last:current+1;
      focusedAt=ms;
    }
    focusedId=shots[current]?.id ?? '';
    if(started && !chat.sending && !chat.recovery && current===last && cfg.autoStop) {
      if(finishedAt<0 || changedAt>finishedAt) finishedAt=ms;
      const read=cfg.extend?2400:1200;
      overview=ms-finishedAt>=read;
      if(ms-finishedAt>=read+1700) return 'done';
    } else {
      finishedAt=-1; overview=false;
    }
    // The export clock stays frozen while waiting. A redraw must wake it even
    // when no new chat message has arrived.
    if(viewer && renderTick!==viewer.renderTick) {
      renderTick=viewer.renderTick;
      if(cfg.layout==='split' || shots[current]?.visual) changedAt=ms;
    }
    if(cfg.compress && finishedAt<0 && current===last &&
        ms-changedAt>=cfg.wait*1000 && ms-focusedAt>=cfg.speed && !chat.loading) return 'wait';
    return 'frame';
  }
  async function draw(ctx:CanvasRenderingContext2D) {
    const left=linked && cfg.layout==='split'?Math.round(width*.65):0;
    const cut=linked && cfg.layout==='cut' && shots[current]?.visual &&
      !overview && ms-focusedAt>=cfg.speed;
    if(canvas && (left || cut)) {
      if(!await canvas.sample(0)) throw Error('当前画布不可见');
      const image=canvas.output, space=left||width;
      const fit=Math.min(space/image.width,height/image.height);
      const w=image.width*fit,h=image.height*fit;
      ctx.fillStyle='#e9edeb';ctx.fillRect(0,0,space,height);
      ctx.drawImage(image,(space-w)/2,(height-h)/2,w,h);
      if(cut) return;
    }
    const visible=cfg.replay && !overview ? shots.slice(0,current+1) : shots;
    camera(ctx,visible,current,ms,left,overview,cfg.replay?pageProgress:undefined);
  }
  return {width,height,draw,update,close(){scope.stop();canvas?.stop();}};
}
