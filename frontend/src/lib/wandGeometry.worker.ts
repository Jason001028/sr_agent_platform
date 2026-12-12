import { selectNativeWand, type NativeWandRequest } from './wandGeometry';

self.onmessage = ({ data }: MessageEvent<NativeWandRequest>) => {
  self.postMessage(selectNativeWand(data));
};
