import { apiUrl, loadSrConfig } from './api';
import { withRequestDeadline } from './signals';
import type { AssetTileStats, PreviewAsset } from './imageOpen';

export type FineTuneParams = { brightness: number; sharpness: number; contrast: number;
  sharpScale?: 3 | 7 | 15;
  gamma?: number; midTexture?: number; denoise?: number };
export function advancedValues(p: FineTuneParams) {
  return { gamma: p.gamma ?? 1, midTexture: p.midTexture ?? 0, denoise: p.denoise ?? 0 };
}
export function advancedCount(p: FineTuneParams) {
  const a = advancedValues(p);
  return Number(a.gamma !== 1) + Number(!!a.midTexture) + Number(!!a.denoise);
}
export function advancedLabel(p: FineTuneParams) {
  const a = advancedValues(p);
  const percent = (n: number) => (n > 0 ? '+' : '') + n + '%';
  const scale = p.sharpScale ?? 3;
  return 'Gamma ' + a.gamma.toFixed(2) + '　中频纹理 ' + percent(a.midTexture) + '　噪声抑制 ' + percent(a.denoise)
    + (scale === 3 ? '' : `　作用尺度 ${scale}×${scale}`);
}
export type FineTuneBlock = { center: [number, number]; polygon: [number, number][] };
interface FineTuneAutoResult {
  alternatives?: FineTuneParams[];
  aligned?: FineTuneBlock;
  recommended: FineTuneParams;
  improved: boolean;
  message?: string;
  sample_pixels: number;
  windows: number;
}
export type FineTuneCompareVersion = 'before' | 'after';
export interface FineTunePair {
  available: true;
  revision: string;
  version: string;
  before: PreviewAsset;
  after: PreviewAsset;
}
export interface FineTuneOpenTarget {
  id: number;
  scene_id: string;
  revision?: string | null;
  center: [number, number];
  polygon?: [number, number][];
  compression_block?: true;
}
export interface FineTuneTarget extends FineTuneOpenTarget {
  viewport: [number, number, number, number];
}
export interface FineTuneDraft {
  kind: 'sr_fine_tune_draft.v1';
  scene_id: string;
  revision: string;
  region: Pick<FineTuneTarget, 'center' | 'viewport' | 'polygon'>;
  params: FineTuneParams;
  mode: 'manual' | 'auto';
  improved?: boolean;
  windows?: number;
}

export function fineTuneDraftData(value: unknown): FineTuneDraft | null {
  if (!value || typeof value !== 'object') return null;
  const draft = value as Partial<FineTuneDraft>;
  const { params, region } = draft;
  const points = (coordinates: unknown, size: number) => Array.isArray(coordinates)
    && coordinates.length === size && coordinates.every(value => Number.isInteger(value) && value >= 0);
  if (draft.kind !== 'sr_fine_tune_draft.v1' || typeof draft.scene_id !== 'string' || !draft.scene_id
      || typeof draft.revision !== 'string' || !draft.revision || !params || !region
      || !points(region.center, 2) || !points(region.viewport, 4)
      || (draft.mode !== 'manual' && draft.mode !== 'auto')
      || (region.polygon !== undefined && (!Array.isArray(region.polygon) || region.polygon.length < 3
        || region.polygon.length > 512 || !region.polygon.every(point => points(point, 2))))) return null;
  const { brightness, sharpness, contrast } = params;
  if (![brightness, sharpness, contrast].every(Number.isInteger) || Math.abs(brightness) > 65535
      || Math.abs(sharpness) > 100 || Math.abs(contrast) > 100) return null;
  return draft as FineTuneDraft;
}
export interface FineTuneRevision {
  token: string;
  scene_id: string;
  revision: string;
  undo_available: boolean;
  version: string | null;
}
export interface ComparisonView {
  layout: 'pair' | 'split';
  linked: boolean;
  divider: number;
  views: { zoom: number; x: number; y: number }[];
}
export interface FineTuneMeta extends FineTuneRevision {
  multiScale?: boolean;
  residualBrush?: boolean;
  image_name?: string;
  box: [number, number, number, number];
  rectangle?: boolean;
  region: [number, number, number, number];
  pivot: number;
  black: number;
  white: number;
  nodata: number | null;
  upper: number;
  count: number;
  mask_complete?: boolean;
  brightness_step: number;
}

export class FineTuneRequestError extends Error {
  constructor(message: string, readonly status: number) { super(message); }
}

export async function send(action: string, body: object, signal?: AbortSignal) {
  const path = `/api/fine-tune/${action}`;
  const response = await fetch(apiUrl(loadSrConfig(), path), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    cache: 'no-store', signal,
  });
  const autoTune = action === 'auto-tune' || action === 'auto-tune/availability';
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    const detail = typeof failure?.detail === 'string' ? failure.detail : '';
    if (autoTune && (response.status === 405 || /method not allowed/i.test(detail || response.statusText))) {
      const redirect = response.redirected ? '，请求经过重定向' : '';
      throw new FineTuneRequestError(
        `智能调参接口拒绝 POST（HTTP ${response.status}，${path}${redirect}）。请核对前后端发布版本和 API 反代。`,
        response.status,
      );
    }
    throw new FineTuneRequestError(detail || (autoTune
      ? `智能调参接口请求失败（HTTP ${response.status}，POST ${path}）`
      : `微调请求失败（${response.status}）`), response.status);
  }
  if (autoTune && !response.headers.get('content-type')?.includes('application/json')) {
    throw new FineTuneRequestError(
      `智能调参接口未返回 JSON（HTTP ${response.status}，POST ${path}）。请核对 API 反代。`, response.status,
    );
  }
  return response;
}

export async function suggestFineTune(token: string, params: FineTuneParams, signal: AbortSignal, options?: { block?: FineTuneBlock; smart: boolean; neighbors: FineTuneBlock[] }, searchScales = false): Promise<FineTuneAutoResult> {
  return withRequestDeadline(30_000, async request => {
    try {
      return await (await send('auto-tune', { token, ...params, ...options, searchScales, adaptive: options ? true : undefined }, request)).json();
    } catch (error) {
      if (request.reason?.name === 'TimeoutError') throw new Error('智能调参等待超时，可重试或继续手动微调');
      throw error;
    }
  }, signal);
}

export async function checkFineTuneReference(token: string, signal: AbortSignal) {
  await withRequestDeadline(12_000, async request => {
    try {
      await send('auto-tune/availability', { token }, request);
    } catch (error) {
      if (request.reason?.name === 'TimeoutError') throw new Error('参考影像核对超时，可继续手动微调');
      throw error;
    }
  }, signal);
}

export async function fineTuneEligible(scene_id: string, revision: string | null | undefined, signal: AbortSignal) {
  const response = await send('eligibility', { scene_id, revision }, signal);
  return (await response.json()).eligible === true;
}

export async function fineTuneCompare(scene_id: string, revision: string, signal: AbortSignal): Promise<FineTunePair | { available: false }>;
export async function fineTuneCompare(scene_id: string, revision: string, signal: AbortSignal, probe: true): Promise<{ available: boolean }>;
export async function fineTuneCompare(scene_id: string, revision: string, signal: AbortSignal, probe = false) {
  return (await send('compare', { scene_id, revision, probe }, signal)).json();
}

/** Freeze the DN mapping to the formal result's sampled histogram for both versions. */
export function fineTuneCompareDisplay(mode: string, stats: AssetTileStats): string {
  if (mode.startsWith('window:')) return mode;
  let [low, high] = stats.bounds;
  if (mode === 'linear2' && stats.state !== 'low-confidence' && stats.p98 > stats.p2) {
    [low, high] = [stats.p2, stats.p98];
  }
  if (!(high > low)) [low, high] = [0, 65535];
  const points: number[] = [];
  if (mode === 'equal' && stats.state !== 'low-confidence' && stats.total && stats.hist.length) {
    let bin = 0, cumulative = 0;
    for (let i = 0; i <= 63; i++) {
      const x = i / 63;
      const end = Math.floor(x * stats.hist.length);
      while (bin < end) cumulative += stats.hist[bin++];
      points.push(x, Math.min(1, cumulative / stats.total));
    }
  } else if (mode === 'sqrt' || mode === 'log') {
    for (let i = 0; i <= 63; i++) {
      const x = i / 63;
      points.push(x, mode === 'sqrt' ? Math.sqrt(x) : Math.log2(1 + x));
    }
  }
  return 'window:' + [low, high, ...points].map(value => (value || 0).toExponential(11)).join(':');
}

export async function openFineTune({ scene_id, revision, center, polygon, compression_block }: FineTuneOpenTarget, token?: string, signal?: AbortSignal) {
  const selection = { scene_id, revision, center, polygon, compression_block, token };
  const bytes = await (await send('open', selection, signal)).arrayBuffer();
  const metadataLength = new DataView(bytes).getUint32(0, true);
  const meta: FineTuneMeta = JSON.parse(new TextDecoder().decode(new Uint8Array(bytes, 4, metadataLength)));
  if (compression_block && meta.mask_complete !== true) {
    throw new Error('服务端未返回完整压缩块，已停止修复。请检查服务端版本。');
  }
  const size = meta.box[2] * meta.box[3];
  const offset = 4 + metadataLength;
  if (bytes.byteLength !== offset + 3 * size) throw new Error('原生 DN 预览数据不完整');
  return { meta, pixels: new Uint16Array(bytes, offset, size), flags: new Uint8Array(bytes, offset + size * 2, size) };
}

export async function writeFineTune(token: string, params?: FineTuneParams, blocks?: FineTuneBlock[]): Promise<FineTuneRevision & { changed: number | null }> {
  if (blocks?.length && 'block_id' in blocks[0]) return (await send('apply-blocks', { token, blocks })).json();
  return (await send(params ? (blocks ? 'apply-blocks' : 'apply') : 'undo', { token, ...params, blocks })).json();
}

export async function checkQuality(token:string, revision:string, candidates:string[]) {
  await send('quality-check',{token,revision,candidates});
}

export interface StagedBlock {
  scene_id: string;
  revision: string;
  region: FineTuneMeta['region'];
  block: FineTuneBlock;
  neighbors: FineTuneBlock[];
  params: FineTuneParams;
  regions: RestoreRegion[];
  smart: boolean;
  confirm: boolean;
}

// Candidates belong to a short-lived session. Rebuild them together from saved settings.
export async function prepareStagedBlocks(id: number, entries: StagedBlock[]) {
  const first = entries[0];
  const { meta } = await openFineTune({ id, scene_id: first.scene_id, revision: first.revision,
    compression_block: true, ...first.block });
  const blocks = [];
  const signal = new AbortController().signal;
  for (const entry of entries) {
    const { block, params, regions, smart, confirm, neighbors } = entry;
    if (meta.revision !== entry.revision || first.scene_id !== entry.scene_id)
      throw new Error('影像版本已变化，请重新微调');
    const settings = { ...params, ...(regions.length ? { regions } : {}) };
    let candidate;
    if (smart || advancedCount(params) || regions.length) {
      const { result } = await previewEdges(meta.token, settings, [block], confirm, signal, neighbors, block, smart);
      if (result.reports.some(r => r.invalid) || !result.changed) throw new Error('暂存预览无效，请重新检查该块');
      candidate = result.candidate;
    }
    blocks.push({ ...block, ...settings, block_id: String(blocks.length + 1), edge_compensation: smart, candidate });
  }
  return { token: meta.token, blocks };
}

export type RestoreRegion = { x:number; y:number; width:number; height:number; strength:number; padding:number };
export type RestoreStats = { core:number; padding:number; missing:number; before:number; after:number; algorithm:string };
export function restoreNote(list?:RestoreRegion[], stats?:RestoreStats){
  if(!list?.length || !stats) return '';
  return ' · 局部还原 '+list.length+' 处 · 边界残差融合 '+stats.algorithm+' · 核心 '+stats.core+' px · 外围 '+stats.padding+' px '+list.map(r=>
    '('+r.x+','+r.y+') '+r.width+'×'+r.height+' '+r.strength+'% 过渡 '+r.padding+' px').join(' / ');
}
export interface EdgeReport {
  local?: RestoreStats;
  clipped?: number;
  disabled?: boolean;
  restored?: number;
  bands: unknown[];
  high: number[];
  medium: number[];
  references: Record<string, number>;
  failed?: boolean;
  skipped?: boolean;
  invalid?: boolean;
}
export interface EdgeResult {
  candidate: string;
  reports: EdgeReport[];
  changed: number;
}

export async function previewEdges(token: string, params: FineTuneParams, blocks: FineTuneBlock[],
  confirm: boolean, signal: AbortSignal, neighbors?: FineTuneBlock[], block?: FineTuneBlock, edge_compensation = true) {
  const data = await (await send('edge-preview', { token, ...params, edge_compensation, blocks, confirm, neighbors, block }, signal)).arrayBuffer();
  const end = 4 + new DataView(data).getUint32(0, true);
  const result: EdgeResult = JSON.parse(new TextDecoder().decode(new Uint8Array(data, 4, end - 4)));
  return { result, patch: new Uint16Array(data, end) };
}
