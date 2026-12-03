import { apiUrl, loadSrConfig } from './api';

export interface GpuSample {
  uuid: string;
  name: string;
  index: number;
  total_bytes: number;
  used_bytes: number;
  sr_bytes: number;
  agent_bytes: number;
  other_bytes: number;
  free_bytes: number;
  process_complete: boolean;
}

export interface GpuNode {
  node: string;
  state: 'ok' | 'partial' | 'no_gpu' | 'unavailable';
  sampled_at: number | null;
  agent_configured: boolean;
  gpus: GpuSample[];
  source?: 'nvidia-smi';
  reason?: 'nvidia_smi_missing' | 'gpu_query_failed';
}

export interface GpuTelemetrySnapshot {
  sampled_at: number;
  nodes: GpuNode[];
  agent_node: string | null;
  sr_attribution_known: boolean;
}

export async function fetchGpuTelemetry(signal: AbortSignal): Promise<GpuTelemetrySnapshot> {
  const response = await fetch(apiUrl(loadSrConfig(), '/api/telemetry/gpus'), { signal, cache: 'no-store' });
  if (!response.ok) throw new Error(`GPU telemetry HTTP ${response.status}`);
  return response.json();
}

export function memoryGB(bytes: number | undefined, decimal = true): string {
  if (bytes === undefined) return '—';
  const value = bytes / 1024 ** 3;
  return value.toFixed(decimal || Math.abs(value - Math.round(value)) > 0.05 ? 1 : 0);
}
