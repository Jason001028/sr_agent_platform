import { throwIfAborted } from './signals';
import { selectNativeWand, type NativeWandRequest } from './wandGeometry';
import { selectRectBlock } from './rectBlockSelection';

export type SelectionRequest = NativeWandRequest & { rectBlock?: boolean };
export async function runNativeWand(input: SelectionRequest, signal: AbortSignal) {
  throwIfAborted(signal);
  if (typeof Worker === 'undefined') return input.rectBlock ? selectRectBlock(input) : selectNativeWand(input);
  return new Promise<ReturnType<typeof selectNativeWand | typeof selectRectBlock>>((resolve, reject) => {
    const worker = new Worker(new URL('./wandGeometry.worker.ts', import.meta.url), { type: 'module' });
    const close = () => {
      signal.removeEventListener('abort', abort);
      worker.terminate();
    };
    const abort = () => { close(); reject(signal.reason ?? new DOMException('已取消选区计算', 'AbortError')); };
    signal.addEventListener('abort', abort, { once: true });
    worker.onmessage = event => { close(); resolve(event.data); };
    worker.onerror = event => { close(); reject(new Error(event.message || '选区计算失败')); };
    try {
      const buffer = ArrayBuffer.isView(input.dn) ? input.dn.buffer : null;
      worker.postMessage(input, buffer instanceof ArrayBuffer ? [buffer] : []);
    } catch (error) {
      close();
      reject(error);
    }
  });
}
