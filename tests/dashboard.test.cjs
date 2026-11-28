const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/xbm/web/app.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../src/xbm/web/index.html'), 'utf8');
const routes = source.slice(source.indexOf('const servicePrefix ='), source.indexOf('async function refreshAccounts()'));
for (const pathname of ['/', '/app/x-bookmark-sync', '/app/x-bookmark-sync/']) {
 test(`dashboard API and media links retain service mount at ${pathname}`, () => {
  const ctx = vm.createContext({URL, location:{pathname,origin:'https://nas.example'}, selectedAccount:'x:fixture'});
  vm.runInContext(routes,ctx);
  const prefix = pathname === '/' ? '' : '/app/x-bookmark-sync';
  assert.equal(vm.runInContext("serviceUrl('/api/access/status')",ctx),prefix+'/api/access/status');
  assert.equal(vm.runInContext("accountUrl('/api/media/42')",ctx),prefix+'/api/media/42?account=x%3Afixture');
  assert.equal(vm.runInContext("accountUrl('/api/runs?limit=1')",ctx),prefix+'/api/runs?limit=1&account=x%3Afixture');
 });
}

test('bookmarks offer a chronological stream layout by default', () => {
 assert.match(html, /<option value="stream">流式阅读<\/option>/);
 assert.match(source, /localStorage\.getItem\("xbm-layout"\) \|\| "stream"/);
 assert.match(source, /function bookmarks\(append = false\)/);
 assert.match(source, /function stream\(append = false\)/);
});

test('stream entries inline full text, media and archived article', () => {
 const streamSource = source.slice(source.indexOf('function stream('), source.indexOf('function articleSection('));
 const make = () => ({
   children: [],
   append(...nodes) { this.children.push(...nodes); return this; },
   addEventListener() {},
   setAttribute() {},
   replaceWith() {},
 });
 const ctx = vm.createContext({
   el: (tag, text, className) => Object.assign(make(), {tag, textContent:text, className}),
   author: () => make(), original: () => make(), badge: () => make(),
   date: () => '入库 2026-01-01', articleSection: () => make(),
   labels: {photo:'图片', done:'已下载'},
   accountUrl: (path) => path + '?account=acct',
   selectedIds: new Set(), selectedAccount:'acct', selectionStatus() {}, changeBookmarks() {},
   $: () => ({value:'0'}),
   items:[{tweet_id:'42', author:'作者', screen_name:'user', text:'完整正文',
     synced_at:1767225600, has_article:true, article_saved:true,
     media:[{id:7, kind:'photo', status:'done'}]}],
   renderedStreamCount:0,
   content: make(),
 });
 ctx.$ = () => ({value:'0', querySelector: () => ctx.content});
 vm.runInContext(streamSource, ctx);
 const entry = vm.runInContext(`streamEntry({
   tweet_id:'42', author:'作者', screen_name:'user', text:'完整正文',
   synced_at:1767225600, has_article:true, article_saved:true,
   media:[{id:7, kind:'photo', status:'done'}, {id:8, kind:'video', status:'failed', error:'网络错误'}]
 }, 'acct')`, ctx);
 const texts = [];
 const collect = (node) => {
   if (node.textContent) texts.push(node.textContent);
   (node.children || []).forEach(collect);
 };
 collect(entry);
 assert.ok(texts.includes('完整正文'));
 assert.ok(texts.some((t) => t.startsWith('入库时间：')));
 assert.ok(texts.some((t) => t.includes('网络错误')));
 assert.ok(!texts.some((t) => t.includes('查看详情')));
 assert.equal(ctx.content.children.length, 0);
 const appended = vm.runInContext("stream(true)", ctx);
 assert.equal(appended, ctx.content);
 assert.equal(ctx.content.children.length, 1);
});

test('stream loads older bookmarks by ingestion time without dropping selections', async () => {
 const loadSource = source.slice(source.indexOf('async function load('), source.indexOf('function navigate()'));
 const called = [];
 const rendered = [];
 const ctx = vm.createContext({
   generation:0, loading:false, layout:'stream', offset:0, total:100,
   items:[{tweet_id:'1'}], streamOffset:24, limit:24,
   view:'bookmarks', selectedIds:new Set(['1']),
   URLSearchParams,
   api(path) { called.push(path); return {items:[{tweet_id:'2'}], total:100}; },
   render(append) { rendered.push(append); },
   selectionStatus() {}, notice() {},
   setTimeout() {},
   document: {
     body:{classList:{add(){},remove(){}}},
     documentElement:{scrollHeight:5000},
   },
   $: () => ({value:''}),
 });
 vm.runInContext(loadSource, ctx);
 await vm.runInContext('load(true)', ctx);
 assert.match(called[0], /offset=24/);
 assert.equal(ctx.items.length, 2);
 assert.equal(ctx.streamOffset, 48);
 assert.deepEqual(rendered, [true]);
 assert.ok(ctx.selectedIds.has('1'));
 await vm.runInContext('load(false)', ctx);
 assert.match(called[1], /offset=0/);
 assert.equal(ctx.streamOffset, 24);
 assert.equal(ctx.items.length, 1);
 assert.deepEqual(rendered, [true, false]);
});

test('failed downloads offer a confirmed remove action', async () => {
 const downloadSource = source.slice(source.indexOf('function downloads('), source.indexOf('function render('));
 const make = () => ({
   children: [], listeners: {},
   append(...nodes) { this.children.push(...nodes); return this; },
   addEventListener(kind, fn) { this.listeners[kind] = fn; },
   setAttribute() {},
 });
 const calls = [], notices = [], holder = {};
 let loads = 0, confirmMessage = '';
 const ctx = vm.createContext({
   el: (tag, text, className) => Object.assign(make(), {tag, textContent:text, className}),
   table: (headings) => { const wrap = make(), body = make(); holder.body = body; return [wrap, body]; },
   badge: () => make(), labels: {photo:'图片', failed:'下载失败'},
   authorLabel: (item) => item.author + ' (@' + item.screen_name + ')',
   items: [{id:7, tweet_id:'123', kind:'photo', status:'failed', author:'原作者', screen_name:'author',
     bytes:0, total_bytes:0, speed:0, updated_at:0, retries:3, error:'网络错误', next_retry_at:0}],
   api: async (path, options) => { calls.push({path, options}); return {ok:true}; },
   notice: (message) => notices.push(message),
   load: async () => { loads++; },
   confirmAction: async (message) => { confirmMessage = message; return true; },
   accountUrl: (path) => path, bytes: () => '0 B', date: () => '', Date,
 });
 vm.runInContext(downloadSource, ctx);
 vm.runInContext('downloads()', ctx);
 const row = holder.body.children[0];
 const cells = row.children;
 assert.equal(cells[0].textContent, '原作者 (@author)');
 const action = cells[cells.length - 1];
 const buttons = action.children.filter((node) => node.tag === 'button');
 assert.equal(buttons.length, 2);
 assert.equal(buttons[0].textContent, '立即重试');
 assert.equal(buttons[1].textContent, '移除');
 await buttons[1].listeners.click();
 assert.match(confirmMessage, /移除这条失败任务/);
 assert.equal(calls.length, 1);
 assert.equal(calls[0].path, '/api/downloads/7/remove');
 assert.equal(calls[0].options.method, 'POST');
 assert.equal(calls[0].options.headers['X-XBM-Action'], 'remove');
 assert.equal(loads, 1);
 assert.ok(notices.some((message) => message.includes('已移除')));
});

test('author labels use the original handle and ignore the /i/ placeholder', () => {
 const authorSource = source.slice(source.indexOf('function authorHandle('), source.indexOf('function original('));
 const make = () => ({children:[], append(...nodes){this.children.push(...nodes); return this;}});
 const ctx = vm.createContext({
   el: (tag, text, className) => Object.assign(make(), {tag, textContent:text, className}),
 });
 vm.runInContext(authorSource, ctx);
 const label = (item) => vm.runInContext('authorLabel(' + JSON.stringify(item) + ')', ctx);
 assert.equal(label({author:'', screen_name:'i'}), '未知作者');
 assert.equal(label({author:'', screen_name:'realuser'}), '@realuser');
 assert.equal(label({author:'原博主', screen_name:'realuser'}), '原博主 (@realuser)');
 const node = vm.runInContext("author({author:'', screen_name:'i'})", ctx);
 const texts = [];
 const collect = (n) => { if (n.textContent) texts.push(n.textContent); (n.children||[]).forEach(collect); };
 collect(node);
 assert.ok(texts.includes('未知作者'));
 assert.ok(!texts.includes('@i'));
});

test('media export wizard submits kind and destination with origin guard', async () => {
 const fs = require('fs');
 const html = fs.readFileSync(require('path').join(__dirname, '../src/xbm/web/index.html'), 'utf8');
 assert.match(html, /id="export-open"/);
 assert.match(html, /id="export-dialog"/);
 assert.match(html, /id="export-kind"/);
 assert.match(html, /id="export-destination"/);
 assert.match(source, /async?\s*\(\)\s*=>\s*\{[\s\S]*?\/api\/export/);
 assert.match(source, /X-XBM-Action':'export'/);
 assert.match(source, /body:JSON\.stringify\(\{kind, destination\}\)/);
 assert.match(source, /function exportProgress\(job\)/);
 assert.match(source, /api\('\/api\/export\/' \+ job\.id\)/);
 assert.match(source, /已复制 \$\{job\.copied\} 个文件/);
});

test('article backfill wizard and richer bookmark filters exist', () => {
 const fs = require('fs');
 const html = fs.readFileSync(require('path').join(__dirname, '../src/xbm/web/index.html'), 'utf8');
 for (const id of ['articles-open','articles-dialog','articles-fetch','article-filter','time-filter']) {
  assert.ok(html.includes('id="' + id + '"'), 'missing ' + id);
 }
 assert.match(source, /params\.set\("article", \$\("article-filter"\)\.value\)/);
 assert.match(source, /\/api\/articles\/missing/);
 assert.match(source, /\/api\/articles\/fetch/);
});
