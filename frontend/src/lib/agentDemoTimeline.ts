import type { ChatMsg } from '../stores/chat';
import { projectAgentActivity } from './agentActivity';
import { splitAgentPayload } from './agentContext';

export const ratios = {'3:4':[900,1200], '9:16':[720,1280], '4:3':[1200,900], '16:9':[1280,720]};
export const cameras = {fixed:'固定视口', follow:'智能跟随', track:'执行轨迹聚焦', key:'关键节点聚焦'};
export function defaults() {
  return {
    camera:'fixed' as keyof typeof cameras, ratio:'3:4' as keyof typeof ratios,
    replay:false, autoDuration:false, turn:-1, layout:'solo' as 'solo'|'split'|'cut',
    speed:600, zoom:1.25, position:45, dwell:1.2, wait:2, compress:true,
    highlight:true, extend:true, user:true, tools:true, phase:true, autoStop:true,
    timings:{} as Record<string,number>,
  };
}
export type AgentConfig = ReturnType<typeof defaults>;
export interface Shot {
  markdown?:boolean;
  rows?:import('./agentDemoMarkdown').DemoRow[];
  id:string; title:string; body:string; state:string; visual?:boolean; important?:boolean;
}
const states = {running:'执行中', success:'已返回', failed:'失败', interrupted:'未确认', deferred:'未执行'};

export function turns(messages:ChatMsg[]) {
  return messages.flatMap((m,index)=>m.role==='user' ? [index] : []);
}

// Read only the public presentation fields, never raw reasoning, tool arguments or viewer context.
export function projectShots(messages:ChatMsg[], sending:boolean, cfg:AgentConfig, activity=''):Shot[] {
  const indices=turns(messages);
  const start=cfg.replay && cfg.turn>=0 ? cfg.turn : indices[indices.length-1] ?? 0;
  const end=indices.find(i=>i>start);
  const rows=messages.slice(start,end);
  const live=sending && end===undefined;
  const steps=cfg.tools ? projectAgentActivity(rows,live).steps : [];
  const shots:Shot[]=[];
  const lastAnswer=rows.map(m=>m.role==='assistant' && !!m.content).lastIndexOf(true);
  rows.forEach((m,i)=>{
    const id=String(start+i);
    if(m.role==='user' && cfg.user) {
      shots.push({id,title:'用户指令',body:splitAgentPayload(m.content).question || (m.images?.length?'影像附件':''),state:''});
    }
    if(m.role==='assistant' && m.content && (cfg.camera!=='key'||i===lastAnswer||m.isError)) {
      shots.push({id,title:m.isError?'执行异常':'Agent 回复',state:m.streaming?'生成中':'',
        important:!!m.isError||i===lastAnswer,body:m.content,markdown:!m.isError});
    }
    for(const step of steps.filter(s=>s.callIndex===i)) {
      const ms=step.result?.durationMs;
      const duration=ms==null || !Number.isFinite(ms) || ms<0 ? '' :
        ms<1 ? '<1 ms' : ms<1000 ? ms+' ms' : ms/1000+' s';
      shots.push({id:start+'-'+step.key,title:step.label,
        state:states[step.state]+(duration?' · '+duration:''),
        body:step.inspectionProgress || step.summary || step.result?.detail || '',
        important:step.state==='failed'||!!step.business,
        visual:/viewer|mask|detect|annotation|inspect|repair|fine_tune|collection/.test(step.name)});
    }
  });
  if(live && cfg.phase && activity && !steps.some(s=>s.state==='running') && !rows[rows.length-1]?.content)
    shots.push({id:'phase',title:'Agent',body:activity,state:'处理中'});
  return shots;
}

export function dwell(shot:Shot,cfg:AgentConfig) {
  return cfg.timings[shot.id] ?? (cfg.extend && shot.important ? Math.max(2.4,cfg.dwell) : cfg.dwell);
}

export function replayIndex(shots:Shot[],cfg:AgentConfig,fraction:number) {
  return replayPosition(shots,cfg,fraction).index;
}
export function replayPosition(shots:Shot[],cfg:AgentConfig,fraction:number) {
  const weights=shots.map(s=>dwell(s,cfg));
  let left=weights.reduce((a,b)=>a+b,0)*fraction;
  for(let i=0;i<weights.length;i++) {
    left-=weights[i];
    if(left<0) return {index:i,progress:1+left/weights[i]};
  }
  return {index:shots.length-1,progress:1};
}
