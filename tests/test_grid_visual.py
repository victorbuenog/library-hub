"""Grid presentation contract using synthetic, local snapshots only."""
from datetime import date
from pathlib import Path

from hub.providers import LibraryItem, Snapshot
from test_covers import cover_portal  # noqa: F401


def test_grid_preserves_details_and_escapes_titles(cover_portal):
    client, store, *_ = cover_portal
    store.save_snapshot('paloalto', Snapshot((
        LibraryItem('loan', '<script>untrusted</script> long title', 'Checked out',
                    due_date=date(2020, 1, 1), item_id='one', author='Synthetic author', format='BK'),
        LibraryItem('loan', 'No artwork', 'Checked out', item_id='two',
                    format='Unclassified', material_scope='unclassified'),
        LibraryItem('hold', 'Synthetic hold', 'Ready', pickup_deadline=date(2030, 1, 1),
                    item_id='three', pickup_location='Main', format='DVD'),
    )))
    page = client.get('/?view=grid').text
    assert '&lt;script&gt;untrusted&lt;/script&gt; long title' in page
    assert '<script>untrusted</script>' not in page
    for text in ('Synthetic author', 'Palo Alto City Library', 'Card: My card', 'Deadline passed',
                 'Format not verified', 'No deadline reported', 'data-cover-url="/covers/'):
        assert text in page
    holds = client.get('/?tab=holds&view=grid').text
    for text in ('Synthetic hold', 'Pickup: Main', 'Pick up by', '2030-01-01'):
        assert text in holds
    assert 'item-grid' not in client.get('/?view=list').text


def test_grid_scoped_responsive_and_contained_art():
    css = (Path(__file__).parents[1] / 'hub/static/style.css').read_text()
    grid = css.split('/* Collection grid only:')[-1]
    assert 'object-fit:contain' in grid
    assert '.item-card .cover-image:not(.cover-loaded)' in grid
    assert '.item-card .media-art.cover-loaded>span' in grid
    assert 'grid-template-columns:96px minmax(0,1fr)' in grid
    assert 'overflow-wrap:anywhere' in grid
    assert 'height:auto' in grid


def test_cover_events_and_cached_image():
    """Execute the production handlers against a tiny DOM, including sync cache hits."""
    import shutil
    import subprocess
    import pytest

    if not shutil.which('node'):
        pytest.skip('node is required for the dependency-free JavaScript harness')
    script = r"""
const assert = require('assert'), vm = require('vm'), fs = require('fs');
const source = fs.readFileSync(process.argv[1], 'utf8');
function classes() {
  const s = new Set();
  return {toggle(k, v) { v ? s.add(k) : s.delete(k); }, contains(k) { return s.has(k); }};
}
async function run(mode) {
  let observed, requests = 0, assigned = false;
  const art = {classList: classes()}, handlers = {};
  const img = {dataset: {coverUrl: '/covers/' + 'a'.repeat(32)}, classList: classes(),
    naturalWidth: 0, complete: false, closest: () => art,
    addEventListener: (event, fn) => { (handlers[event] ||= []).push(fn); },
    set src(value) {
      assert(handlers.load && handlers.error); assigned = true;
      if (mode === 'cached') { this.complete = true; this.naturalWidth = 12; handlers.load.forEach(fn => fn()); }
    }};
  const ctx = {document: {querySelectorAll: () => [img], querySelector: () => null},
    IntersectionObserver: class { constructor(cb) { observed = cb; } observe() {} unobserve() {} },
    fetch: async () => { requests++; return {status: mode === 'pending' ? 204 : 200, headers: {get: () => null}, blob: async () => ({type: 'image/jpeg'})}; },
    window: {addEventListener: () => {}},
    URL: {createObjectURL: () => 'blob:synthetic', revokeObjectURL: () => {}},
    setTimeout: () => {}};
  vm.runInNewContext(source, ctx);
  assert(!img.classList.contains('cover-loaded') && !art.classList.contains('cover-loaded'));
  observed([{isIntersecting: true, target: img}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(requests, 1);
  if (mode === 'pending') { assert(!assigned); return; }
  assert(assigned);
  if (mode === 'cached') assert(art.classList.contains('cover-loaded'));
  else {
    assert(!art.classList.contains('cover-loaded'));
    img.naturalWidth = 0; handlers.load.forEach(fn => fn());
    assert(!art.classList.contains('cover-loaded'));
    img.naturalWidth = 12; handlers.load.forEach(fn => fn());
    assert(img.classList.contains('cover-loaded') && art.classList.contains('cover-loaded'));
  }
  handlers.error.forEach(fn => fn());
  assert(!img.classList.contains('cover-loaded') && !art.classList.contains('cover-loaded'));
}
(async () => { for (const mode of ['pending', 'normal', 'cached']) await run(mode); })()
  .catch(e => { console.error(e); process.exit(1); });
"""
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')],
                   check=True, timeout=10)


def test_pagehide_stops_pending_cover_polling_and_queue():
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    script = r'''
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const win = {}, timers = [], calls = [];
let observer;
const images = Array.from({length: 10}, (_, i) => ({
  dataset: {coverUrl: '/covers/' + String(i).padStart(32, 'a')},
  classList: {toggle() {}}, closest: () => null, addEventListener() {}
}));
const ctx = {
  document: {querySelectorAll: () => images, querySelector: () => null},
  window: {addEventListener: (event, fn) => win[event] = fn},
  IntersectionObserver: class {constructor(fn) {observer = fn} observe() {} unobserve() {}},
  fetch: async url => {calls.push(url); return {status: 204}},
  URL: {revokeObjectURL() {}}, setTimeout: fn => timers.push(fn)
};
(async () => {
  vm.runInNewContext(source, ctx);
  observer(images.slice(0, 9).map(target => ({isIntersecting: true, target})));
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(calls.length, 8); // Eight pending polls; ninth is queued.
  assert.strictEqual(timers.length, 8);
  assert.strictEqual(typeof win.pagehide, 'function');
  win.pagehide();
  observer([{isIntersecting: true, target: images[9]}]);
  while (timers.length) {
    timers.shift()();
    await new Promise(resolve => setImmediate(resolve));
    assert.strictEqual(calls.length, 8);
  }
})().catch(error => {console.error(error); process.exit(1)});
'''
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')],
                   check=True, timeout=10)


def test_grid_csp_is_scoped(cover_portal):
    client, *_ = cover_portal
    grid = client.get('/?view=grid').headers['content-security-policy']
    plain = client.get('/?view=list').headers['content-security-policy']
    assert "img-src 'self' blob:" in grid
    assert "img-src 'self';" in plain and 'blob:' not in plain


def test_object_urls_revoked_on_load_error_and_teardown():
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    script = r'''
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
async function run(event) {
  const handlers = {}, windowHandlers = {}, revoked = [];
  const img = {dataset: {coverUrl: '/covers/' + 'a'.repeat(32)}, naturalWidth: 1,
    classList: {toggle() {}}, closest: () => null,
    addEventListener: (e, f) => (handlers[e] ||= []).push(f)};
  let observer;
  const ctx = {document: {querySelectorAll: () => [img], querySelector: () => null},
    window: {addEventListener: (e, f) => windowHandlers[e] = f},
    IntersectionObserver: class {constructor(cb) {observer = cb} observe() {} unobserve() {}},
    fetch: async () => ({status: 200, headers: {get: () => null}, blob: async () => ({type: 'image/jpeg'})}),
    URL: {createObjectURL: () => 'blob:one', revokeObjectURL: u => revoked.push(u)}, setTimeout};
  vm.runInNewContext(source, ctx);
  observer([{isIntersecting: true, target: img}]);
  await new Promise(resolve => setImmediate(resolve));
  if (event === 'pagehide') windowHandlers.pagehide();
  else handlers[event].forEach(f => f());
  windowHandlers.pagehide();
  assert.deepStrictEqual(revoked, ['blob:one']);
}
(async () => {for (const e of ['load','error','pagehide']) await run(e)})().catch(e => {console.error(e); process.exit(1)});
'''
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')], check=True)


def test_decode_report_retries_and_stops_on_pagehide():
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    script = r'''
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
async function run(hide) {
  const handlers = {}, win = {}, revoked = [], reports = [], timers = [];
  let observe;
  const img = {dataset: {coverUrl: '/covers/' + 'a'.repeat(32)}, naturalWidth: 0,
    classList: {toggle() {}}, closest: () => null,
    addEventListener: (event, fn) => (handlers[event] ||= []).push(fn)};
  const ctx = {document: {querySelectorAll: () => [img], querySelector: () => ({value:'csrf'})},
    window: {addEventListener: (event, fn) => win[event] = fn},
    IntersectionObserver: class {constructor(fn) {observe = fn} observe() {} unobserve() {}},
    fetch: async (url, opts) => {
      if (opts.method === 'POST') { reports.push(opts.body); return {status: reports.length < 3 ? 503 : 204}; }
      return {status: 200, headers: {get: () => 'b'.repeat(64)}, blob: async () => ({type:'image/jpeg'})};
    }, URLSearchParams,
    URL: {createObjectURL: () => 'blob:test', revokeObjectURL: u => revoked.push(u)},
    setTimeout: fn => timers.push(fn)};
  vm.runInNewContext(source, ctx);
  observe([{isIntersecting:true, target:img}]);
  await new Promise(r => setImmediate(r));
  handlers.error.forEach(fn => fn());
  await new Promise(r => setImmediate(r));
  assert.strictEqual(reports.length, 1);
  assert.strictEqual(reports[0].get('digest'), 'b'.repeat(64));
  if (hide) { win.pagehide(); win.pageshow({persisted:true}); }
  while (timers.length) { timers.shift()(); await new Promise(r => setImmediate(r)); }
  assert.strictEqual(reports.length, hide ? 1 : 3);
  win.pagehide();
  assert.deepStrictEqual(revoked, ['blob:test']);
}
(async () => {await run(false); await run(true)})().catch(e => {console.error(e); process.exit(1)});
'''
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')], check=True)


def test_bfcache_restores_unfinished_covers_without_stale_work():
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    script = r"""
const vm = require('vm'), fs = require('fs'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
const tick = () => new Promise(r => setImmediate(r));
const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => {resolve=a; reject=b}); return {promise, resolve, reject}; };
const win = {}, timers = [], calls = [], observers = [], revoked = [], created = [];
const blobWait = deferred();
const images = Array.from({length: 11}, (_, i) => {
  const handlers = {}, classes = new Set();
  return {id:i, dataset:{coverUrl:'/covers/' + String(i).padStart(32, 'a')}, naturalWidth:0,
    classList:{toggle(k,v) {v ? classes.add(k) : classes.delete(k)}}, closest:() => null,
    addEventListener(e, fn, opts) { (handlers[e] ||= []).push({fn, once:opts && opts.once}); },
    set src(v) { this.assigned = v; this.naturalWidth = 4;
      for (const h of [...(handlers.load || [])]) { h.fn(); if (h.once) handlers.load.splice(handlers.load.indexOf(h), 1); }
    }};
});
const good = () => ({status:200, headers:{get:() => null}, blob:async () => ({type:'image/jpeg'})});
const ctx = {document:{querySelectorAll:() => images, querySelector:() => null},
  window:{addEventListener:(e,f) => win[e]=f},
  IntersectionObserver:class {constructor(cb) {this.cb=cb; this.seen=[]; observers.push(this)}
    observe(img) {this.seen.push(img)} unobserve() {} disconnect() {this.disconnected=true}},
  fetch:(url) => {const d=deferred(); calls.push({url, ...d}); return d.promise},
  URL:{createObjectURL:() => {const u='blob:'+created.length; created.push(u); return u}, revokeObjectURL:u => revoked.push(u)},
  setTimeout:fn => timers.push(fn)};
(async () => {
  vm.runInNewContext(source, ctx);
  const old=observers[0];
  old.cb(images.slice(0,10).map(target => ({target,isIntersecting:true})));
  assert.strictEqual(calls.length,8); // Two queued; one not visible.
  calls[0].resolve({status:204});
  calls[1].resolve({status:200, blob:() => blobWait.promise});
  await tick(); assert.strictEqual(timers.length,1);
  win.pagehide(); assert(old.disconnected);
  win.pageshow({persisted:true});
  const fresh=observers[1]; assert.strictEqual(fresh.seen.length,11);
  fresh.cb(images.slice(0,10).map(target => ({target,isIntersecting:true})));
  fresh.cb([{target:images[0],isIntersecting:true}]); // duplicate observer delivery
  assert.strictEqual(calls.length,16);
  timers.shift()(); blobWait.resolve({type:'image/jpeg'});
  calls[2].resolve(good()); calls[3].reject(new Error('old failure'));
  for (let i=4;i<8;i++) calls[i].resolve({status:204});
  await tick(); await tick();
  assert.strictEqual(calls.length,16); // stale finally must not release new slots
  assert.deepStrictEqual(created,[]);
  calls[8].resolve(good()); await tick(); await tick();
  assert.strictEqual(calls.length,17); // fresh completion releases exactly one slot
  assert(images[0].assigned); assert.deepStrictEqual(revoked,['blob:0']); // cached load
  fresh.cb([{target:images[10],isIntersecting:true}]);
  for (let i=9;i<17;i++) calls[i].resolve(good());
  await tick(); await tick();
  assert.strictEqual(calls.length,19); // remaining queued and newly visible
  calls[17].resolve(good()); calls[18].resolve(good()); await tick();
  assert(images.every(i => i.assigned));
  win.pagehide(); win.pageshow({persisted:true});
  assert.strictEqual(observers[2].seen.length,0); // completed images stay completed
  assert.strictEqual(revoked.length,11);
})().catch(e => {console.error(e); process.exit(1)});
"""
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')],
                   check=True, timeout=10)


def test_bfcache_restarts_image_awaiting_decode():
    import shutil
    import subprocess
    import pytest
    if not shutil.which('node'):
        pytest.skip('node required')
    script = r"""
const vm=require('vm'), fs=require('fs'), assert=require('assert');
const win={}, observers=[], revoked=[], handlers={}, urls=[];
const img={dataset:{coverUrl:'/covers/'+'a'.repeat(32)}, naturalWidth:1,
  classList:{toggle(){}}, closest:()=>null,
  addEventListener:(e,f) => (handlers[e] ||= []).push(f),
  set src(v) {urls.push(v)}};
const ctx={document:{querySelectorAll:()=>[img], querySelector:()=>null},
  window:{addEventListener:(e,f)=>win[e]=f},
  IntersectionObserver:class {constructor(cb){this.cb=cb;this.seen=[];observers.push(this)} observe(i){this.seen.push(i)} unobserve(){} disconnect(){}},
  fetch:async()=>({status:200,headers:{get:()=>null},blob:async()=>({type:'image/jpeg'})}),
  URL:{createObjectURL:()=> 'blob:'+urls.length,revokeObjectURL:u=>revoked.push(u)},setTimeout};
(async()=>{
  vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),ctx);
  observers[0].cb([{target:img,isIntersecting:true}]);
  await new Promise(r=>setImmediate(r)); assert.deepStrictEqual(urls,['blob:0']);
  win.pagehide(); assert.deepStrictEqual(revoked,['blob:0']);
  win.pageshow({persisted:true}); assert.strictEqual(observers[1].seen.length,1);
  observers[1].cb([{target:img,isIntersecting:true}]);
  await new Promise(r=>setImmediate(r)); assert.deepStrictEqual(urls,['blob:0','blob:1']);
  handlers.load.forEach(f=>f()); assert.deepStrictEqual(revoked,['blob:0','blob:1']);
})().catch(e=>{console.error(e);process.exit(1)});
"""
    subprocess.run(['node', '-e', script, str(Path(__file__).parents[1] / 'hub/static/covers.js')],
                   check=True, timeout=10)
