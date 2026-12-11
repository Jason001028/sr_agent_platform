// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it } from 'vitest';
import { createApp, h, nextTick, ref, type App } from 'vue';
import RepairScopeSwitch from '../RepairScopeSwitch.vue';
import { agentRepairSettings, DEFAULT_AGENT_REPAIR_SETTINGS, type RepairSurfaceScope } from '../../lib/agentRepairSettings';

let app: App | undefined;
let root: HTMLDivElement;

function mount(initial: RepairSurfaceScope) {
  root = document.createElement('div');
  document.body.append(root);
  const scope = ref<RepairSurfaceScope>(initial);
  app = createApp({
    render: () => h(RepairScopeSwitch, {
      modelValue: scope.value,
      'onUpdate:modelValue': (value: RepairSurfaceScope) => { scope.value = value; },
    }),
  });
  app.mount(root);
  return scope;
}

beforeEach(() => {
  agentRepairSettings.value = { ...DEFAULT_AGENT_REPAIR_SETTINGS };
});

afterEach(() => {
  app?.unmount();
  root.remove();
  app = undefined;
});

it('renders the three scope options with their icons', async () => {
  mount('both');
  await nextTick();
  const options = [...root.querySelectorAll('.scope-option')];
  expect(options.map(node => node.textContent?.trim())).toEqual(['仅修复水面', '仅修复地物', '二者兼顾']);
  const icons = [...root.querySelectorAll<HTMLElement>('.scope-label .app-icon-tint')];
  expect(icons).toHaveLength(3);
  const styles = icons.map(node => node.getAttribute('style') ?? '');
  expect(styles[0]).toContain('waves-horizontal.svg');
  expect(styles[1]).toContain('mountain-snow.svg');
  expect(styles[2]).toContain('layers.svg');
});

it('emits the chosen scope', async () => {
  const scope = mount('both');
  await nextTick();
  root.querySelector<HTMLInputElement>('input[value="water"]')!.click();
  await nextTick();
  expect(scope.value).toBe('water');
});

it('shows the shoreline distance only for the water auto-mask scope', async () => {
  mount('both');
  await nextTick();
  expect(root.querySelector('.scope-water-safety')).toBeNull();
  root.querySelector<HTMLInputElement>('input[value="water"]')!.click();
  await nextTick();
  const select = root.querySelector<HTMLSelectElement>('.scope-water-safety select')!;
  expect(select.value).toBe('2');
  select.value = '5';
  select.dispatchEvent(new Event('change'));
  await nextTick();
  expect(agentRepairSettings.value.water_safety_px).toBe(5);
});
