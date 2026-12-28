import { gfProductionImageLabel, type StageKind } from './stage';

export const IMPORT_TYPES = [
  { key: 'input', label: '原图（本体）', description: '场景的原始输入影像' },
  { key: 'product', label: 'SR 产物', description: '当前超分结果' },
  { key: 'nosr', label: 'NOSR', description: '未超分对照影像' },
  { key: 'ori', label: 'ori', description: 'KF 系列为 MTFC 处理前的影像，可能已经超分' },
  { key: 'cloud', label: 'cloud', description: '匹配 cloud 命名的伴随影像' },
  { key: 'mask', label: '掩码', description: '场景关联的掩码文件' },
  { key: 'old', label: 'old 旧版', description: '旧版超分结果' },
] as const;
export type ImportType = (typeof IMPORT_TYPES)[number]['key'];
export type ImportFamily = 'GF' | 'KF';
export const IMPORT_SERIALS = [
  { key: 'production', label: '生产序列号', description: '符合生产序列号格式' },
  { key: 'nonProduction', label: '非生产序列号', description: '其他命名格式' },
] as const;
export type ImportSerial = (typeof IMPORT_SERIALS)[number]['key'];
export interface ImportSelection { types: ImportType[]; serials: ImportSerial[] }
export const IMPORT_TYPES_KEY = 'sr.viewer.importTypes.v1';

export function importFamily(name: string): ImportFamily | null {
  if (/^(?:JX)?GF\d[A-Z0-9]*(?:[_\s.]|$)/i.test(name)) return 'GF';
  if (/^(?:JL\d+)?KF\d[A-Z0-9]*(?:[_\s.]|$)/i.test(name)) return 'KF';
  return null;
}

// An entry point hint only. The resolver verifies the source before siblings are requested.
export const SHORT_IMPORT_TIFF = /^(?:(?:PAN|MSS)(?:_[a-z0-9]+)*|ori|cloud)\.tiff?$/i;

export function cardFileName(name: string, kind?: StageKind | null, sceneDir?: string | null): string {
  if (importFamily(name) !== 'GF' || !/_PAN\.tiff?$/i.test(name)) return name;
  // Local TIFFs and restored discovery cards may not have a resolved stage yet.
  if (kind == null || kind === 'input') return 'PAN.tif';
  return kind === 'product' && gfProductionImageLabel(name, sceneDir) === '最终产物' ? 'PAN.tif' : name;
}

export function importSerial(name: string): ImportSerial {
  const fields = name.replace(/\.tiff?$/i, '').split(/[_\s]+/);
  const [, sensor, time, task, segment, scene, run, level, product] = fields;
  return importFamily(fields[0]) && /^[a-z][a-z0-9]*$/i.test(sensor ?? '')
    && /^\d{14}$/.test(time ?? '') && /^\d{9}$/.test(task ?? '')
    && /^\d{3}$/.test(segment ?? '') && /^\d{4}$/.test(scene ?? '')
    && /^\d{3}$/.test(run ?? '') && /^L\d+$/i.test(level ?? '') && /^(PAN|MSS)$/i.test(product ?? '')
    ? 'production' : 'nonProduction';
}

export function importType(name: string, directory: string, kind?: StageKind | null, suffix?: string | null): ImportType | null {
  const stem = name.replace(/\.tiff?$/i, '').toLowerCase();
  const scene = directory.split(/[\\/]/).filter(Boolean).at(-1)?.toLowerCase();
  if (kind === 'mask' || stem === 'pan_mask' || (scene && [scene + '_mask', scene + '_pan_mask'].includes(stem))) {
    return 'mask';
  }
  if (stem === 'pan_ori') return scene && importFamily(scene) === 'KF' ? 'ori' : 'nosr';
  if (kind === 'input') return 'input';
  const aux = /^(?:(.+)[_-])?(ori|cloud)$/.exec(stem);
  if (aux && (!aux[1] || aux[1] === scene || aux[1] === `${scene}_pan` || /^(pan|mss)$/.test(aux[1]))) {
    return aux[2] === 'ori' ? 'ori' : 'cloud';
  }
  if (kind === 'product' && /^old(?:_latest|_2)?$/i.test(suffix ?? '')) return 'old';
  return kind ?? null;
}

export function readImportTypes(): ImportSelection | null {
  try {
    const stored = JSON.parse(localStorage.getItem(IMPORT_TYPES_KEY) ?? 'null');
    const allSerials = IMPORT_SERIALS.map(({ key }) => key);
    const rawTypes: unknown = Array.isArray(stored) ? stored : stored?.types;
    const rawSerials: unknown = Array.isArray(stored) ? allSerials : stored?.serials;
    if (!Array.isArray(rawTypes) || !Array.isArray(rawSerials)) return null;
    const types = IMPORT_TYPES.map(({ key }) => key).filter(key => rawTypes.includes(key));
    const serials = allSerials.filter(key => rawSerials.includes(key));
    return types.length && types.length === rawTypes.length && serials.length && serials.length === rawSerials.length
      ? { types, serials } : null;
  } catch { return null; }
}

export function saveImportTypes(selection: ImportSelection) {
  try {
    localStorage.setItem(IMPORT_TYPES_KEY, JSON.stringify(selection));
    return true;
  } catch { return false; }
}
