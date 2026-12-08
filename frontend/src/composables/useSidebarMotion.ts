import { animate, motionValue } from 'motion';
import { inject, onScopeDispose, ref, watch, type InjectionKey, type Ref } from 'vue';

export const sidebarMotionCount: InjectionKey<Ref<number>> = Symbol('viewer sidebar motion count');

/** Drive the clipping viewport without reflowing its full-width content. */
export function useSidebarMotion(rail: Ref<HTMLElement | undefined>, collapsed: () => boolean) {
  const count = inject(sidebarMotionCount, ref(0));
  const openness = motionValue(collapsed() ? 0 : 1);
  const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  let animatedRail: HTMLElement | undefined;

  function paint(value: number) {
    rail.value?.style.setProperty('--sidebar-openness', String(Math.max(0, Math.min(1, value))));
  }
  function end() {
    if (!animatedRail) return;
    delete animatedRail.dataset.sidebarMoving;
    animatedRail = undefined;
    count.value--;
  }
  function jump() {
    openness.jump(collapsed() ? 0 : 1);
    paint(openness.get());
    end();
  }
  function onPreferenceChange() {
    if (reduced?.matches) jump();
  }

  const unsubscribe = openness.on('change', paint);
  reduced?.addEventListener?.('change', onPreferenceChange);
  watch([rail, collapsed], ([element, closed], [previous]) => {
    if (!element || element !== previous || reduced?.matches) {
      jump();
      return;
    }
    const target = closed ? 0 : 1;
    if (openness.get() === target) {
      jump();
      return;
    }
    if (!animatedRail) {
      animatedRail = element;
      animatedRail.dataset.sidebarMoving = '';
      count.value++;
    }
    animate(openness, target, {
      type: 'spring', stiffness: 560, damping: 43, mass: 0.75,
      restDelta: 0.001, restSpeed: 0.02, onComplete: end,
    });
  }, { flush: 'post' });

  onScopeDispose(() => {
    reduced?.removeEventListener?.('change', onPreferenceChange);
    unsubscribe();
    openness.stop();
    end();
  });
}
