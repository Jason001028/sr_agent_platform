// Run against frontend/dist. Optional SR_E2E_GPU_API supplies a live platform API origin.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { launchBrowser } = require('./launchBrowser');

const dist = path.resolve(__dirname, '../frontend/dist');
const shots = path.resolve(__dirname, '../work/visualizations/compute-pulse');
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
    await page.goto(base + '/viewer?batch_goal=pulse');
    await page.waitForFunction(() => document.querySelector('.pulse-toggle')?.textContent.includes('41.6'));
    const layout = () => page.evaluate(() => {
      const rect = selector => {
        const { x, y, width, height } = document.querySelector(selector).getBoundingClientRect();
        return { x, y, width, height };
      };
      return { rail: rect('.ctx-rail'), stage: rect('.stage'), body: rect('.ctx-body'), pulse: rect('.pulse') };
    });
    const initial = await layout();
    assert.equal(initial.rail.width, 400);
    assert.equal(initial.pulse.height, 42);
    const clip = { x: initial.rail.x, y: initial.rail.y, width: 400, height: 590 };
    await page.screenshot({ path: path.join(shots, 'collapsed.png'), clip });
    await page.click('.pulse-toggle');
    await page.waitForFunction(() => document.querySelector('.pulse-tracks')?.textContent.includes('1 / 4'));
    const expanded = await layout();
    assert.deepEqual(expanded, initial);
    assert.deepEqual(await page.$$eval('.pulse-count', spans => spans.map(span => span.textContent)), ['4 / 4', '3 / 4', '1 / 4']);
    assert.equal(await page.$eval('.pulse-panel', el => el.offsetHeight), 472);
    assert.equal(await page.$eval('.pulse-bar i', el => getComputedStyle(el).transitionDuration), '0.35s');
    await new Promise(resolve => setTimeout(resolve, 250));
    await page.screenshot({ path: path.join(shots, 'expanded.png'), clip });
    await page.setViewport({ width: 1366, height: 480, deviceScaleFactor: 1 });
    await page.waitForFunction(() => {
      const panel = document.querySelector('.pulse-panel');
      const rail = document.querySelector('.ctx-rail');
      return panel.scrollHeight > panel.clientHeight
        && panel.getBoundingClientRect().bottom < rail.getBoundingClientRect().bottom
        && rail.getBoundingClientRect().width === 400;
    });
    await page.setViewport({ width: 1440, height: 900, deviceScaleFactor: 1 });
    await page.waitForFunction(() => document.querySelector('.pulse-panel')?.offsetHeight === 472);
    await page.hover('.pulse-gpu');
    await page.waitForSelector('.pulse-tooltip', { visible: true });
    assert.match(await page.$eval('.pulse-tooltip', el => el.textContent), /GPU-fixture-0/);
    await page.mouse.move(100, 100);
    telemetry = metrics([[12, 0, 2.4], [10, 0, 2.2], [0, 8.6, 2.6], [0, 0, 1.8], [0, 0, 0, 12]], true);
    await page.waitForFunction(() => document.querySelectorAll('.pulse-gpu').length === 5
      && document.querySelector('.pulse-toggle')?.textContent.includes('39.6'));
    assert.match(await page.$eval('.pulse-node:last-of-type', el => el.textContent), /数据不可用/);
    assert.match(await page.$eval('.pulse-memory header small', el => el.textContent), /部分节点可用/);
    assert.equal(await page.$$eval('.pulse-bar i.free', items => items.at(-1).style.width), '50%');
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
    await page.waitForFunction(() => document.querySelector('.pulse-memory')?.textContent.includes('数据不可用')
      && document.querySelector('.pulse-headline strong')?.textContent === '—');
    assert.equal(await page.$eval('.pulse-toggle-total', el => el.textContent.trim()), '— GB');
    await page.screenshot({ path: path.join(shots, 'unavailable.png'), clip });
    telemetry = null;
    await page.waitForFunction(() => !document.querySelector('.pulse-node')
      && document.querySelector('.pulse-memory header small')?.textContent === '数据不可用');
    await page.click('.ctx-tabs button:nth-child(2)');
    await page.waitForSelector('.pulse-panel', { hidden: true });
    assert.deepEqual(await layout(), initial);
    await page.click('.ctx-toggle');
    const before = polls;
    await new Promise(resolve => setTimeout(resolve, 2200));
    assert.equal(polls, before);
    batchEnabled = false;
    queueTasks = [{ task_id: 42, job_id: 75, state: 'RUNNING', params: {},
      started_at: Date.now() / 1000 - 42, finished_at: null }];
    await page.evaluate(() => localStorage.clear());
    await page.goto(base + '/viewer');
    await page.waitForSelector('.pulse-toggle', { visible: true });
    await page.click('.pulse-toggle');
    await page.waitForFunction(() => document.querySelector('.pulse-job')?.textContent.includes('已运行'));
    assert.match(await page.$eval('.pulse-job', el => el.textContent), /Job #75/);
    assert.equal(await page.$('.pulse-tracks'), null);
    if (liveApi) {
      live = true;
      queueTasks = [];
      await page.evaluate(() => localStorage.clear());
      await page.goto(base + '/viewer');
      await page.waitForSelector('.pulse-toggle', { visible: true });
      await page.click('.pulse-toggle');
      await page.waitForSelector('.pulse-gpu[tabindex]');
      assert.match(await page.$eval('.pulse-job', el => el.textContent), /暂无活动作业/);
      await new Promise(resolve => setTimeout(resolve, 250));
      await page.screenshot({ path: path.join(shots, 'live-nvml.png'), clip });
    }
    assert.deepEqual(pageErrors, []);
    console.log(`Compute Pulse verified. Browser screenshots: ${shots}`);
  } finally {
    await browser.close();
    for (const stream of streams) stream.end();
    server.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
