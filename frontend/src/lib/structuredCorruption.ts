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
  id: string;
  type: keyof typeof CORRUPTION_LABELS;
  bbox: [number, number, number, number];
  areaPx: number;
  diagnostics: {
    score: number; edgeSupport: number[]; aspectRatio: number;
    quantilesIn: number[]; quantilesOut: number[]; relativeContrast: number;
    varianceIn: number; varianceOut: number; gradientEnergyIn: number; gradientEnergyOut: number;
    fillFractionIn: number; fillFractionOut: number;
  };
}

export interface CorruptionRequest {
  strategy: 'structured_corruption';
  image: { sceneId: string; sourceRevision: string; sourceWidth: number; sourceHeight: number };
  structuredOptions: CorruptionOptions;
  roi?: { x: number; y: number; w: number; h: number };
}

export interface CorruptionResult {
  id: string;
  status: 'completed';
  source: { sceneId: string; sourceRevision: string; width: number; height: number };
  scannedBounds: [number, number, number, number];
  regions: CorruptionCandidate[];
}

export type CorruptionResponse = CorruptionResult | {
  id: string; status: 'running' | 'failed' | 'cancelled'; detail?: string;
};
