import {describe,it,expect} from 'vitest';
import type {ChatMsg} from '../../stores/chat';
import {defaults,projectShots,replayIndex,turns} from '../agentDemoTimeline';
import {demoText} from '../demoRecorder';
import {CTX_DIVIDER} from '../agentContext';

const rows:ChatMsg[]=[
  {seq:1,role:'user',content:'第一轮'},
  {seq:2,role:'assistant',content:'第一轮回复'},
  {seq:3,role:'user',content:'检测影像\n'+CTX_DIVIDER+'\n隐藏上下文'},
  {seq:4,role:'assistant',content:'检查配对',reasoning:'不应出现',toolCalls:[
    {id:'a',name:'detect_repair_item',args:{path:'不应出现'}},
    {id:'b',name:'detect_repair_item',args:{}}]},
  {seq:5,role:'tool',content:'',toolCallId:'b',toolName:'detect_repair_item',ok:true,durationMs:930},
  {seq:6,role:'tool',content:'',toolCallId:'a',toolName:'detect_repair_item',ok:false,durationMs:5250,detail:'配对失败'},
  {seq:7,role:'assistant',content:'最终回复'},
];
describe('Agent recording',()=>{
  it('keeps the selected turn, public text and receipt identity',()=>{
    const cfg=defaults();
    expect(turns(rows)).toEqual([0,2]);
    const shots=projectShots(rows,false,cfg);
    expect(shots[0].body).toBe('检测影像');
    expect(JSON.stringify(shots)).not.toMatch(/第一轮|不应出现|隐藏上下文/);
    expect(shots[2].state).toContain('5.25');
    expect(shots[2].state).toContain('失败');
    expect(shots[3].state).toContain('930 ms');
    cfg.replay=true;cfg.turn=0;
    expect(projectShots(rows,false,cfg).map(s=>s.body)).toEqual(['第一轮','第一轮回复']);
  });
  it('can omit tools and intermediate answers without inventing a status',()=>{
    const cfg=defaults();cfg.camera='key';cfg.tools=false;
    const shots=projectShots(rows,false,cfg);
    expect(shots.map(s=>s.body)).toEqual(['检测影像','最终回复']);
    cfg.timings[shots[0].id]=6;
    expect(replayIndex(shots,cfg,.6)).toBe(0);
    expect(replayIndex(shots,cfg,1)).toBe(1);
  });
  it('handles incomplete and failed calls separately, and masks scene names',()=>{
    const cfg=defaults();
    expect(projectShots(rows.slice(0,4),true,cfg)[2].state).toBe('执行中');
    expect(projectShots(rows.slice(0,4),false,cfg)[2].state).toBe('未确认');
    const safe=demoText('PAN.tif 192.168.1.25 /data/scene/PAN.tif',{privacy:true,names:['PAN.tif']});
    expect(safe).not.toMatch(/PAN|192|data/);
  });
});
