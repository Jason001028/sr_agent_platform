// @vitest-environment jsdom
import { reactive } from 'vue';
import { expect, it, vi } from 'vitest';
import { defaults } from '../agentDemoTimeline';
import { agentStage } from '../agentDemoStage';

const viewer = { renderTick: 0 };
const chat = reactive({ messages: [{role:'user',content:'查看影像'}], activity:{label:''}, sending:false });
vi.mock('../../stores/viewer', () => ({useViewerStore: () => viewer}));
vi.mock('../../stores/chat', () => ({useChatStore: () => chat}));
vi.mock('../demoRecorder', () => ({recorder: () => ({stop() {}}), demoText:(s:string)=>s}));

it.each(['split','cut'] as const)('pauses %s and wakes on events at frozen export time', layout => {
  const cfg = defaults();
  cfg.layout = layout;
  cfg.camera = 'track';
  const stage = agentStage('test',cfg,{});
  try {
    expect(stage.update(0,0)).toBe('frame');
    expect(stage.update(2000,.1)).toBe('wait');
    viewer.renderTick++;
    expect(stage.update(2000,.1)).toBe(layout==='split'?'frame':'wait');
    expect(stage.update(4000,.2)).toBe('wait');
    chat.messages[0].content += '更新';
    expect(stage.update(4000,.2)).toBe('frame');
    cfg.compress = false;
    expect(stage.update(7000,.3)).toBe('frame');
  } finally { stage.close(); }
});
