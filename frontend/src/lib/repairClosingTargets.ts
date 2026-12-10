import { computed, shallowReactive, type ComputedRef } from 'vue';
import type { ChatMsg } from '../stores/chat';
import type { AgentActivityProjection } from './agentActivity';

/** Keep cards at their tool result and render their closing messages after the turn's prose. */
export function useRepairClosingTargets(
  messages: () => readonly ChatMsg[],
  projection: ComputedRef<AgentActivityProjection>,
  pending: () => boolean,
) {
  const anchors = shallowReactive(new Map<number, HTMLElement>());
  const placements = computed(() => {
    const rows = messages();
    const byCard = new Map<number, number>();
    const ends = new Set<number>();
    let end = pending() ? -1 : rows.length - 1;
    for (let index = rows.length - 1; index >= 0; index--) {
      if (rows[index].role === 'user') {
        end = index - 1;
      } else if (end >= 0 && projection.value.business.get(index)?.some(step => step.business === 'plan')) {
        byCard.set(index, end);
        ends.add(end);
      }
    }
    return { byCard, ends };
  });
  return {
    hasClosingAnchor: (index: number) => placements.value.ends.has(index),
    setClosingAnchor(index: number, element: unknown) {
      if (element instanceof HTMLElement) anchors.set(index, element);
      else anchors.delete(index);
    },
    closingTarget(index: number) {
      const end = placements.value.byCard.get(index);
      return end === undefined ? undefined : anchors.get(end);
    },
  };
}
