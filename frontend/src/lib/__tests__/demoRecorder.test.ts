// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { canvasBounds } from '../demoRecorder';

function stageWith(image: DOMRect) {
  const stage = document.createElement('div');
  stage.innerHTML = '<div class="viewer-backdrop"><div class="backdrop-pane"><div class="image-matte"></div></div></div>';
  stage.getBoundingClientRect = () => new DOMRect(100, 50, 1000, 600);
  stage.querySelector('.image-matte')!.getBoundingClientRect = () => image;
  return stage;
}

it('excludes both side margins including fractional edge pixels', () => {
  const box = canvasBounds(stageWith(new DOMRect(300.25, 50, 599.5, 600)));
  expect([box.x, box.y, box.width, box.height]).toEqual([301, 50, 598, 600]);
});

it('clips panned imagery to the visible stage', () => {
  const box = canvasBounds(stageWith(new DOMRect(-100, 120, 1400, 800)));
  expect([box.x, box.y, box.width, box.height]).toEqual([100, 120, 1000, 530]);
});

it('preserves both comparison panes', () => {
  const stage = stageWith(new DOMRect(300, 50, 200, 600));
  stage.firstElementChild!.insertAdjacentHTML('beforeend', '<div class="backdrop-pane"></div>');
  expect(canvasBounds(stage).width).toBe(1000);
});
