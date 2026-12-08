import { onMounted, onBeforeUnmount } from 'vue';

const ZOOM_DURATION_MS = 120;

/**
 * Zoom in log space so the per-frame factors multiply to the original gesture.
 * The caller supplies the camera update to preserve its pane mapping and scale limits.
 */
export function useWheelZoomMotion(notchFactor = 1.2) {
  let frame = 0;
  let motion: { channel: string; start: number; amount: number; applied: number; zoom: (factor: number) => void } | undefined;
  let reduced: MediaQueryList | undefined;

  function cancel() {
    if (frame) cancelAnimationFrame(frame);
    frame = 0;
    motion = undefined;
  }

  function animate(now: number) {
    frame = 0;
    if (!motion) return;
    const current = motion;
    const progress = Math.min(1, Math.max(0, (now - current.start) / ZOOM_DURATION_MS));
    const next = current.amount * (1 - (1 - progress) ** 3);
    const delta = next - current.applied;
    current.applied = next;
    if (delta) current.zoom(Math.exp(delta));
    if (motion !== current) return;
    if (progress === 1) motion = undefined;
    else frame = requestAnimationFrame(animate);
  }

  function push(event: WheelEvent, zoom: (factor: number) => void, channel = '') {
    if (!event.deltaY) return;
    const unitsPerNotch = event.deltaMode === 1 ? 3 : event.deltaMode === 2 ? 1 : 100;
    const notches = Math.max(-3, Math.min(3, -event.deltaY / unitsPerNotch));
    const amount = notches * Math.log(notchFactor);
    if (reduced?.matches) {
      zoom(Math.exp(amount));
      return;
    }

    if (motion && motion.channel !== channel) {
      const previous = motion;
      cancel();
      const remainder = previous.amount - previous.applied;
      if (remainder) previous.zoom(Math.exp(remainder));
    }
    const remainder = motion ? motion.amount - motion.applied : 0;
    motion = { channel, start: performance.now(), amount: remainder + amount, applied: 0, zoom };
    if (!frame) frame = requestAnimationFrame(animate);
  }

  onMounted(() => {
    reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)');
    reduced?.addEventListener('change', cancel);
    window.addEventListener('pointerdown', cancel, true);
    window.addEventListener('resize', cancel);
    window.addEventListener('blur', cancel);
  });
  onBeforeUnmount(() => {
    cancel();
    reduced?.removeEventListener('change', cancel);
    window.removeEventListener('pointerdown', cancel, true);
    window.removeEventListener('resize', cancel);
    window.removeEventListener('blur', cancel);
  });

  return { push, cancel };
}
