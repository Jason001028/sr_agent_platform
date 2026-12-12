import { selectNativeWand } from './wandGeometry';
import { selectRectBlock } from './rectBlockSelection';
import type { SelectionRequest } from './wandWorker';

self.onmessage = ({ data }: MessageEvent<SelectionRequest>) => {
  self.postMessage(data.rectBlock ? selectRectBlock(data) : selectNativeWand(data));
};
