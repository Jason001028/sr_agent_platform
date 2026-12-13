export const CORRUPTION_LABELS = {
  rectangle: '矩形缺损', horizontal_line: '水平亮线', vertical_line: '垂直亮线',
};

export interface CorruptionOptions {
  sensitivity: 'low' | 'standard' | 'high';
  minLineLength: number;
  minRectangleArea: number;
  statisticsThreshold: number;
}

export interface CorruptionCandidate {
  confidence: 'high';
  type: keyof typeof CORRUPTION_LABELS;
  bbox: [number, number, number, number]; // Native left, top, right, bottom (exclusive).
}

export interface CorruptionRequest {
  presenceOnly: true;
  strategy: 'structured_corruption';
  image: { sceneId: string; sourceRevision: string; sourceWidth: number; sourceHeight: number };
  structuredOptions: CorruptionOptions;
  roi?: { x: number; y: number; w: number; h: number };
}

export interface CorruptionResult {
  id: string;
  status: 'FOUND' | 'NOT_FOUND' | 'INCONCLUSIVE';
  reason: 'cancelled' | 'timeout' | 'read_failed' | 'insufficient_evidence' | 'failed' | null;
  scan_coverage: number;
  early_stopped: boolean;
  elapsedMs: number;
  has_suspected_blocks: boolean | null;
  source: { sceneId: string; sourceRevision: string; width: number; height: number };
  scannedBounds: [number, number, number, number];
  first_candidate: CorruptionCandidate | null;
}

export type CorruptionResponse = CorruptionResult | {
  id: string; status: 'running' | 'failed' | 'cancelled'; detail?: string;
};
