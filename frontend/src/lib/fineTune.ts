import { apiUrl, loadSrConfig } from './api';

export type FineTuneParams = { brightness: number; sharpness: number; contrast: number };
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
  brightness_step: number;
}

async function send(action: string, body: object, signal?: AbortSignal) {
  const response = await fetch(apiUrl(loadSrConfig(), `/api/fine-tune/${action}`), {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    cache: 'no-store', signal,
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new Error(typeof failure?.detail === 'string' ? failure.detail : `微调请求失败（${response.status}）`);
  }
  return response;
}

export async function fineTuneEligible(scene_id: string, revision: string | null | undefined, signal: AbortSignal) {
  const response = await send('eligibility', { scene_id, revision }, signal);
  return (await response.json()).eligible === true;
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
