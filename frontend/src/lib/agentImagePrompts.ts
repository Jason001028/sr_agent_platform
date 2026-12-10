import type { ViewerRec } from '../stores/viewer';
import { normDir, pathLeafOf } from '../stores/queue';
import { analysisPairReason } from './compareCapabilities';
import { importType } from './importTypes';

type PromptImage = Pick<ViewerRec,
  'id' | 'name' | 'verifiedFileName' | 'sceneDir' | 'lqPath' | 'sceneId' | 'stageKind' | 'stageLabel' |
  'resolvedSuffix' | 'viewerRole' | 'tourIdentity' | 'W' | 'H' | 'card' | 'pending' | 'pendingError'>;

interface ImagePrompt {
  label: string;
  text: string;
}

function directory(image: PromptImage): string {
  // FileList groups by this same key after applying the store's display order.
  return normDir(image.sceneDir || image.lqPath || '');
}

function imageType(image: PromptImage) {
  const name = image.verifiedFileName ?? image.name;
  const kind = image.stageKind ?? image.card?.meta.stageKind;
  return importType(name, directory(image), kind, image.resolvedSuffix ?? image.card?.meta.stageSuffix);
}

function band(image: PromptImage): 'PAN' | 'MSS' | undefined {
  const sensor = image.card?.row.sensor?.toUpperCase();
  if (sensor === 'PAN' || sensor === 'MSS') return sensor;
  for (const name of [image.verifiedFileName ?? image.name, pathLeafOf(directory(image))]) {
    const match = /(?:^|[_\s])(PAN|MSS)(?=[_.\s]|$)/i.exec(name);
    if (match) return match[1].toUpperCase() === 'PAN' ? 'PAN' : 'MSS';
  }
}

function canCompare(active: PromptImage, image: PromptImage): boolean {
  if (image.id === active.id || image.pending || image.pendingError || image.viewerRole === 'other'
    || !active.sceneId || !image.sceneId || active.sceneId === image.sceneId) return false;
  const aBand = band(active), bBand = band(image);
  if (aBand && bBand && aBand !== bBand) return false;
  const aSequence = active.tourIdentity?.sequence, bSequence = image.tourIdentity?.sequence;
  if (aSequence && bSequence && aSequence !== bSequence) return false;
  // Discovered cards can identify a real file before its dimensions are loaded.
  return !(image.W > 0 && image.H > 0 && analysisPairReason(active, image));
}

export function agentImagePrompts(active: PromptImage, ordered: readonly PromptImage[]): ImagePrompt[] {
  const type = imageType(active);
  if (type === 'mask' || type === 'cloud' || /^(?:cloud|thumb|mask)$/i.test(active.stageLabel ?? '')) return [];

  const activeDir = directory(active);
  const satellite = [active.card?.row.satellite, pathLeafOf(activeDir), active.verifiedFileName ?? active.name]
    .map(value => /^(?:(?:JX)?(GF07)|(?:JL1)?(KF\d{2}))[A-Z0-9]*(?:[_\s.]|$)/i.exec(value ?? ''))
    .find(match => match !== null);
  if (type === 'input' && satellite && band(active) === 'PAN' && active.sceneId) {
    const series = (satellite[1] ?? satellite[2]).toUpperCase();
    return [{
      label: '修复并质检',
      text: `请你开始修复这张${series}图像，最后质检一下修复效果。`,
    }];
  }

  const first = ordered[0];
  const peers = first && activeDir && activeDir === directory(first)
    ? ordered.filter(image => directory(image) === activeDir && canCompare(active, image)).map(imageType)
    : [];
  const hasSr = peers.includes('product');
  const hasNosr = peers.includes('nosr');
  const hasOld = peers.includes('old');
  const dn = '原始 DN 可读且配准后再量化偏移。';

  if (type === 'nosr' && hasSr) return [
    { label: '对比 NOSR 与 SR', text: `对比当前 NOSR 与同组 SR 结果，检查清晰度提升及 DN 偏移。${dn}` },
    { label: '复核修复伪影', text: '在同组 NOSR 与 SR 的对应区域复核边界、纹理和修复伪影，并给出质量验收意见。' },
  ];

  if (type === 'product' || type === 'old') {
    const stage = type === 'old' ? '历史 SR 结果' : 'SR 结果';
    const baseline = hasNosr ? '同组 NOSR' : peers.includes('input') ? '同组原始影像' : '';
    const acceptance = baseline
      ? `用${baseline}复核 DN 一致性。${dn}`
      : '如缺少同景对照或原始 DN，请标明 DN 一致性待核验。';
    return [
      { label: '修复质量验收', text: `对当前 ${stage}进行质量验收，重点检查局部模糊、边界伪影。${acceptance}` },
      ...(baseline ? [{ label: '复核局部 DN', text: `对齐当前 ${stage}与${baseline}的对应区域，复核局部 DN 一致性。${dn}` }] : []),
    ];
  }

  const comparison = hasSr ? 'SR 结果' : hasNosr ? 'NOSR' : hasOld ? '历史 SR 结果' : '';
  if (type === 'input' && comparison) {
    return [
      { label: '检查局部模糊', text: `检查当前影像是否存在局部模糊，结合同组 ${comparison}复核差异，优先保障修复前后 DN 一致性，并给出质量验收意见。${dn}` },
      { label: 'DN 一致性', text: `对齐当前影像与同组 ${comparison}，检查对应区域的局部 DN 偏移。${dn}` },
      { label: hasSr || hasOld ? '复核修复伪影' : '复核纹理差异', text: `对比当前影像与同组 ${comparison}的对应区域，检查边界和纹理差异，指出需要人工复核的区域。` },
    ];
  }

  const subject = type === 'nosr' ? '当前 NOSR 影像' : band(active) === 'MSS' ? '当前 MSS 影像' : '当前影像';
  return [{
    label: '检查局部模糊',
    text: `检查${subject}是否存在局部模糊及其他明显质量问题，并给出修复建议和后续验收要点。如现有信息不足，请说明需要补充的截图或 ROI。`,
  }];
}
