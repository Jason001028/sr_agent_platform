import { expect, it } from 'vitest';
import type { ChatMsg } from '../../stores/chat';
import { projectAgentActivity, toolDetails } from '../agentActivity';
import { msgFromHistory, reduceChatSse } from '../../stores/chat';
import { projectRepairToolCalls } from '../repairTrajectory';
const user: ChatMsg = {seq:1,role:'user',content:'work'};
const calls = (...ids: string[]): ChatMsg => ({seq:2,role:'assistant',content:'',toolCalls:ids.map(id=>({id,name:'read_tool_result',args:{path:id}}))});
const result = (id: string, ok = true): ChatMsg => ({seq:null,role:'tool',content:'',toolName:'read_tool_result',toolCallId:id,ok,detail:ok?'done':'bad pointer'});

it.each([
  ['restore_repair', { available: false, reason: '缺少备份' }, '当前不可恢复', '恢复条件需关注'],
  ['restore_repair', { available: true }, '已有可恢复备份，待用户确认', '待用户确认恢复'],
  ['fix_bad_lines', { count: 3, axis: 'column' }, '检出 3 列坏线', undefined],
  ['fix_bad_lines', { count: 3, axis: 'column', output_written: true }, '已处理 3 列坏线 · 结果已写出', undefined],
  ['sr_job_status', { job_id: 7, state: 'TIMEOUT' }, 'Job 7 · 作业超时', '作业状态需关注'],
  ['auto_tune_sr_result', { improved: false }, '未找到更优参数，待预览确认', '调参收益不足'],
])('keeps the business outcome for %s in live and restored records', (name, data, summary, attention) => {
  const opened = reduceChatSse([user], { type: 'tool_call', id: 'test', name, args: {} });
  const live = reduceChatSse(opened, { type: 'tool_result', id: 'test', name, ok: true, data, error: null });
  const history = msgFromHistory({ seq: 3, role: 'tool', tool_name: name, tool_call_id: 'test', ok: true, data });
  for (const messages of [live, [...opened, history]]) {
    const [step] = projectAgentActivity(messages, false).steps;
    expect(step).toMatchObject({ state: 'success', summary, attention });
  }
});

it('keeps delayed calls and uncertain submissions distinct from failures', () => {
  const deferred = msgFromHistory({ seq: 3, role: 'tool', tool_name: 'list_repair_items',
    tool_call_id: 'later', ok: false, error_class: 'not_executed' });
  const live = reduceChatSse([user], { type: 'tool_call', id: 'sr', name: 'run_sr', args: {} });
  const unknown = reduceChatSse(live, { type: 'tool_result', id: 'sr', name: 'run_sr', ok: false,
    data: null, error: 'Receipt unavailable', error_class: 'external_unknown' });
  const steps = projectAgentActivity([...unknown, deferred], false).steps;
  expect(steps.map(({ state, summary }) => [state, summary])).toEqual([
    ['interrupted', '作业提交状态未确认，待外部对账'], ['deferred', '本轮未执行'],
  ]);
  expect(toolDetails(steps[0])).toContainEqual({ label: '原因', value: 'Receipt unavailable' });
});

it('explains a successful GF diagnostic that found a blocked repair', () => {
  const name = 'inspect_gf_repair_context';
  const call: ChatMsg = { ...calls('gf'), toolCalls: [{ id: 'gf', name, args: {} }] };
  expect(projectAgentActivity([user, call], true).steps[0]).toMatchObject({
    label: 'GF 修复前体检', summary: '正在核对 PAN / NOSR、掩码和修复历史',
  });
  const done = { ...result('gf'), toolName: name, data: {
    status: 'needs_input', scene: { name: 'PAN.tif', production_stage: 'RC' },
    blocking: [{ message: '缺少可读取的 NOSR 修复输入' }],
  } };
  const [step] = projectAgentActivity([user, call, done], false).steps;
  expect(step).toMatchObject({ state: 'success', summary: '缺少修复条件', attention: '修复条件需关注' });
  expect(toolDetails(step)).toContainEqual({ label: '阻塞原因', value: '缺少可读取的 NOSR 修复输入' });
});

it('reports a repair item’s quality conclusion only while its report is current', () => {
  const name = 'get_repair_item';
  const call: ChatMsg = { ...calls('item'), toolCalls: [{ id: 'item', name, args: {} }] };
  const data = { ordinal: 1, status: 'AWAITING_REVIEW', effect_summary: {
    conclusion: 'mixed', current_binding_verified: true, evaluated_regions: 3,
  } };
  const done = { ...result('item'), toolName: name, data };
  const read = (msg: ChatMsg) => projectAgentActivity([user, call, msg], false).steps[0];
  expect(read(done).summary).toContain('有改善也有退化风险');
  expect(toolDetails(read(done))).toContainEqual({ label: '已评价区域', value: '3' });
  const stale = read({ ...done, data: { ...data, effect_summary: { ...data.effect_summary, current_binding_verified: false } } });
  expect(stale.summary).toContain('回检记录已失效');
  expect(stale.summary).not.toContain('有改善');
});

it('reports the DN recheck result and leaves the item awaiting human acceptance', () => {
  const call = { goal_id: 'g', seq: 1, created_at: 0, event_type: 'agent_action_selected',
    payload: { item_id: 'i', action: 'assess_repair_effect' } };
  const project = (...events: Parameters<typeof projectRepairToolCalls>[0]) =>
    projectRepairToolCalls(events, false, new Map())[0];
  expect(project(call).summary).toBe('正在比较修复前后的原生 DN');
  const done = { ...call, seq: 2, event_type: 'item_state_changed',
    payload: { item_id: 'i', to: 'AWAITING_REVIEW', todo: {
      effect_review: { status: 'measured', summary: { conclusion: 'regressed' } },
    } } };
  expect(project(call, done).summary).toBe('回检已完成 · 有退化风险 · 待人工验收');
  expect(project(call, { ...done, payload: { ...done.payload, todo: { effect_review: { status: 'blocked' } } } }).summary)
    .toBe('回检证据不足 · 待人工验收');
});

it('associates repeated names and concurrent outcomes by ID, not name or order', () => {
  const rows = [user,calls('a','b','c'),result('b',false),result('a')];
  const p = projectAgentActivity(rows,true);
  expect(p.steps.map(s=>s.state)).toEqual(['success','failed','running']);
  expect(p.steps[1].args).toEqual({path:'b'});
  expect([...p.groups.values()][0][0].steps).toHaveLength(3);
  expect(projectAgentActivity(rows,false).steps[2].state).toBe('interrupted');
});

it('shows each observed quality stage before the job completes', () => {
  const stages = ['qc1_started', 'auto_repair_started', 'qc2_started'];
  const events = stages.map((stage, seq) => ({ seq, goal_id: 'g', created_at: 0,
    event_type: 'repair_quality_stage', payload: { stage, item_id: 'i', job_id: 42 } }));
  expect(projectRepairToolCalls(events, false, new Map()).map(step => step.label)).toEqual([
    '开始首检 · Job 42', '开始微调超分结果 · Job 42', '开始微调后复检 · Job 42',
  ]);
});

it('shows a verified SR result and a separate unresolved automatic recheck', () => {
  const event = { goal_id: 'g', created_at: 0 };
  const steps = projectRepairToolCalls([
    { ...event, seq: 1, event_type: 'agent_action_selected', payload: { item_id: 'i', action: 'verify_repair_output' } },
    { ...event, seq: 2, event_type: 'item_state_changed', payload: { item_id: 'i', to: 'FAILED', sr_output_verified: true } },
    { ...event, seq: 3, event_type: 'repair_output_verified', payload: { item_id: 'i', job_id: 42 } },
    { ...event, seq: 4, event_type: 'repair_quality_unresolved',
      payload: { item_id: 'i', job_id: 42, recheck: 'FAILED', reason: 'DN 亮度偏差' } },
  ], true, new Map([['i', 1]]));
  expect(steps.map(({ state, summary }) => [state, summary])).toEqual([
    ['success', '产物校验通过'],
    ['failed', '保留微调前的 SR 结果'],
  ]);
  expect(toolDetails(steps[1])).toContainEqual({ label: '原因', value: 'DN 亮度偏差' });
  expect(steps[1].label).toBe('自动质检 · 第 1 景');
  expect(toolDetails(steps[1])).toContainEqual({ label: '作业编号', value: '42' });
  expect(toolDetails(steps[1])).toContainEqual({ label: '复检结果', value: '微调后复检未通过' });
  const [passed] = projectRepairToolCalls([
    { ...event, seq: 5, event_type: 'repair_quality_rechecked', payload: { item_id: 'i', job_id: 42 } },
  ], true, new Map([['i', 1]]));
  expect(passed).toMatchObject({ state: 'success', summary: '首检未通过 · 微调后复检通过' });
});
it('deduplicates SSE replay declarations/results and keeps stable history keys', () => {
  const p = projectAgentActivity([user,calls('a'),result('a'),calls('a'),result('a')],false);
  expect(p.steps).toHaveLength(1);
  const history = [user,calls('a'),{...result('a'),seq:3}];
  expect(projectAgentActivity(history,false).steps[0].key).toBe(p.steps[0].key);
});
it('updates a repeated repair plan in its original card position', () => {
  const first = { ...result('p'), data: { kind: 'repair_plan.v1', plan_id: 'plan-one', version: 1 } };
  const latest = { ...result('q'), data: { ...first.data, version: 2 } };
  const messages = [user, calls('p'), first];
  const original = projectAgentActivity(messages, true).business.get(2)![0];
  const updated = projectAgentActivity([...messages, calls('q'), latest], false).business;
  expect([...updated.keys()]).toEqual([2]);
  expect(updated.get(2)![0]).toMatchObject({ key: original.key, result: latest });
});
it('retains fresh launch intent when the model rereads the same plan revision', () => {
  const data = { kind: 'repair_plan.v1', plan_id: 'plan-one', version: 1 };
  const prepared: ChatMsg = { ...result('p'), toolName: 'prepare_repair', autoStartRepair: true, data };
  const read = { ...result('q'), data };
  const rows = [user, prepared, read];
  expect(projectAgentActivity(rows, false).business.get(1)?.[0].result?.autoStartRepair).toBe(true);
  const revised = { ...read, data: { ...data, version: 2 } };
  expect(projectAgentActivity([user, prepared, revised], false).business.get(1)?.[0].result?.autoStartRepair).toBeUndefined();
});
it('presents a ready repair plan as a neutral completed operation', () => {
  const prepared: ChatMsg = { ...result('p'), toolName: 'prepare_repair', data: {
    kind: 'repair_plan.v1', plan_id: 'plan-one', status: 'READY', confirmation_required: true,
    execution: { allowed: true }, targets: { applicable: 1 },
  } };
  const step = projectAgentActivity([user, prepared], false).steps[0];
  expect(step.summary).toBe('计划已就绪 · 1 景');
  expect(step.state).toBe('success');
  expect(step.attention).toBeUndefined();
});
it('matches legacy calls FIFO without merging legitimate identical operations', () => {
  const call: ChatMsg = {seq:2,role:'assistant',content:'',toolCalls:[{name:'read_skill',args:{}},{name:'read_skill',args:{}}]};
  const first: ChatMsg = {seq:3,role:'tool',content:'',toolName:'read_skill',ok:false};
  const second = {...first,seq:4,ok:true};
  const p = projectAgentActivity([user,call,first,second,{...second}],false);
  expect(p.steps.map(s=>s.state)).toEqual(['failed','success']);
  const live = projectAgentActivity([user,{...call,seq:null},{...first,seq:null},{...second,seq:null}],false);
  expect(live.steps.map(s=>s.key)).toEqual(p.steps.map(s=>s.key));
});
it('does not guess success for missing results or connect mismatched explicit IDs', () => {
  const p = projectAgentActivity([user,calls('a'),result('unknown')],false);
  expect(p.steps.map(s=>s.state)).toEqual(['interrupted','success']);
  expect(projectAgentActivity([user,calls('a'),{...result('a'),ok:undefined}],false).steps[0].state).toBe('interrupted');
});
it('keeps business failure authoritative over a successful transport wrapper', () => {
  const p = projectAgentActivity([user,calls('a'),{...result('a'),data:{ok:false,error:'denied'}}],false);
  expect(p.steps[0].state).toBe('failed');
});
it('does not duplicate records if a replay result precedes its declaration', () => {
  expect(projectAgentActivity([user,result('a'),calls('a')],false).steps).toHaveLength(1);
});
it('scopes reused IDs to user turns and ends unfinished calls after a response', () => {
  const p = projectAgentActivity([user,calls('a'),{seq:3,role:'assistant',content:'finished'},
    {...user,seq:4},calls('a')],true);
  expect(p.steps.map(s=>s.state)).toEqual(['interrupted','running']);
  expect(p.steps[0].key).not.toBe(p.steps[1].key);
});
it('retains important results separately and does not repeat their contents in the timeline', () => {
  const messages: ChatMsg[] = [user,{seq:2,role:'assistant',content:'',toolCalls:[
    {id:'p',name:'prepare_repair',args:{}},{id:'s',name:'search_scenes',args:{}},{id:'r',name:'draft',args:{}},
    {id:'a',name:'present_spatial_annotations',args:{}},{id:'q',name:'request_clarification',args:{}},
  ]}, ...[
    ['p','prepare_repair',{kind:'repair_plan.v1',plan_id:'plan-one'}],
    ['s','search_scenes',{count:1,results:[{name:'candidate'}]}],
    ['r','draft',{kind:'batch_repair_draft.v1',candidates:[{name:'scene',path:'/s'}]}],
    ['a','present_spatial_annotations',{annotations:[]}],['q','request_clarification',{}],
  ].map(([id,name,data],n)=>({seq:n+3,role:'tool',content:'',toolCallId:id,toolName:name,ok:true,data} as ChatMsg))];
  const before = JSON.stringify(messages), p = projectAgentActivity(messages,false);
  expect([...p.business.values()].flat().map(s=>s.business)).toEqual(['plan','scenes','receipt','annotation','confirmation']);
  expect([...p.groups.values()].flatMap(groups => groups.flatMap(group => group.steps.map(step => step.name))))
    .toEqual(['prepare_repair', 'search_scenes', 'draft', 'present_spatial_annotations', 'request_clarification']);
  expect(JSON.stringify(messages)).toBe(before);
});
it('keeps a blocked plan on the original tool row and projects its card before the reply', () => {
  const declaration: ChatMsg = { seq: 2, role: 'assistant', content: '', toolCalls: [{ id: 'p', name: 'prepare_repair', args: {} }] };
  const plan = { ...result('p'), toolName: 'prepare_repair', data: { kind: 'repair_plan.v1', plan_id: 'p', status: 'BLOCKED' } };
  const active = projectAgentActivity([user, declaration], true);
  const received = projectAgentActivity([user, declaration, plan], true);
  expect(received.groups.get(1)?.[0].steps[0]).toMatchObject({
    key: active.steps[0].key, summary: '计划受阻',
  });
  expect(received.business.get(2)?.[0].business).toBe('plan');
});
it('projects only the registered fine-tune tools as actionable drafts', () => {
  const data = {
    kind: 'sr_fine_tune_draft.v1', mode: 'auto', scene_id: 'pan', revision: 'rev',
    region: { center: [32, 33], viewport: [0, 0, 64, 64] },
    params: { brightness: 18, sharpness: 3, contrast: -6 },
  };
  const ready: ChatMsg = { ...result('tune'), toolName: 'auto_tune_sr_result', data };
  const messages = [user, ready, { ...result('other'), data }];
  const projection = projectAgentActivity(messages, false);
  expect(projection.business.get(1)?.[0].business).toBe('fine-tune');
  expect(projection.steps[0].summary).toBe('调参建议已就绪，待预览确认');
  expect(projection.business.has(2)).toBe(false);
});
it('reports inspection progress by scene position instead of the batch total', () => {
  const page = (cursor: number, count: number, hasMore: boolean): ChatMsg => ({
    seq: null, role: 'tool', content: '', toolName: 'inspect_repair_workspace',
    toolCallId: `qc${cursor}`, ok: true,
    data: { kind: 'repair_inspection.v1', total: 27, cursor, has_more: hasMore,
      items: Array.from({ length: count }, (_, index) => ({ item_id: `i${cursor + index}` })) },
  });
  const call = (id: string): ChatMsg => ({ seq: 2, role: 'assistant', content: '',
    toolCalls: [{ id, name: 'inspect_repair_workspace', args: {} }] });
  expect(projectAgentActivity([user, call('qc0'), page(0, 5, true)], false).steps[0].summary)
    .toBe('5/27 景…');
  expect(projectAgentActivity([user, call('qc25'), page(25, 2, false)], false).steps[0].summary)
    .toBe('27/27 景');
});
it('keeps separate reports for repeated inspections and preserves rows from an unfinished run', () => {
  const page = (seq: number, cursor: number, name: string): ChatMsg => ({
    seq, role: 'tool', content: '', ok: true, toolName: 'inspect_repair_workspace',
    data: { kind: 'repair_inspection.v1', total: 2, cursor, has_more: cursor === 0,
      scope: 'workspace', detection_method: 'smart', tone_weight: false, items: [{ name }] },
  });
  const messages = [user, page(2, 0, 'A'), page(3, 1, 'B'), page(4, 0, 'C')];
  const report = (sending: boolean) => [...projectAgentActivity(messages, sending).business.values()]
    .flat().map(step => step.inspection);
  expect(report(true)).toMatchObject([{ partial: false, items: [{ name: 'A' }, { name: 'B' }] }]);
  expect(report(false)).toMatchObject([
    { partial: false, items: [{ name: 'A' }, { name: 'B' }] },
    { partial: true, items: [{ name: 'C' }], total: 2, detection_method: 'smart', tone_weight: false },
  ]);
  messages.push(page(5, 1, 'D'));
  expect(report(false)[1]).toMatchObject({ partial: false, items: [{ name: 'C' }, { name: 'D' }] });
});
it('shows the business counts returned by a batch status query', () => {
  const query: ChatMsg = { ...result('q'), toolName: 'query_batch_repair',
    data: { counts: { failed: 3, total: 27 }, quality: { waiting_scenes: 2 }, active_jobs_total: 4 } };
  expect(projectAgentActivity([user, query], false).steps[0]).toMatchObject({
    state: 'success', label: '查询修复进度', summary: '3 景失败 · 2 景待人工验收 · 4 个作业进行中',
  });
});
it('keeps failed searches visible and groups across tool-only assistant messages', () => {
  const a = calls('a'), b = {...calls('b'),seq:4};
  expect(projectAgentActivity([user,a,result('a'),b,result('b')],false).groups.size).toBe(1);
  expect(projectAgentActivity([user,a,result('a'),{seq:4,role:'assistant',content:'explanation'},b,result('b')],false).groups.size).toBe(2);
  const p=projectAgentActivity([user,{...a,toolCalls:[{id:'a',name:'search_scenes',args:{}}]},
    {...result('a',false),toolName:'search_scenes'}],false);
  expect(p.steps[0].business).toBeNull(); expect(p.steps[0].state).toBe('failed');
});
