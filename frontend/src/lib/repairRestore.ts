import { apiUrl, loadSrConfig } from './api';

/** Read-only answer for the Viewer entry: can the current body be restored? */
export interface RepairRestoreState {
  available: boolean;
  mtfc_added?: boolean;
  reason?: string;
  body?: string;
  backup?: string;
  receipt?: string;
  archive?: string;
  revision?: string;
}

export interface RepairRestoreResult {
  mtfc_reverted?: boolean;
  body: string;
  backup: string;
  archive: string;
  receipt: string;
  revision: string;
  scene_id: string;
}

async function send(action: 'eligibility' | 'apply', scene_id: string, revision: string,
  signal?: AbortSignal) {
  const path = `/api/repair-restore/${action}`;
  const response = await fetch(apiUrl(loadSrConfig(), path), {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ scene_id, revision }), cache: 'no-store', signal,
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    const detail = typeof failure?.detail === 'string' ? failure.detail : '';
    throw new Error(detail || `恢复现场请求失败（${response.status}）`);
  }
  return response;
}

export async function repairRestoreEligible(scene_id: string, revision: string, signal: AbortSignal) {
  return (await (await send('eligibility', scene_id, revision, signal)).json()) as RepairRestoreState;
}

export async function applyRepairRestore(scene_id: string, revision: string, signal?: AbortSignal) {
  return (await (await send('apply', scene_id, revision, signal)).json()) as RepairRestoreResult;
}
