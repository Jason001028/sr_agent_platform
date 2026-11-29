import type { StageKind } from './stage';

export const IMPORT_TYPES = [
  { key: 'input', label: 'PAN 本体' },
  { key: 'product', label: 'SR 产物' },
  { key: 'nosr', label: 'NOSR' },
  { key: 'old', label: 'old 旧版' },
] as const;
export type ImportType = (typeof IMPORT_TYPES)[number]['key'];
export type ImportFamily = 'GF' | 'KF';
export const IMPORT_TYPES_KEY = 'sr.viewer.importTypes.v1';

export function importFamily(name: string): ImportFamily | null {
  if (/^(?:JX)?GF\d[A-Z0-9]*(?:[_\s.]|$)/i.test(name)) return 'GF';
  if (/^(?:JL\d+)?KF\d[A-Z0-9]*(?:[_\s.]|$)/i.test(name)) return 'KF';
  return null;
}

// An entry point hint only. The resolver verifies the source before siblings are requested.
export const SHORT_IMPORT_TIFF = /^(?:PAN|MSS)(?:_[a-z0-9]+)*\.tiff?$/i;

export function importType(kind: StageKind, suffix?: string | null): ImportType | null {
  if (kind === 'mask') return null;
  if (kind === 'product' && /^old(?:_latest|_2)?$/i.test(suffix ?? '')) return 'old';
  return kind;
}

export function readImportTypes(): ImportType[] | null {
  try {
    const stored: unknown = JSON.parse(localStorage.getItem(IMPORT_TYPES_KEY) ?? 'null');
    if (!Array.isArray(stored)) return null;
    const types = IMPORT_TYPES.filter(({ key }) => stored.includes(key)).map(({ key }) => key);
    return types.length === stored.length && types.length ? types : null;
  } catch { return null; }
}

export function saveImportTypes(types: readonly ImportType[]) {
  try {
    localStorage.setItem(IMPORT_TYPES_KEY, JSON.stringify(types));
    return true;
  } catch { return false; }
}
