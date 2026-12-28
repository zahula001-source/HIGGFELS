const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync('static/index.html', 'utf8');
const source = html.slice(html.indexOf('    // ===== HÀNG ĐỢI TẠO ACC:'), html.indexOf('    // ================= BATCH CHECK FREE GEN'));

function fixture(replies) {
  const timers = [];
  const calls = [];
  const node = {checked: true, style: {}, dataset: {}, setAttribute() {}, querySelectorAll() { return []; }};
  const context = {
    console, Map, Number, Math,
    window: {}, localStorage: {getItem() { return '3'; }, setItem() {}},
    j2Config: {enabled: false, mode: 'shared'},
    document: {getElementById() { return node; }, querySelectorAll() { return []; }, addEventListener() {}},
    showToast() {}, esc(value) { return value; },
    setTimeout(fn) { const timer = {fn}; timers.push(timer); return timer; },
    clearTimeout(timer) { if (timer) timer.cancelled = true; },
    fetch: async url => {
      calls.push(url);
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      return {ok: reply.ok !== false, json: async () => reply};
    },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  const realStart = context.startSignup1v1ForProfile;
  context.startSignup1v1ForProfile = (id, wave, lane) => {
    calls.push('start:' + id + (lane ? ':' + lane.keyId : ''));
    const task = {};
    context.window._signup1v1Active.set(id, task);
    if (wave) wave.entries.push({id, done: false, tag: null});
    if (lane) {
      task.pool = context.window._signupPool;
      task.poolLane = lane;
      task.poolEntry = {id, done: false, tag: null};
      lane.entries.push(task.poolEntry);
    }
  };
  return {context, timers, calls, realStart};
}

function wave(tags) {
  return {entries: tags.map((tag, i) => ({id: String(i), tag, done: true})), preparing: false, timer: null, error: ''};
}
async function flush() { for (let i = 0; i < 8; i++) await Promise.resolve(); }

async function run() {
  {
    const calls = [];
    const autoSource = html.slice(html.indexOf('    async function autoSignup('), html.indexOf('    async function callAutoSignupApi('));
    const ctx = {
      allProfiles: [{id: 'profile', running: true}],
      document: {getElementById() { return null; }, createElement() { return {style: {}, remove() {}}; }, body: {appendChild() {}}},
      localStorage: {getItem() { return null; }}, profileEngine() { return 'chrome'; }, getHmaRegion() { return 'europe'; },
      setTimeout() {}, loadProfiles() {}, alert() {}, selectedFreeGenSteps() { return ['genjutsu']; }, ensureFreeGenStepsSupported: async () => true,
      fetch: async url => { calls.push(url); return {ok: true, json: async () => ({running: false, ok: true})}; },
      callAutoSignupApi() { throw new Error('must launch Chrome, not reuse stale UI state'); },
    };
    vm.createContext(ctx);
    vm.runInContext(autoSource, ctx);
    assert.strictEqual(await ctx.autoSignup('profile'), true);
    assert.deepStrictEqual(calls, ['/api/profiles/profile/signup-status', '/api/profiles/profile/launch']);
  }
  {
    const f = fixture([]);
    const w = f.context.window._signupWave = wave([null]);
    f.context.handleAutoSignupClick('0', {dataset: {}});
    assert.deepStrictEqual(f.calls, ['start:0']);
    assert.strictEqual(w.entries.length, 1);
    assert.strictEqual(w.entries[0].done, false);
  }
  {
    const f = fixture([]);
    f.context.j2Config = {enabled: true, mode: 'pool', pool_key_ids: ['k1', 'k2', 'k3']};
    f.context.window._signup1v1Limit = 2;
    for (const id of ['A', 'B']) await f.context.handleAutoSignupClick(id, {dataset: {}});
    assert.deepStrictEqual(f.calls, ['start:A:k1', 'start:B:k2']);
  }
  {
    const f = fixture([{state: 'rotated'}]);
    const w = f.context.window._signupWave = wave(['không free', 'free gen 720p', 'free gen 720p']);
    f.context.handleAutoSignupClick('0', {dataset: {}});
    await flush();
    assert.deepStrictEqual(f.calls, ['/api/j2proxy/auto-rotate-shared', 'start:0']);
    assert.notStrictEqual(f.context.window._signupWave, w);
  }
  {
    const f = fixture([]);
    const w = f.context.window._signupWave = wave(['không free', 'free gen 720p', null]);
    w.entries[2].done = false;
    f.context.window._signup1v1Active.set('2', {});
    f.context.handleAutoSignupClick('0', {dataset: {}});
    assert.strictEqual(f.context.window._signup1v1Queue[0], '0');
    assert.deepStrictEqual(f.calls, []);
  }
  {
    const f = fixture([]); f.context.window._signupWave = wave(['Free gen 720p', 'free gen 480p', 'Free gen 720p']);
    f.context.window._signup1v1Queue.push('next');
    await f.context.prepareNextSignupWave(f.context.window._signupWave);
    assert.deepStrictEqual(f.calls, ['start:next']);
  }
  for (const state of ['rotated', 'disabled', 'private']) {
    const f = fixture([{state}]); f.context.window._signupWave = wave(['free gen 720p', 'không free', 'free gen 720p']);
    f.context.window._signup1v1Queue.push('next');
    await f.context.prepareNextSignupWave(f.context.window._signupWave);
    assert.deepStrictEqual(f.calls, ['/api/j2proxy/auto-rotate-shared', 'start:next']);
  }
  {
    const f = fixture([{state: 'cooldown', wait_seconds: 20}, {state: 'rotated'}]);
    const w = f.context.window._signupWave = wave(['free gen 720p', 'không free', 'free gen 720p']);
    f.context.window._signup1v1Queue.push('next');
    await f.context.prepareNextSignupWave(w);
    f.context.drainSignup1v1Queue(); f.context.drainSignup1v1Queue();
    assert.strictEqual(f.calls.length, 1);
    f.timers[0].fn(); await flush();
    assert.deepStrictEqual(f.calls, ['/api/j2proxy/auto-rotate-shared', '/api/j2proxy/auto-rotate-shared', 'start:next']);
  }
  {
    const f = fixture([new Error('offline'), {state: 'rotated'}]);
    const w = f.context.window._signupWave = wave(['free gen 720p', 'không free', 'free gen 720p']);
    f.context.window._signup1v1Queue.push('next');
    await f.context.prepareNextSignupWave(w);
    assert(w.error); assert.strictEqual(f.calls.length, 1);
    f.context.retrySignupWave(); await flush();
    assert.strictEqual(f.calls.at(-1), 'start:next');
  }
  {
    const f = fixture([{state: 'rotated'}]); const w = f.context.window._signupWave = wave(['free gen 720p', null, 'free gen 720p']);
    f.context.window._signup1v1Queue.push('next');
    await f.context.prepareNextSignupWave(w);
    assert.deepStrictEqual(f.calls, ['/api/j2proxy/auto-rotate-shared', 'start:next']);
  }
  {
    const f = fixture([]);
    let resolve;
    f.context.fetch = () => new Promise(done => { resolve = done; });
    const w = f.context.window._signupWave = wave(['free gen 720p', 'không free', 'free gen 720p']);
    f.context.window._signup1v1Queue.push('old');
    const pending = f.context.prepareNextSignupWave(w);
    f.context.cancelAllSignup1v1Queue();
    resolve({ok: true, json: async () => ({state: 'cooldown', wait_seconds: 20})});
    await pending;
    assert.strictEqual(f.context.window._signup1v1Queue.length, 0);
    assert.strictEqual(f.timers.length, 0);
    assert.deepStrictEqual(f.calls, []);
  }
  {
    const old = {result_id: 'old', result_done: true, result_tag: 'free gen 720p'};
    const current = {result_id: 'new', result_done: true, result_tag: 'không free'};
    const f = fixture([old, old, current, current]);
    f.context.autoSignup = async () => true;
    const w = f.context.window._signupWave = wave([]);
    await f.realStart('profile', w);
    f.timers.shift().fn(); await flush();
    assert(f.context.window._signup1v1Active.has('profile'));
    assert.strictEqual(w.entries[0].tag, null);
    f.timers.shift().fn(); await flush();
    f.timers.shift().fn(); await flush();
    assert.strictEqual(w.entries[0].tag, 'không free');
  }
  {
    const old = {result_id: 'old', result_done: true, result_tag: 'free gen 720p'};
    const closed = {result_id: 'new', result_done: false, running: false, signing_up: false};
    const f = fixture([old, closed, closed]);
    f.context.autoSignup = async () => true;
    const w = f.context.window._signupWave = wave([]);
    await f.realStart('profile', w);
    f.timers.shift().fn(); await flush();
    f.timers.shift().fn(); await flush();
    assert(!f.context.window._signup1v1Active.has('profile'));
    assert.strictEqual(w.entries[0].tag, null);
  }
  {
    const f = fixture([{state: 'rotated'}]);
    f.context.j2Config = {enabled: true, mode: 'pool', pool_key_ids: ['k1', 'k2']};
    for (const id of ['A', 'B', 'C']) await f.context.handleAutoSignupClick(id, {dataset: {}});
    assert.deepStrictEqual(f.calls, ['start:A:k1', 'start:B:k2', 'start:C:k1']);
    for (const id of ['A', 'B', 'C']) {
      const task = f.context.window._signup1v1Active.get(id);
      task.resultTag = id === 'B' ? 'không free' : 'free gen 1 720p';
      f.context.onSignup1v1ProfileFinished(id, task);
    }
    for (const id of ['D', 'E', 'F']) await f.context.handleAutoSignupClick(id, {dataset: {}});
    await flush();
    assert.deepStrictEqual(f.calls.filter(call => call.startsWith('/api/')), ['/api/j2proxy/auto-rotate-pool/k2']);
    assert(f.calls.includes('start:D:k1'));
    assert(f.calls.includes('start:E:k2'));
    assert(f.calls.includes('start:F:k1'));
  }
  {
    const f = fixture([{state: 'rotated'}]);
    f.context.j2Config = {enabled: true, mode: 'pool', pool_key_ids: ['k1', 'k2']};
    f.context.window._signup1v1Limit = 4;
    for (const id of ['A','B','C','D','E']) await f.context.handleAutoSignupClick(id, {dataset:{}});
    assert.deepStrictEqual(f.calls, ['start:A:k1','start:B:k2','start:C:k1','start:D:k2']);
    for (const id of ['A','C']) {
      const task = f.context.window._signup1v1Active.get(id);
      task.resultTag = id === 'A' ? null : 'free gen 1 720p';
      f.context.onSignup1v1ProfileFinished(id, task);
    }
    await flush();
    assert(f.calls.includes('/api/j2proxy/auto-rotate-pool/k1'));
    assert(f.calls.includes('start:E:k1'));
  }
  {
    const f = fixture([{state: 'rotated'}]);
    f.context.j2Config = {enabled: true, mode: 'pool', pool_key_ids: ['k1', 'k2']};
    f.context.window._signup1v1Limit = 2;
    for (const id of ['A','B','C','D','E']) await f.context.handleAutoSignupClick(id, {dataset:{}});
    f.context.setSignupConcurrency(3);
    assert.strictEqual(f.context.window._signupPendingLimit, 3);
    assert.deepStrictEqual(f.calls, ['start:A:k1', 'start:B:k2']);
    const first = f.context.window._signup1v1Active.get('A');
    first.resultTag = 'không free';
    f.context.onSignup1v1ProfileFinished('A', first);
    assert.deepStrictEqual(f.calls, ['start:A:k1', 'start:B:k2']);
    const second = f.context.window._signup1v1Active.get('B');
    second.resultTag = 'free gen 1 720p';
    f.context.onSignup1v1ProfileFinished('B', second);
    await flush();
    assert.strictEqual(f.context.window._signup1v1Limit, 3);
    assert.strictEqual(f.context.window._signupPendingLimit, null);
    assert(f.calls.includes('/api/j2proxy/auto-rotate-pool/k1'));
    assert.strictEqual(f.context.window._signup1v1Active.size, 3);
    assert.strictEqual(f.context.window._signup1v1Queue.length, 0);
  }
  {
    const f = fixture([]);
    f.context.window._signup1v1Limit = 2;
    for (const id of ['A','B','C']) await f.context.handleAutoSignupClick(id, {dataset:{}});
    const finish = (id, tag, note = '') => {
      const task = f.context.window._signup1v1Active.get(id);
      task.resultTag = tag;
      task.resultNote = note;
      f.context.onSignup1v1ProfileFinished(id, task);
    };
    finish('A', null, 'Cần đăng nhập thủ công');
    finish('B', 'free gen 1 720p');
    finish('C', 'không free');
    await flush();
    assert.strictEqual(f.calls.filter(x => x === 'start:A').length, 2);
    finish('A', null);
    await flush();
    assert.strictEqual(f.calls.filter(x => x === 'start:A').length, 2);
    assert.strictEqual(f.calls.filter(x => x === 'start:B').length, 1);
  }
  console.log('Signup wave tests passed');
}
run().catch(error => { console.error(error); process.exitCode = 1; });
