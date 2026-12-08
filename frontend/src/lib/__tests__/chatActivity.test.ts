import { describe, expect, it } from 'vitest';
import { advanceActivity, startActivity } from '../chatActivity';

describe('execution activity', () => {
  it.each([
    ['inspect_gf_repair_context', '正在核对 GF 修复条件', '正在整理 GF 体检结果'],
    ['get_repair_item', '正在读取修复项与回检记录', '正在整理本景修复结果'],
  ])('uses dedicated activity feedback for %s', (name, running, complete) => {
    const state = advanceActivity(startActivity(), { type: 'tool_call', name, args: {} });
    expect(state.label).toBe(running);
    expect(advanceActivity(state, { type: 'tool_result', name, ok: true, data: {}, error: null }).label)
      .toBe(complete);
  });

  it('distinguishes model resource admission from waiting for the provider', () => {
    const queued = advanceActivity(startActivity(), { type: 'model_wait', phase: 'queued' });
    expect(queued.label).toBe('等待模型资源');
    const dispatched = advanceActivity(queued, { type: 'model_wait', phase: 'response' });
    expect(dispatched.label).toBe('等待模型响应');
    expect(advanceActivity(dispatched, { type: 'token', delta: '结果' }).label).toBe('正在整理回答');
  });
  it('uses only frozen attachment and region facts for the initial label', () => {
    expect(startActivity().label).toBe('正在分析任务');
    expect(startActivity(true).label).toBe('正在分析影像内容');
    expect(startActivity(true, true).label).toBe('正在分析选中区域');
  });
  it('tracks search, result analysis and answer without exposing reasoning', () => {
    let s = startActivity();
    s = advanceActivity(s, { type: 'tool_call', id: '1', name: 'search_scenes', args: {} });
    expect(s.label).toBe('正在检索匹配场景');
    s = advanceActivity(s, { type: 'tool_result', id: '1', name: 'search_scenes', ok: true, data: {}, error: null });
    expect(s.label).toBe('正在结合检索结果分析');
    s = advanceActivity(s, { type: 'llm_phase', phase: 'thinking' });
    expect(advanceActivity(s, { type: 'reasoning', delta: 'private thought' })).toBe(s);
    s = advanceActivity(s, { type: 'token', delta: 'answer' });
    expect(s.label).toBe('正在整理回答');
  });
  it('retains outstanding calls by ID and deduplicates announcements', () => {
    const call = { type: 'tool_call' as const, id: 'a', name: 'sr_job_status', args: {} };
    let s = advanceActivity(startActivity(), call);
    expect(advanceActivity(s, call)).toBe(s);
    s = advanceActivity(s, { ...call, id: 'b' });
    expect(s.label).toBe('正在执行 2 项工具操作');
    s = advanceActivity(s, { type: 'tool_result', id: 'a', name: call.name, ok: false, data: null, error: 'failure' });
    expect(s.label).toBe('正在查询超分任务状态');
    s = advanceActivity(s, { type: 'tool_result', id: 'b', name: call.name, ok: false, data: null, error: 'failure' });
    expect(s.label).toBe('正在分析工具失败原因');
  });
  it('does not describe an unfinished SR operation as successful', () => {
    let s = advanceActivity(startActivity(), { type: 'tool_call', name: 'run_sr', args: {} });
    expect(s.label).toBe('正在向执行器提交作业');
    s = advanceActivity(s, { type: 'turn_done', content: '', error: 'disconnected' });
    expect(s.label).toBe('本次处理异常中止');
    expect(s.pending).toEqual([]);
    expect(advanceActivity(s, { type: 'token', delta: 'late' })).toBe(s);
    expect(startActivity().terminal).toBe(false);
  });
  it('clears terminal success and uses a neutral fallback for unknown tools', () => {
    let s = advanceActivity(startActivity(), { type: 'tool_call', name: 'custom', args: {} });
    expect(s.label).toBe('正在执行工具操作');
    s = advanceActivity(s, { type: 'turn_done', content: 'done', error: null });
    expect(s.label).toBe('');
    expect(s.terminal).toBe(true);
  });
});
