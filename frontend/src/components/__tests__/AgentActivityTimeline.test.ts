// @vitest-environment jsdom
import { createApp, h, nextTick, reactive } from 'vue';
import { afterEach, expect, it } from 'vitest';
import type { App } from 'vue';
import AgentActivityTimeline from '../AgentActivityTimeline.vue';
import type { ActivityGroup, ActivityState } from '../../lib/agentActivity';
import { activityDisclosure } from '../../lib/activityDisclosure';
import { projectAgentActivity } from '../../lib/agentActivity';
import { reduceChatSse, type ChatMsg } from '../../stores/chat';
let app: App | undefined, el: HTMLDivElement;
const group = (states: ActivityState[]): ActivityGroup => ({key:'stable',steps:states.map((state,n)=>({key:`s${n}`,name:'read_tool_result',label:'读取工具结果',args:{secret:'params'},callId:`id${n}`,callIndex:1,state,summary:state === 'failed' ? '结果读取失败，任务状态以业务卡片为准' : '执行完成',business:null}))});
async function flush() { await nextTick(); await new Promise(resolve=>setTimeout(resolve,240)); await nextTick(); }
function mount(states: ActivityState[], keepLatest = false) {
  el=document.createElement('div'); document.body.append(el);
  const state=reactive({group:group(states),sessionKey:'s',developerMode:false,keepLatest});
  app=createApp(()=>h(AgentActivityTimeline,state)); app.mount(el); return state;
}
afterEach(()=>{app?.unmount();el?.remove();activityDisclosure.clear();});
it('limits the summary to 32 characters and preserves the full text in details', async () => {
  const state = mount(['success']);
  const summary = '遥感影像操作结果'.repeat(8);
  state.group.steps[0].summary = summary;
  await nextTick();
  const label = el.querySelector('.step-label')!;
  expect(Array.from(label.textContent!)).toHaveLength(32);
  expect(label.textContent).toMatch(/…$/);
  expect(el.querySelector('.step-details')?.textContent).toContain(summary);
});
it('collapses successful groups and expands exact steps on demand', async()=>{
  mount(['success','success']); await flush();
  expect(el.textContent).toContain('已完成 2 项操作'); expect(el.querySelectorAll('li:not([inert])')).toHaveLength(0);
  el.querySelector<HTMLButtonElement>('button')!.click(); await flush();
  expect(el.querySelectorAll('li:not([inert])')).toHaveLength(2); expect(el.querySelector('pre')).toBeNull();
});
it('auto-collapses on completion but never overrides a manual expansion or close', async()=>{
  const state=mount(['success','running']); await flush();
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('true');
  const running=el.querySelector('[data-state=running]');
  state.group=group(['success','success']); await flush();
  expect(el.querySelectorAll('[data-state=success]')[1]).toBe(running);
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('false');
  el.querySelector<HTMLButtonElement>('button')!.click(); state.group=group(['success','success','success']); await flush();
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('true');
  el.querySelector<HTMLButtonElement>('button')!.click(); state.group=group(['success','running']); await flush();
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('false');
  expect(el.querySelector('[data-state=running]')).not.toBeNull();
});
it('folds success and failure together while leaving unknown outcomes visible', async () => {
  mount(['failed', 'interrupted', 'success'], true);
  const toggle = el.querySelector<HTMLButtonElement>('.group-toggle')!;
  const visible = () => Array.from(el.querySelectorAll<HTMLLIElement>('li'))
    .filter(row => row.style.display !== 'none').map(row => row.dataset.state);
  expect(toggle.textContent).toContain('已完成 1 项操作 · 1 项失败 · 1 项结果未确认');
  expect(visible()).toEqual(['interrupted']);
  toggle.click(); await flush();
  expect(visible()).toEqual(['failed', 'interrupted', 'success']);
  expect(el.querySelector('[data-state=failed]')?.textContent).toContain('结果读取失败');
  toggle.click(); await flush();
  expect(visible()).toEqual(['interrupted']);
});
it('retains user preference after history replacement and scopes it to the session', async()=>{
  const state=mount(['success','success']); await flush();
  el.querySelector<HTMLButtonElement>('button')!.click(); await flush();
  app!.unmount(); app=createApp(()=>h(AgentActivityTimeline,state)); app.mount(el); await flush();
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('true');
  state.sessionKey='another'; await flush();
  expect(el.querySelector('button')?.getAttribute('aria-expanded')).toBe('false');
  state.developerMode=true; el.querySelector<HTMLButtonElement>('button')!.click(); await flush();
  expect(el.textContent).toContain('开发者详情'); expect(el.querySelector('pre')?.textContent).toContain('params');
});

it('updates an inspection row in place from waiting through detection to its receipt', async () => {
  const messages = reactive<ChatMsg[]>([{ seq: 1, role: 'user', content: '质检' }]);
  const sending = reactive({ value: true });
  const apply = (event: Parameters<typeof reduceChatSse>[1]) =>
    messages.splice(0, messages.length, ...reduceChatSse(messages, event));
  apply({ type: 'tool_call', id: 'inspection', name: 'inspect_repair_workspace', args: { cursor: 5 } });
  messages[1].toolCalls![0].startedAt = Date.now() - 5000;
  el = document.createElement('div');
  app = createApp(() => h(AgentActivityTimeline, {
    group: projectAgentActivity(messages, sending.value).groups.get(1)![0],
  }));
  app.mount(el);
  const line = el.querySelector('li')!;
  expect(line.textContent).toContain('从第 6 景起');
  expect(line.textContent).toContain('已等待 5 秒');
  apply({ type: 'tool_progress', id: 'inspection', phase: 'detecting_scene', position: 6, total: 9, scene: '影像 A' });
  await nextTick();
  expect(line.textContent).toContain('影像 A');
  expect(line.textContent).toContain('正在读取 PAN / NOSR 并检测');
  apply({ type: 'tool_result', id: 'inspection', name: 'inspect_repair_workspace', ok: true,
    error: null, duration_ms: 6020, data: { kind: 'repair_inspection.v1', total: 9, cursor: 5, has_more: true,
      items: [{ status: 'candidates' }] } });
  await nextTick();
  expect(el.querySelector('li')).toBe(line);
  expect(line.textContent).toContain('1 景有候选');
  expect(line.textContent).toContain('6 秒');
});

it('keeps a successful query that found blocked scenes visible in a folded group', () => {
  const state = mount(['success','success']);
  const steps = projectAgentActivity([
    { seq: 1, role: 'user', content: '查批次' },
    { seq: 2, role: 'tool', content: '', ok: true, toolName: 'query_batch_repair', data: { counts: { blocked: 2 } } },
    { seq: 3, role: 'tool', content: '', ok: true, toolName: 'get_current_image_info' },
  ], false).groups.get(1)![0].steps;
  state.group = { key: 'stable', steps };
  return nextTick().then(() => {
    expect(el.querySelector('.group-toggle')?.getAttribute('aria-expanded')).toBe('false');
    expect(el.querySelector('li:not([inert])')?.textContent).toContain('2 景受阻');
  });
});

it('updates production stages in place, then folds after the Viewer receipt', async () => {
  const state = mount(['running'], true);
  let messages = reduceChatSse([], { type:'tool_call', id:'find', name:'search_scenes',
    args:{ production_date:'today', satellite:'GF07', visual_criterion:'农田' } });
  const row = { scene_id:'s', name:'GF07_0001', thumbnail_url:'/api/scenes/s/collection-thumb' };
  const event = {type:'tool_progress' as const,id:'find',phase:'collection' as const,token:'token',
    day:'2026-12-07',checked:1,matched:0,target:1,visual:true,satellites:2,segments:3,excluded:1};
  const update = async () => {
    state.group = projectAgentActivity(messages, true).groups.get(0)![0];
    await nextTick();
  };
  messages = reduceChatSse(messages, {...event,state:'loading_thumbnail',row:{...row,state:'loading'}});
  await update();
  const first = el.querySelector('li');
  const box = el.querySelector('.collection .todo-checkbox');
  expect(box).not.toBeNull();
  expect(box?.classList.contains('checked')).toBe(false);
  expect(el.querySelector('.collection b')?.textContent).toBe('读取中');
  expect(el.textContent).toContain('读取缩略图');
  expect(el.textContent).toContain('排除重复或隐藏影像');
  messages = reduceChatSse(messages,{...event,state:'classifying',loaded:1,batches:1,row:{...row,state:'analyzing'}});
  messages = reduceChatSse(messages,{type:'model_wait',phase:'queued'});
  await update();
  expect(el.textContent).toContain('等待视觉模型');
  expect(el.querySelector('.collection b')?.textContent).toBe('等待模型');
  messages = reduceChatSse(messages,{type:'model_wait',phase:'response'});
  await update();
  expect(el.querySelector('.collection b')?.textContent).toBe('分析中');
  expect(el.querySelector('li')).toBe(first);
  expect(el.querySelectorAll('img')).toHaveLength(1);
  messages = reduceChatSse(messages,{...event,state:'target_reached',loaded:1,batches:1,matched:1,
    row:{...row,state:'matched',landcover:'农田'}});
  messages = reduceChatSse(messages,{type:'tool_result',id:'find',name:'search_scenes',ok:true,error:null,
    data:{source:'production', count:1}});
  const tool = messages.at(-1)!;
  tool.collectionUpdating = true;
  tool.collectionReceipt = '正在关联 1/1';
  await update();
  expect(el.querySelector('.collection .todo-checkbox.checked')).toBe(box);
  expect(el.querySelector('.collection b')?.textContent).toBe('符合');
  expect(el.textContent).toContain('正在关联 1/1');
  expect(el.querySelector('.group-toggle')?.getAttribute('aria-expanded')).toBe('true');
  tool.collectionUpdating = false;
  tool.collectionReceipt = '已追加 1 景';
  await update();
  expect(el.querySelector('.group-toggle')?.getAttribute('aria-expanded')).toBe('false');
  expect(el.textContent).toContain('达到目标');
  expect(el.textContent).toContain('已追加 1 景');
  expect(el.querySelectorAll('img')).toHaveLength(1);
  expect(el.querySelector('em')?.textContent).toBe('农田');
  expect(el.querySelector('.collection .todo-checkbox')).toBeNull();
});

it('restores a nonvisual search without a live stop button or visual stages', async () => {
  const state = mount(['success']);
  const messages: ChatMsg[] = [{ seq:2,role:'assistant',content:'',toolCalls:[
    { id:'find',name:'search_scenes',args:{satellite:'GF07'} }] },
    {seq:3,role:'tool',toolCallId:'find',toolName:'search_scenes',ok:true,content:'',
      data:{source:'production',collection_trace:{phase:'collection',checked:0,target:5,
        state:'exhausted',day:'2026-12-07',matched:0,done:true,visual:false,rows:[]}}}];
  const projection = projectAgentActivity(messages, false);
  state.group = projection.groups.get(0)![0];
  await nextTick();
  expect(el.textContent).toContain('候选已查完');
  expect(el.textContent).not.toMatch(/停止|读取缩略图|视觉筛选|添加至左侧/);
  expect(projection.business.size).toBe(0);
});

it('shows viewer receipts and never assumes a browser action succeeded from server status', async () => {
  const state = mount(['running']);
  const result: ChatMsg = {role:'tool',content:'',seq:2,ok:true,toolCallId:'a',toolName:'control_viewer'};
  const messages: ChatMsg[] = [
    {role:'assistant',content:'',seq:1,toolCalls:[{id:'a',name:'control_viewer',args:{action:'open',position:3}}]},
    result,
  ];
  const project = () => projectAgentActivity(messages,false).steps[0];
  expect(project().state).toBe('interrupted');
  result.viewerReceipt = {state:'running',value:'等待浏览器执行'};
  expect(project().state).toBe('running');
  result.viewerReceipt = {state:'success',value:'已打开 GF07'};
  state.group.steps = [project()];
  await nextTick();
  expect(el.textContent).toContain('打开影像 · 第 3 张');
  expect(el.textContent).toContain('已打开 GF07');
  result.viewerReceipt = {state:'failed',value:'该位置没有影像'};
  expect(project().state).toBe('failed');
  expect(project().summary).toBe('该位置没有影像');
  result.toolName = 'manage_collection';
  messages[0].toolCalls = [{id:'a',name:'manage_collection',args:{action:'remove',positions:[1,3]}}];
  result.viewerReceipt = {state:'cancelled',value:'已取消移除'};
  state.group.steps = [project()];
  await nextTick();
  expect(el.textContent).toContain('已取消移除');
  expect(el.textContent).toContain('1、3');
  expect(el.textContent).not.toContain('预算');
});

it('shows report breakdown and incomplete coverage without raw export data', async () => {
  const state = mount(['success']);
  state.group.steps = projectAgentActivity([
    {role:'assistant',content:'',seq:1,toolCalls:[{id:'r',name:'production_report',args:{action:'count',satellite:'GF07'}}]},
    {role:'tool',content:'',seq:2,toolCallId:'r',toolName:'production_report',ok:true,
      data:{action:'count',total:6,counts:{'GF07A/PAN':6},daily:{'2026-12-07':6},missing_days:['2026-12-06'],serials:['hidden_serial']}},
  ],false).steps;
  await nextTick();
  expect(el.textContent).toContain('生产统计');
  expect(el.textContent).toContain('GF07A/PAN');
  expect(el.textContent).toContain('2026-12-06');
  expect(el.textContent).not.toContain('hidden_serial');
  expect(state.group.steps[0].attention).toBeTruthy();
});
