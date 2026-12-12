// @vitest-environment node
import { expect, it } from 'vitest';
import {
  MISSING_WATER_PROFILE_TITLE, autoDrawBlockedMessage, messageGroupLabel, missingMaskMessage,
  missingProfileDetail, missingSceneMessage, missingWaterProfileMessage, morphologyStagesMessage,
  unlinkedImageMessage, waterProfileMessageId,
} from '../messageCenter';

function missing(reason?: string) {
  const error = new Error('仅修复水面不可用：缺少适用且经验证的 MSS 执行 Profile');
  if (reason) Object.assign(error, { reason });
  return error;
}

it('recognizes the structured execution profile reason', () => {
  expect(missingProfileDetail(missing('execution_profile'))).toContain('Profile');
});

it('recognizes the missing-profile wording without a reason code', () => {
  expect(missingProfileDetail(missing())).toContain('MSS 执行 Profile');
});

it('does not classify other water failures as a missing profile', () => {
  expect(missingProfileDetail(new Error('仅修复水面不可用：PAN 水体掩码未对齐'))).toBeNull();
  expect(missingProfileDetail(new Error('仅修复水面不可用：找不到成对的精确同景 MSS TIFF / XML'))).toBeNull();
  expect(missingProfileDetail(null)).toBeNull();
});

it('builds one stable record per image group', () => {
  const detail = '缺少适用且经验证的 MSS 执行 Profile';
  const a = missingWaterProfileMessage({ groupKey: 'scene-02', groupLabel: '影像组 02', detail });
  const b = missingWaterProfileMessage({ groupKey: 'scene-02', groupLabel: '影像组 02' });
  expect(a.id).toBe(b.id);
  expect(a.id).toBe(waterProfileMessageId('scene-02'));
  expect(a.title).toBe(MISSING_WATER_PROFILE_TITLE);
  expect(a.groupLabel).toBe('影像组 02');
  expect(a.reason).toBe(detail);
  expect(a.nextStep).toContain('Profile');
  expect(missingWaterProfileMessage({ groupKey: 'scene-03', groupLabel: '影像组 03' }).id)
    .not.toBe(a.id);
});

it('labels a group by ordinal, falling back to the directory leaf', () => {
  expect(messageGroupLabel('production:SCENE_A', 2)).toBe('影像组 02');
  expect(messageGroupLabel('/DiskArray/GSHC2IMPS/a/b', 0)).toBe('b');
  expect(messageGroupLabel('', 0)).toBe('当前影像');
});

it('dedupes automatic-draw guidance by group and reason', () => {
  const input = {
    groupKey: 'production:SCENE_A', groupLabel: '影像组 02',
    title: '请先完成原图精检', reason: '当前差异结果来自智能比较，需要先完成原图精检。',
    nextStep: '在候选清单里完成原图精检后重试。',
    action: { kind: 'diff-candidates' as const, label: '完成原图精检', value: 'refine' },
  };
  const a = autoDrawBlockedMessage(input);
  const b = autoDrawBlockedMessage({ ...input, title: '请先完成差异定位' });
  expect(a.id).toBe('auto-draw:production:SCENE_A:请先完成原图精检');
  expect(a.prompt).toBe(true);
  expect(a.promptText).toBe('本次绘制未开始');
  expect(a.actions).toEqual([{ kind: 'diff-candidates', label: '完成原图精检', value: 'refine' }]);
  expect(b.id).not.toBe(a.id);
});

it('keeps the unlinked JPG long text in the detail and uses the image name as group', () => {
  const draft = unlinkedImageMessage({
    groupKey: 'PAN_001.jpg', name: 'PAN_001.jpg', reason: '后端原话', hint: '长说明',
  });
  expect(draft.title).toBe('未关联盘阵目录');
  expect(draft.groupLabel).toBe('PAN_001.jpg');
  expect(draft.promptText).toBe('');
  expect(draft.detail).toEqual({ body: '后端原话', hint: '长说明', raw: '' });
  expect(draft.actions).toEqual([{ kind: 'scene-library', label: '去场景库' }]);
});

it('merges submit-SR and mask-write missing scenes under one no-scene record', () => {
  const submit = missingSceneMessage({
    groupKey: 'local:a.tif', groupLabel: 'a.tif', trigger: 'submit', recId: 7, canLink: true,
  });
  const mask = missingSceneMessage({
    groupKey: 'local:a.tif', groupLabel: 'a.tif', trigger: 'mask', recId: 7, canLink: true,
  });
  expect(submit.id).toBe(mask.id);
  expect(submit.reason).toContain('提交 SR');
  expect(mask.reason).toContain('掩码');
  expect(submit.actions.map(action => action.kind)).toEqual(['scene-library', 'link-source']);
  expect(submit.actions[1].value).toBe('7');
  expect(missingSceneMessage({
    groupKey: 'x', groupLabel: 'x', trigger: 'mask', canLink: false,
  }).actions.map(action => action.kind)).toEqual(['scene-library']);
});

it('records missing mask regions without opening the central prompt', () => {
  const draft = missingMaskMessage({ groupKey: 'a', groupLabel: '影像组 02', trigger: 'write' });
  expect(draft.title).toBe('缺少掩码区域');
  expect(draft.prompt).toBe(false);
  expect(draft.actions).toEqual([{ kind: 'draw-mask', label: '开始绘制' }]);
  expect(draft.reason).toContain('写入掩码');
});

it('builds one morphology stage card per image group without opening the prompt', () => {
  const stages = {
    parameters: { threshold: 0.19, openKernel: 5, closeKernel: 7, minAreaPx: 256 },
    raw: { components: 12, pixels: 18432 },
    opened: { components: 9, pixels: 17900 },
    closed: { components: 4, pixels: 19100 },
    final: { components: 2, pixels: 18600 },
  };
  const draft = morphologyStagesMessage({ groupKey: 'scene-02', groupLabel: '影像组 02', stages });
  expect(draft.id).toBe('morphology:scene-02');
  expect(draft.title).toBe('形态学阶段');
  expect(draft.prompt).toBe(false);
  expect(draft.reason).toContain('12 块 → 开 9 块 → 闭 4 块 → 最终 2 块');
  expect(draft.detail?.body).toContain('开运算后：9 块');
  expect(draft.detail?.raw).toContain('"minAreaPx": 256');
});
