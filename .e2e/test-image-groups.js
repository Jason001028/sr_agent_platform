// Run after building frontend: node .e2e/test-image-groups.js
const assert = require('node:assert/strict');
const path = require('node:path');
const { launchBrowser, startStaticServer } = require('./vue-lib');

(async () => {
  const server = await startStaticServer({ dist: path.join(__dirname, '../frontend/dist') });
  let browser;
  try {
    browser = await launchBrowser();
    const page = await browser.newPage();
    await page.setViewport({ width: 1440, height: 850 });
    await page.goto(server.url + '/viewer');
    await page.waitForFunction(() => document.querySelector('#app').__vue_app__?.config.globalProperties.$pinia._s.has('viewer'));
    await page.evaluate(async () => {
      const store = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s.get('viewer');
      const canvas = document.createElement('canvas');
      const jpg = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg'));
      await store.openSceneJpg({ name: 'PAN.tif', sceneId: 'a', sceneDir: '/fixture/a', W: 300, H: 150 }, jpg);
      const active = store.activeRec;
      const add = (id, group, fav = false) => store.recs.push({
        ...active, id, sceneId: String(id), sceneDir: '/fixture/' + group,
        lqPath: null, thumb: null, src: null, fav,
      });
      // A is split by B in insertion order and has a favorite at the end.
      add(101, 'b');
      add(102, 'a');
      add(103, 'b');
      add(104, 'a', true);
      for (let id = 105; id < 201; id++) add(id, 'long-' + Math.floor((id - 105) / 3));
      window.groupFixture = { store, active, thumb: active.thumb };
    });
    await page.waitForSelector('.refresh-group.group-active');
    const details = await page.$$eval('.refresh-group', headers => headers.slice(0, 2).map(header => ({
      text: header.textContent.trim(),
      ids: [...header.nextElementSibling.querySelectorAll('[data-rec-id]')].map(card => Number(card.dataset.recId)),
      aligned: header.getBoundingClientRect().right === header.nextElementSibling.querySelector('.file-item').getBoundingClientRect().right,
    })));
    assert.equal(details[0].text, '影像组 01 · 3 张');
    assert.equal(details[0].ids[0], 104);
    assert.ok(details[0].ids.includes(102));
    assert.deepEqual(details[1].ids, [101, 103]);
    assert.ok(details.every(group => group.aligned));

    const toggle = (...indexes) => page.evaluate(indexes => {
      const headers = document.querySelectorAll('.refresh-group');
      indexes.forEach(index => headers[index].click());
    }, indexes);
    const height = open => page.waitForFunction(open => {
      const group = document.querySelector('.image-group');
      return open ? group.offsetHeight === group.firstElementChild.scrollHeight && group.offsetHeight > 0
        : group.offsetHeight === 0 && getComputedStyle(group).visibility === 'hidden';
    }, {}, open);
    const entrance = () => page.$eval('.image-group', el => [...el.querySelectorAll('.image-group-card')]
      .map(card => {
        const style = getComputedStyle(card);
        return [style.animationName, style.animationDelay, style.animationDuration, style.animationTimingFunction];
      }));

    const snapshot = await page.$('.file-item.active canvas');
    assert.ok(snapshot);
    await toggle(0, 1);
    await height(false);
    assert.ok(await page.$eval('.image-group', el => el.inert && getComputedStyle(el).visibility === 'hidden'));
    await toggle(0, 1);
    const first = await entrance();
    assert.match(first[0][0], /^group-card-in-/);
    assert.deepEqual(first.map(timing => timing.slice(1)), ['0s', '0.032s', '0.064s'].map(delay =>
      [delay, '0.25s', 'cubic-bezier(0.22, 1, 0.36, 1)']));
    assert.equal(await page.$$eval('.refresh-group[aria-expanded="true"]', els => els.length), 34);
    await height(true);
    await toggle(0);
    await height(false);
    await toggle(0);
    assert.notEqual((await entrance())[0][0], first[0][0]);
    await height(true);
    // Reverse an in-flight transition before the container settles.
    await toggle(0);
    await page.waitForFunction(() => {
      const group = document.querySelector('.image-group');
      return group.offsetHeight > 0 && group.offsetHeight < group.firstElementChild.scrollHeight;
    }, { polling: 'raf' });
    await toggle(0);
    await height(true);
    assert.ok(await page.evaluate(canvas => {
      const { store, active, thumb } = window.groupFixture;
      return canvas === document.querySelector('.file-item.active canvas') && store.activeRec === active && active.thumb === thumb;
    }, snapshot));

    const actions = await page.evaluate(() => {
      const { store, active } = window.groupFixture;
      const card = document.querySelector('.file-item.active');
      const dataTransfer = new DataTransfer();
      card.dispatchEvent(new DragEvent('dragstart', { dataTransfer, bubbles: true }));
      card.dispatchEvent(new DragEvent('dragend', { bubbles: true }));
      store.toggleSelectMode();
      card.click();
      const selected = store.isSelected(active.id);
      store.toggleSelectMode();
      store.setSpotlight([active.id]);
      return { dragged: dataTransfer.getData(store.REC_MIME) === String(active.id), selected };
    });
    assert.deepEqual(actions, { dragged: true, selected: true });
    await page.waitForSelector('.spot-ring');
    await toggle(0);
    await height(false);
    await page.waitForSelector('.spot-ring', { hidden: true });
    await toggle(0);
    await height(true);
    await page.waitForSelector('.spot-ring');

    const width = await page.$eval('.sidebar', list => list.scrollWidth);
    await toggle(33);
    await page.$eval('.sidebar', list => { list.scrollTop = list.scrollHeight; });
    const bottom = await page.$eval('.sidebar', list => list.scrollTop);
    assert.ok(bottom > 5000);
    await toggle(33);
    const afterScroll = await page.$eval('.sidebar', list => [list.scrollTop, list.scrollWidth]);
    assert.ok(afterScroll[0] > 5000);
    assert.equal(afterScroll[1], width);
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    await toggle(0);
    await height(false);
    await toggle(0);
    assert.ok(parseFloat((await entrance())[2][2]) < 0.001);
    console.log('Image groups: favorite ordering, stagger, replay, interruption, preserved thumbnail, long scroll and reduced motion passed.');
  } finally {
    await browser?.close();
    server.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
