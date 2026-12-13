import { grayPixels, maskOutline, prepareFineTune } from './fineTuneDn';
import type { FineTuneMeta, FineTuneParams } from './fineTune';

import { evaluator } from './blockQuality';
import type { FineTuneBlock } from './fineTune';
let evaluate: ReturnType<typeof evaluator> | undefined;
let raw: Uint16Array;
let prepared: ReturnType<typeof prepareFineTune>;
let currentClipped: number | undefined;
let currentPatch: Uint16Array | undefined;
self.onmessage = (event: MessageEvent<
  { type: 'open'; neighbors?:FineTuneBlock[]; originalOnly?: boolean; meta: FineTuneMeta; pixels: Uint16Array; flags: Uint8Array }
  | { type: 'render'; sequence: number; clipped?: number; params: FineTuneParams; patch?: Uint16Array; reuse?: boolean; fade?: boolean }
>) => {
  const message = event.data;
  if (message.type === 'open') {
    if (message.originalOnly) {
      const { pixels, flags, meta } = message;
      const before = grayPixels(pixels, flags, meta.black, meta.white);
      const contour = maskOutline(flags, meta.box[2], meta.box[3]);
      self.postMessage({ type: 'open', before, contour }, { transfer: [before.buffer] });
      return;
    }
    currentPatch = undefined;
    raw = message.pixels;
    evaluate = message.neighbors && evaluator(raw,message.flags,message.meta,message.neighbors);
    prepared = prepareFineTune(message.pixels, message.flags, message.meta);
    const before = prepared.before.slice();
    self.postMessage({ type: 'open', before, contour: prepared.contour,
      boundaryBefore: prepared.boundaryBefore }, { transfer: [before.buffer] });
  } else {
    if (!message.reuse) {
      currentPatch = message.patch;
      currentClipped = message.clipped;
    }
    const start=performance.now();
    const native=evaluate&&!message.fade?raw.slice():undefined;
    const result = prepared.render(message.params, currentPatch, message.fade,native);
    const quality=native&&evaluate?.(native,message.params,currentClipped ?? result.clipped);
    if(quality) quality.ms=performance.now()-start;
    self.postMessage({ type: 'render', sequence: message.sequence, quality, ...result }, { transfer: [result.after.buffer] });
  }
};
