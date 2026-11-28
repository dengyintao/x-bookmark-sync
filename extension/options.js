/* options.js */
async function allowServer(serverUrl) {
  const url = new URL(nasOrigin(serverUrl));
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.pathname !== '/' || url.search || url.hash) {
    throw new Error('请填写完整的 HTTP/HTTPS 服务地址，例如 http://192.168.192.2:8765');
  }
  const allowed = await chrome.permissions.request({ origins: [url.origin + '/*'] });
  if (!allowed) throw new Error('需要允许访问 NAS 地址才能同步');
}
async function load() {
  const cfg = await chrome.storage.sync.get({ serverUrl: 'http://192.168.1.10:8765', intervalMinutes: 60 });
  document.getElementById('serverUrl').value = cfg.serverUrl;
  document.getElementById('intervalMinutes').value = cfg.intervalMinutes;
}
document.getElementById('save').addEventListener('click', async function () {
  const serverUrl = document.getElementById('serverUrl').value.trim().replace(/\/+$/, '');
  const intervalMinutes = Math.max(15, parseInt(document.getElementById('intervalMinutes').value, 10) || 60);
  try {
  await allowServer(serverUrl);
  await chrome.storage.sync.set({ serverUrl: serverUrl, intervalMinutes: intervalMinutes });
  chrome.alarms.create('xbm-sync', { periodInMinutes: intervalMinutes });
  setMsg('已保存');
  await showQueueTargets();
  } catch (e) { setMsg(e.message); }
});
document.getElementById('test').addEventListener('click', async function () {
  const serverUrl = document.getElementById('serverUrl').value.trim().replace(/\/+$/, '');
  try {
    await allowServer(serverUrl);
    const health = await nasRequest(serverUrl, '/api/health', {}, false);
    const info = await health.json();
    if (!health.ok || info.service !== 'xbm' || info.protocol_version !== 1 || !info.pairing_required)
      throw new Error('服务版本不支持安全配对，请先升级 NAS 服务');
    const r = await nasRequest(serverUrl, '/api/client/status');
    const j = await r.json();
    if (!r.ok || !j.ok) throw new Error('HTTP ' + r.status);
    setMsg('连接正常 · NAS ' + info.version + ' · 扩展 ' + chrome.runtime.getManifest().version + '。下一步：打开 X 书签页，在扩展弹窗开始自动采集。');
  } catch (e) {
    setMsg('连接失败：' + e.message);
  }
});
function setMsg(t) { document.getElementById('msg').textContent = t; }

async function showQueueTargets() {
  const queueKey = 'xbm_pending_queue';
  const data = await chrome.storage.local.get({ [queueKey]: [] });
  const groups = {};
  for (const t of data[queueKey]) {
    const target = t._xbm_target || '旧版本数据（未标记目标）';
    groups[target] = (groups[target] || 0) + 1;
  }
  const entries = Object.entries(groups);
  const info = document.getElementById('queueInfo');
  const migrate = document.getElementById('migrateQueue');
  if (!entries.length) { info.textContent = '当前没有待传数据。'; migrate.hidden = true; return; }
  const current = document.getElementById('serverUrl').value.trim().replace(/\/+$/, '');
  let origin = '';
  try { origin = nasOrigin(current); } catch (_) {}
  const foreign = entries.filter(([target]) => target !== origin && target !== '旧版本数据（未标记目标）');
  info.textContent = entries.map(([target, count]) => `${target}：${count} 条`).join('\n');
  migrate.hidden = !foreign.length || !origin;
  migrate.textContent = `把 ${foreign.reduce((n, [, c]) => n + c, 0)} 条待传数据迁到 ${origin}`;
}
document.getElementById('migrateQueue').addEventListener('click', async () => {
  const queueKey = 'xbm_pending_queue';
  const current = document.getElementById('serverUrl').value.trim().replace(/\/+$/, '');
  let origin;
  try { origin = nasOrigin(current); } catch (e) { setMsg(e.message); return; }
  if (!confirm('这些待传数据原本属于另一个 NAS。迁移后会投递到当前地址 ' + origin + '，原 NAS 将不再收到。确认继续？')) return;
  await chrome.storage.local.set({ [queueKey]: (await chrome.storage.local.get({ [queueKey]: [] }))[queueKey].map(t => ({...t, _xbm_target: origin})) });
  setMsg('已迁移待传数据的目标 NAS。');
  await showQueueTargets();
});
load().then(showQueueTargets);

async function loadHistory() {
  const data = await chrome.storage.local.get({ xbm_task_history: [], xbm_sync_status: {} });
  const entries = data.xbm_task_history.length ? data.xbm_task_history :
    (data.xbm_sync_status.state ? [data.xbm_sync_status] : []);
  const labels = {interrupted: '采集已中断，完整性未确认', waiting_browser: '等待打开书签页', no_capture:'未捕获数据（未确认成功）', idle:'已提交 NAS', collecting:'采集中', needs_login:'需要登录', pending_delivery:'等待补传', error:'失败'};
  const container = document.getElementById('history');
  container.replaceChildren();
  if (!entries.length) container.textContent = '暂无任务记录';
  for (const entry of entries.slice().reverse().slice(0, 30)) {
    const row = document.createElement('p');
    row.textContent = (entry.account ? '@' + entry.account.slice(2) + ' · ' : '') + new Date(entry.updatedAt).toLocaleString() + ' · ' + (labels[entry.state] || entry.state) +
      (entry.count !== undefined ? ' · 捕获 ' + entry.count + ' 条' : '') +
      (entry.pending !== undefined ? ' · 待传 ' + entry.pending + ' 条' : '') +
      (entry.error ? ' · ' + entry.error : '') +
      (entry.diagnostics ? ' · 诊断：' + JSON.stringify(entry.diagnostics) : '');
    container.append(row);
  }
}
document.getElementById('refreshHistory').addEventListener('click', loadHistory);
loadHistory();

document.getElementById('pair').addEventListener('click', async () => {
  const button = document.getElementById('pair');
  button.disabled = true;
  try {
    const origin = nasOrigin(document.getElementById('serverUrl').value.trim());
    await allowServer(origin);
    const health = await nasRequest(origin, '/api/health', {}, false);
    const info = await health.json();
    if (!health.ok || info.service !== 'xbm' || info.protocol_version !== 1 || !info.pairing_required)
      throw new Error('请先升级 NAS 服务到支持安全配对的版本');
    const response = await nasRequest(origin, '/api/access/pair', {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify({
        code:document.getElementById('pairCode').value.trim(), name:document.getElementById('clientName').value.trim()})}, false);
    const result = await response.json();
    if (!response.ok || !result.ok || typeof result.token !== 'string' || !result.token || !Number.isFinite(result.expires))
      throw new Error(result.error || '配对失败，请重新生成配对码');
    await saveNasConnection(origin, result);
    document.getElementById('pairCode').value = '';
    chrome.runtime.sendMessage({type:'retry-delivery'}).catch(console.warn);
    setMsg('配对成功。现在打开 X 书签页，在扩展弹窗点击“自动采集历史书签”。已有待传内容会自动补传。');
  } catch (error) { setMsg(error.message); }
  finally { button.disabled = false; }
});

let connectGeneration = 0;
function finishConnection() {
  chrome.runtime.sendMessage({type:'retry-delivery'}).catch(console.warn);
  setMsg('连接成功。打开 X 书签页，在扩展弹窗开始自动采集。待传内容会自动补传。');
}
document.getElementById('cancelConnect').onclick = () => { connectGeneration++; setMsg('已取消等待，可随时重新连接；待传内容已保留。'); };
document.getElementById('connect').onclick = async () => {
  const generation = ++connectGeneration;
  const button = document.getElementById('connect');
  const cancel = document.getElementById('cancelConnect');
  button.disabled = true; cancel.hidden = false;
  try {
    const origin = nasOrigin(document.getElementById('serverUrl').value.trim());
    await allowServer(origin);
    // Existing credentials survive upgrades. Connecting again does not mint another token.
    try {
      const current = await nasRequest(origin, '/api/client/status');
      if (current.ok && (await current.json()).ok) {
        await chrome.storage.sync.set({serverUrl:origin});
        finishConnection(); return;
      }
    } catch (_) { /* A new/revoked/expired connection needs the owner's confirmation. */ }
    const request = await beginNasConnection(origin, document.getElementById('clientName').value.trim());
    await chrome.tabs.create({url:origin + '/#runs?connect=' + encodeURIComponent(request.id)});
    setMsg('请在 NAS 页面点击“允许同步”。确认后自动完成连接，无需复制配对码；本页请保持打开。');
    const deadline = Date.now() + request.expires_in * 1000;
    while (generation === connectGeneration && Date.now() < deadline) {
      if (await claimNasConnection(origin, request)) { finishConnection(); return; }
      await new Promise(resolve => setTimeout(resolve, 1500));
    }
    if (generation === connectGeneration) setMsg('等待确认已超时，点击“连接 NAS”即可重试；待传内容已保留。');
  } catch (error) { if (generation === connectGeneration) setMsg(error.message); }
  finally { button.disabled = false; cancel.hidden = true; }
};
