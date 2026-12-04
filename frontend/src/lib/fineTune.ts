import { apiUrl, loadSrConfig } from './api';
import { withRequestDeadline } from './signals';
import type { AssetTileStats, PreviewAsset } from './imageOpen';

export type FineTuneParams = { brightness: number; sharpness: number; contrast: number };
interface FineTuneAutoResult {
  recommended: FineTuneParams;
  improved: boolean;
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
export interface FineTuneTarget {
  id: number;
  scene_id: string;
  revision?: string | null;
  center: [number, number];
  polygon?: [number, number][];
}
export interface FineTuneRevision {
  token: string;
  scene_id: string;
  revision: string;
  undo_available: boolean;
  version: string | null;
}
export interface FineTuneMeta extends FineTuneRevision {
  box: [number, number, number, number];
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

async function send(action: string, body: object, signal?: AbortSignal) {
  const response = await fetch(apiUrl(loadSrConfig(), `/api/fine-tune/${action}`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    cache: 'no-store', signal,
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new FineTuneRequestError(typeof failure?.detail === 'string' ? failure.detail : `微调请求失败（${response.status}）`, response.status);
  }
  return response;
}

export async function suggestFineTune(token: string, params: FineTuneParams, signal: AbortSignal): Promise<FineTuneAutoResult> {
  return withRequestDeadline(30_000, async request => {
    try {
      return await (await send('auto-tune', { token, ...params }, request)).json();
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

export async function openFineTune(target: FineTuneTarget) {
  const { id: _id, ...selection } = target;
  const bytes = await (await send('open', selection)).arrayBuffer();
  const metadataLength = new DataView(bytes).getUint32(0, true);
  const meta: FineTuneMeta = JSON.parse(new TextDecoder().decode(new Uint8Array(bytes, 4, metadataLength)));
  const size = meta.box[2] * meta.box[3];
  const offset = 4 + metadataLength;
  if (bytes.byteLength !== offset + 3 * size) throw new Error('原生 DN 预览数据不完整');
  return { meta, pixels: new Uint16Array(bytes, offset, size), flags: new Uint8Array(bytes, offset + size * 2, size) };
}

export async function writeFineTune(token: string, params?: FineTuneParams): Promise<FineTuneRevision & { changed: number | null }> {
  return (await send(params ? 'apply' : 'undo', { token, ...params })).json();
}
