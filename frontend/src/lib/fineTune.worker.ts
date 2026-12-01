import { prepareFineTune } from './fineTuneDn';
import type { FineTuneMeta, FineTuneParams } from './fineTune';

let prepared: ReturnType<typeof prepareFineTune>;
self.onmessage = (event: MessageEvent<
  { type: 'open'; meta: FineTuneMeta; pixels: Uint16Array; flags: Uint8Array }
  | { type: 'render'; sequence: number; params: FineTuneParams }
>) => {
  const message = event.data;
  if (message.type === 'open') {
    prepared = prepareFineTune(message.pixels, message.flags, message.meta);
    const before = prepared.before.slice();
    self.postMessage({ type: 'open', before, contour: prepared.contour,
      boundaryBefore: prepared.boundaryBefore }, { transfer: [before.buffer] });
  } else {
    const result = prepared.render(message.params);
    self.postMessage({ type: 'render', sequence: message.sequence, ...result }, { transfer: [result.after.buffer] });
  }
};
