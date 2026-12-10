// Run against frontend/dist. Optional SR_E2E_GPU_API supplies a live platform API origin.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { launchBrowser } = require('./launchBrowser');

const dist = path.resolve(__dirname, '../frontend/dist');
const shots = process.env.SR_E2E_COMPUTE_SHOTS || path.resolve(__dirname, '../work/visualizations/compute-pulse');
const endpoint = '/api/telemetry/gpus';
const liveApi = process.env.SR_E2E_GPU_API;
const gib = 1024 ** 3;
const tracks = { detection: 4, submission: 3, verification: 1 };
const goal = { goal_id: 'pulse', session_id: null, title: '四景 PAN 修复', kind: 'batch',
  status: 'RUNNING', phase: 'submitting', mode: 'production', version: 1, control_revision: 0,
  monitoring_done: false, monitor_state: 'running', last_seq: 0, created_at: 1,
  updated_at: 2, finished_at: null, batch_control: {} };

function metrics(states, secondNode = false) {
  return {
    sampled_at: Date.now() / 1000, agent_node: 'gpu01', sr_attribution_known: true,
    nodes: [{ node: 'gpu01', state: 'ok', sampled_at: Date.now() / 1000, agent_configured: true,
      gpus: states.map(([sr, agent, other, capacity = 24], index) => ({
        uuid: `GPU-fixture-${index}`, index, name: 'NVIDIA RTX GPU', total_bytes: capacity * gib,
        used_bytes: (sr + agent + other) * gib, sr_bytes: sr * gib, agent_bytes: agent * gib,
        other_bytes: other * gib, free_bytes: (capacity - sr - agent - other) * gib, process_complete: true,
      })) },
    ...(secondNode ? [{ node: 'gpu02', state: 'unavailable', sampled_at: null, gpus: [] }] : [])],
  };
}

async function run() {
  let telemetry = metrics([[14, 0, 2.4], [10, 0, 2.2], [0, 8.6, 2.6], [0, 0, 1.8]]);
  let live = false;
  let batchEnabled = true;
  let queueTasks = [];
  let polls = 0;
  let signalFirstRead;
  const firstRead = new Promise(resolve => { signalFirstRead = resolve; });
  let releaseFirstSample;
  const firstSample = new Promise(resolve => { releaseFirstSample = resolve; });
  const streams = new Set();
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, 'http://test');
    const route = url.pathname;
    function json(body, status = 200) {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(body));
    }
    if (route === endpoint) {
      polls++;
      if (polls === 1) {
        signalFirstRead();
        await firstSample;
      }
      if (!live) return json(telemetry ?? {}, telemetry ? 200 : 503);
      try {
        const response = await fetch(liveApi + endpoint);
        return json(await response.json(), response.status);
      } catch {
        return json({}, 502);
      }
    }
    if (route === '/api/goals') return json(batchEnabled ? [goal] : []);
    if (route.endsWith('/batch-snapshot')) {
      return json({ contract_version: 'batch_snapshot.v1', goal,
        counts: { total: 4, eligible: 4, detected: 4, submitted: 3, verified: 1 },
        progress: Object.fromEntries(Object.entries(tracks).map(([key, done]) =>
          [key, { done, total: 4, applicable: true, known: true }])),
        producer: { current: null, detecting_count: 0, preparing_count: 0, prepared_count: 0 },
        active_jobs: [], recent_jobs: [], report: { available: false, updated_at: null }, server_time: 2 });
    }
    if (route === '/api/queue/events' || route.endsWith('/events/stream')) {
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      res.write(': connected\n\n');
      streams.add(res);
      res.on('close', () => streams.delete(res));
      return;
    }
    if (route === '/api/queue') return json({ tasks: queueTasks, server_now: Date.now() / 1000 });
    if (route === '/api/chat/sessions') return json([]);
    if (route.endsWith('/events')) return json({ events: [], last_seq: 0, has_more: false, has_earlier: false });
    if (route.endsWith('/items')) return json({ items: [] });
    if (route.startsWith('/api/')) return json({});
    const target = path.join(dist, route === '/viewer' || route === '/' ? 'index.html' : route);
    if (!fs.existsSync(target) || !fs.statSync(target).isFile()) {
      res.writeHead(404); res.end(); return;
    }
    const mime = { '.js': 'application/javascript', '.css': 'text/css', '.html': 'text/html',
      '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2' };
    res.setHeader('Content-Type', mime[path.extname(target)] || 'application/octet-stream');
    fs.createReadStream(target).pipe(res);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const browser = await launchBrowser();
  const base = `http://127.0.0.1:${server.address().port}`;
  fs.mkdirSync(shots, { recursive: true });
  try {
    const page = await browser.newPage();
    const pageErrors = [];
    page.on('pageerror', error => pageErrors.push(error.message));
    await page.setViewport({ width: 1440, height: 900, deviceScaleFactor: 1 });
    await page.evaluateOnNewDocument(() => {
      if (location.protocol === 'http:') {
        localStorage.setItem('sr.viewer.ctxRailOpen', '1');
        localStorage.setItem('sr.viewer.ctxTab', 'agent');
      }
    });
    const batchSnapshot = page.waitForResponse(response => response.url().endsWith('/batch-snapshot') && response.ok());
    await page.goto(base + '/viewer?batch_goal=pulse');
    await batchSnapshot;
    const layout = () => page.evaluate(() => {
      const rect = selector => {
        const { x, y, width, height } = document.querySelector(selector).getBoundingClientRect();
        return { x, y, width, height };
      };
      return { rail: rect('.ctx-rail'), stage: rect('.viewer-body > .stage'), body: rect('.ctx-body'),
        tabs: rect('.ctx-tabs'), pulse: rect('.pulse') };
    });
    const settled = () => page.waitForFunction(() => document.querySelector('.pulse-fold').getAnimations().length === 0);
    const initial = await layout();
    assert.equal(initial.rail.width, 400);
    assert.equal(initial.pulse.y, initial.rail.y);
    assert.equal(initial.pulse.width, await page.$eval('.ctx-rail', el => el.clientWidth));
    assert.equal(initial.pulse.height, 38);
    assert.equal(initial.tabs.y, initial.pulse.y + initial.pulse.height);
    assert.equal(initial.body.y, initial.tabs.y + initial.tabs.height);
    const clip = { x: initial.rail.x, y: initial.rail.y, width: 400, height: Math.floor(initial.rail.height) };
    await page.screenshot({ path: path.join(shots, 'collapsed.png'), clip });
    await page.click('.pulse-toggle');
    await firstRead;
    await page.click('.pulse-toggle');
    await settled();
    await page.click('.pulse-toggle');
    await new Promise(resolve => setTimeout(resolve, 600));
    assert.equal(polls, 1, 'reopening while sampling keeps the active request');
    releaseFirstSample();
    await page.waitForFunction(() => document.querySelector('.pulse-headline strong')?.textContent === '41.6');
    assert.equal(await page.$eval('.pulse-toggle-status', el => el.textContent.trim()), '空闲');
    assert.match(await page.$eval('.pulse-job', el => el.textContent), /暂无活动作业/);
    assert.equal(await page.$('.pulse-tracks'), null);
    await settled();
    const expanded = await layout();
    assert.deepEqual(expanded.stage, initial.stage);
    assert.deepEqual(expanded.rail, initial.rail);
    assert.equal(expanded.tabs.y, expanded.pulse.y + expanded.pulse.height);
    assert.equal(expanded.body.y, expanded.tabs.y + expanded.tabs.height);
    assert.ok(expanded.pulse.height > initial.pulse.height);
    assert.equal(expanded.body.y - initial.body.y, expanded.pulse.height - initial.pulse.height);
    assert.equal(await page.$eval('.pulse-headline strong', el => el.textContent), '41.6');
    const panelHeight = await page.$eval('.pulse-panel', el => el.offsetHeight);
    assert.ok(panelHeight <= 340);
    assert.ok(await page.$eval('.pulse-panel', el => el.scrollHeight === el.clientHeight), 'four GPUs and both metrics fit at desktop height');
    assert.deepEqual(await page.$$eval('.pulse-metric-value strong', spans => spans.map(span => span.textContent)), ['24.0', '8.6']);
    await page.mouse.move(100, 100);
    await page.screenshot({ path: path.join(shots, 'expanded.png'), clip });
    await page.setViewport({ width: 1366, height: 480, deviceScaleFactor: 1 });
    await page.waitForFunction(() => {
      const panel = document.querySelector('.pulse-panel');
      const rail = document.querySelector('.ctx-rail');
      return panel.scrollHeight > panel.clientHeight
        && panel.getBoundingClientRect().bottom < rail.getBoundingClientRect().bottom
        && rail.getBoundingClientRect().width === 400;
    });
    assert.ok(await page.$eval('.pulse-panel', el => {
      el.scrollTop = el.scrollHeight;
      return el.scrollTop > 0 && el.clientHeight <= window.innerHeight * .38;
    }));
    await page.setViewport({ width: 1440, height: 900, deviceScaleFactor: 1 });
    await page.waitForFunction(height => document.querySelector('.pulse-panel')?.offsetHeight === height, {}, panelHeight);
    await page.$eval('.pulse-panel', el => { el.scrollTop = 0; });
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
    assert.equal(await page.$eval('.pulse-dot', el => getComputedStyle(el).animationName), 'none');
    await page.click('.pulse-toggle');
    assert.equal((await layout()).pulse.height, initial.pulse.height);
    await page.click('.pulse-toggle');
    assert.equal(await page.$eval('.pulse-panel', el => el.offsetHeight), panelHeight);
    await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'no-preference' }]);
    await page.hover('.pulse-gpu');
    await page.waitForSelector('.pulse-gpu .pulse-tooltip', { visible: true });
    assert.match(await page.$eval('.pulse-gpu .pulse-tooltip', el => el.textContent), /GPU-fixture-0/);
    await page.mouse.move(100, 100);
    telemetry = metrics([[12, 0, 2.4], [10, 0, 2.2], [0, 8.6, 2.6], [0, 0, 1.8], [0, 0, 0, 12]], true);
    await page.waitForFunction(() => document.querySelectorAll('.pulse-gpu').length === 5
      && document.querySelector('.pulse-headline strong')?.textContent === '39.6');
    assert.match(await page.$$eval('.pulse-node', items => items.at(-1).textContent), /数据不可用/);
    assert.match(await page.$eval('.pulse-memory-note', el => el.textContent), /部分节点可用/);
    assert.equal(await page.$$eval('.pulse-gpu .pulse-bar i.free', items => items.at(-1).style.width), '100%');
    telemetry = metrics([[12, 0, 2.4]]);
    await page.waitForFunction(() => document.querySelector('.pulse-total')?.textContent.includes('24.0'));
    assert.equal(await page.$eval('.pulse-headline strong', el => el.textContent), '14.4');
    await page.evaluate(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: true });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    const hiddenPolls = polls;
    await new Promise(resolve => setTimeout(resolve, 2200));
    assert.equal(polls, hiddenPolls);
    await page.evaluate(() => {
      delete document.hidden;
      document.dispatchEvent(new Event('visibilitychange'));
    });
    telemetry = { sampled_at: Date.now() / 1000, nodes: [{ node: 'gpu01', state: 'unavailable',
      sampled_at: null, agent_configured: false, gpus: [] }], agent_node: 'gpu01', sr_attribution_known: false };
    await page.waitForFunction(() => document.querySelector('.pulse-memory-note')?.textContent.includes('上次采样'));
    assert.equal(await page.$eval('.pulse-headline strong', el => el.textContent), '14.4');
    await page.waitForFunction(() => document.querySelector('.pulse-empty')?.textContent.includes('数据不可用'),
      { timeout: 26000 });
    assert.equal(await page.$('.pulse-headline'), null);
    await page.screenshot({ path: path.join(shots, 'unavailable.png'), clip });
    telemetry = null;
    await page.waitForFunction(() => !document.querySelector('.pulse-node')
      && document.querySelector('.pulse-empty')?.textContent.includes('数据不可用'));
    await page.evaluate(async () => {
      const stores = document.querySelector('#app').__vue_app__.config.globalProperties.$pinia._s;
      const canvas = document.createElement('canvas');
      const jpg = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg'));
      await stores.get('viewer').openSceneJpg({ name: 'PAN.tif', sceneId: 'pulse-fixture', W: 300, H: 150 }, jpg);
      stores.get('chat').messages = Array.from({ length: 24 }, (_, i) => ({
        seq: i + 1, role: 'assistant', content: `影像质检记录 ${i + 1}。请核对原图并保留当前复核结果。`,
      }));
    });
    await page.waitForFunction(() => !document.querySelector('.at-input')?.disabled);
    await page.type('.at-input', '待发送的复核备注');
    const transcript = await page.$('.at-scroll');
    await transcript.evaluate(el => { el.scrollTop = 80; });
    await page.click('.ctx-tabs button:first-child');
    await page.waitForSelector('.tools-pane', { visible: true });
    assert.ok(await page.$eval('.pulse-toggle', el => el.getAttribute('aria-expanded') === 'true'));
    await page.click('.ctx-tabs button:nth-child(2)');
    await page.waitForSelector('.at-scroll', { visible: true });
    await page.click('.pulse-toggle');
    await page.waitForFunction(() => {
      const fold = document.querySelector('.pulse-fold');
      const opacity = Number(getComputedStyle(fold).opacity);
      return opacity > 0 && opacity < 1;
    }, { polling: 'raf' });
    await page.$eval('.pulse-toggle', el => el.click());
    await settled();
    assert.ok(await transcript.evaluate(el => el === document.querySelector('.at-scroll') && el.scrollTop === 80));
    assert.equal(await page.$eval('.at-input', el => el.value), '待发送的复核备注');
    assert.equal(await page.$$eval('.at-scroll .at-row', rows => rows.length), 24);
    await transcript.evaluate(el => { el.scrollTop = el.scrollHeight; });
    await page.click('.pulse-toggle');
    await settled();
    await page.click('.pulse-toggle');
    await settled();
    assert.ok(await transcript.evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight < 2), 'latest messages stay in view');
    await page.click('.pulse-toggle');
    await page.waitForSelector('.pulse-panel', { hidden: true });
    await settled();
    const collapsed = await layout();
    assert.equal(collapsed.pulse.height, initial.pulse.height);
    assert.equal(collapsed.tabs.y, collapsed.pulse.y + collapsed.pulse.height);
    assert.equal(collapsed.body.y, collapsed.tabs.y + collapsed.tabs.height);
    await page.click('.ctx-toggle');
    assert.equal(await page.$eval('.ctx-rail', el => el.inert), true);
    assert.equal(await page.$eval('.pulse-toggle', el => el.disabled), true);
    const before = polls;
    await new Promise(resolve => setTimeout(resolve, 2200));
    assert.equal(polls, before);
    batchEnabled = false;
    queueTasks = [{ task_id: 42, job_id: 75, state: 'RUNNING', params: { lq_path: '/fixture/scene', mask_path: null },
      started_at: Date.now() / 1000 - 42, finished_at: null }];
    await page.evaluate(() => {
      localStorage.clear();
      sessionStorage.removeItem('sr.batch.lastGoal');
    });
    await page.goto(base + '/viewer');
    await page.waitForSelector('.pulse-toggle', { visible: true });
    await page.click('.pulse-toggle');
    await page.waitForFunction(() => document.querySelector('.pulse-job')?.textContent.includes('已运行'));
    assert.match(await page.$eval('.pulse-job', el => el.textContent), /Job #75/);
    assert.equal(await page.$('.pulse-tracks'), null);
    queueTasks = [{ ...queueTasks[0], state: 'COMPLETED', finished_at: Date.now() / 1000 - 27 }];
    await page.reload();
    await page.waitForFunction(() => document.querySelector('.pulse-toggle-status')?.textContent.trim() === '已完成');
    await page.waitForFunction(() => document.querySelector('.pulse-toggle-status')?.textContent.trim() === '空闲',
      { timeout: 5000 });
    if (liveApi) {
      live = true;
      queueTasks = [];
      await page.evaluate(() => localStorage.clear());
      await page.goto(base + '/viewer');
      await page.waitForSelector('.pulse-toggle', { visible: true });
      await page.click('.pulse-toggle');
      await page.waitForSelector('.pulse-allocation[tabindex]');
      assert.match(await page.$eval('.pulse-job', el => el.textContent), /暂无活动作业/);
      await new Promise(resolve => setTimeout(resolve, 250));
      await page.screenshot({ path: path.join(shots, 'live-nvml.png'), clip });
    }
    assert.deepEqual(pageErrors, []);
    console.log(`Compute Pulse verified. Browser screenshots: ${shots}`);
  } finally {
    releaseFirstSample();
    await browser.close();
    for (const stream of streams) stream.end();
    server.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
