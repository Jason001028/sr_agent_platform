// @vitest-environment jsdom
import {expect,it,vi} from 'vitest';
import {markdownRows} from '../agentDemoMarkdown';
import {agentCamera,wrapShot} from '../agentDemoMotion';
import {defaults,replayPosition} from '../agentDemoTimeline';
import {demoText} from '../demoRecorder';

it('preserves Markdown structure and code without recording link targets or unsafe HTML',()=>{
  const md=['## 结果','- **已完成**','  - 第二层','','|列|值|','|---|---|','|A|2|','',
    '~~~py','    a = b * 2 # test','~~~','> [报告](https://secret.test)','',
    '<script>secret()</script>','', 'C:\\private\\a.md'].join('\n');
  const rows=markdownRows(md,t=>demoText(t,{privacy:true}));
  expect(rows[0]).toEqual({text:'结果',kind:'title'});
  expect(rows.map(r=>r.text)).toEqual(expect.arrayContaining(['• 已完成','  • 第二层','A  │  2','    a = b * 2 # test','报告']));
  expect(JSON.stringify(rows)).not.toMatch(/secret|private|---/);
});

it('shows the last page in replay and leaves literal user syntax intact',()=>{
  const draw=vi.fn();
  const ctx=new Proxy({canvas:{width:440,height:580},measureText:(s:string)=>({width:s.length*8}),fillText:draw},
    {get:(obj,k)=>Reflect.get(obj,k)??(()=>{})}) as unknown as CanvasRenderingContext2D;
  const shot={id:'1',title:'Agent',state:'',body:'#1 a*b'};
  expect(wrapShot(ctx,shot,300)[0].text).toBe(shot.body);
  const cfg=defaults();cfg.replay=true;cfg.camera='follow';
  const shots=[{...shot,body:Array.from({length:20},(_,i)=>'row'+i).join('\n')}];
  const camera=agentCamera(cfg);
  camera(ctx,shots,0,0,0,false,0);
  expect(draw.mock.calls.map(c=>c[0])).not.toContain('row19');
  camera(ctx,shots,0,1500,0,false,replayPosition(shots,cfg,.99).progress);
  expect(draw.mock.calls.map(c=>c[0])).toContain('row19');
});
