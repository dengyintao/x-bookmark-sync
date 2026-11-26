/* injected.js — 运行在页面 MAIN world，hook fetch/XHR 捕获书签 GraphQL 响应。
 * 与 content.js（ISOLATED world）通过 window.postMessage 通信。
 * 反机器人 token 由 X 自己的 JS 生成，本脚本只做只读监听，不伪造任何请求。
 */
(function () {
  'use strict';
  if (window.__xbm_injected) return;
  window.__xbm_injected = true;

  function currentAccount() {
    const link = document.querySelector('a[data-testid="AppTabBar_Profile_Link"]');
    const match = link && /^\/([a-zA-Z0-9_]{1,15})\/?$/.exec(link.getAttribute('href') || '');
    if (!match) return '';
    return 'x:' + match[1].toLowerCase();
  }

  let bufferAccount = '';
  const seen = new Set();
  const buffer = [];
  const diagnostics = { graphqlResponses: 0, responses: 0, parsed: 0, operations: [], dataKeys: [] };

  // X Article：timeline 常常只给元数据；只有拿到 blocks 或 plain_text 才算有正文。
  // preview_text 是截断预览，绝不当作全文上报。
  function articleNode(value) {
    if (!value || typeof value !== 'object') return null;
    if (value.article && typeof value.article === 'object') return articleNode(value.article);
    if (value.article_results && value.article_results.result) return articleNode(value.article_results.result);
    if (value.result && typeof value.result === 'object') return articleNode(value.result);
    return value;
  }

  function articleFrom(r, legacy) {
    try {
      const node = articleNode((r && (r.article || r.article_results)) ||
        (legacy && legacy.article));
      if (!node) return null;
      const state = (node.content_state && typeof node.content_state === 'object') ? node.content_state :
        (node.content && typeof node.content === 'object') ? node.content : {};
      const source = Array.isArray(state.blocks) ? state.blocks :
        (Array.isArray(node.blocks) ? node.blocks : []);
      const blocks = [];
      for (const block of source) {
        if (!block || typeof block.text !== 'string' || !block.text.trim()) continue;
        blocks.push({ type: typeof block.type === 'string' ? block.type : 'unstyled', text: block.text });
      }
      const text = typeof node.plain_text === 'string' ? node.plain_text :
        (typeof node.text === 'string' ? node.text : '');
      if (!text.trim() && !blocks.length) return null;
      return { title: typeof node.title === 'string' ? node.title : '', text: text, blocks: blocks };
    } catch (e) { return null; }
  }

  function authorFrom(r, legacy) {
    // X changes the user envelope between timeline versions; never let a
    // missing `core.user_results.result.legacy` turn into an unknown author.
    function read(node) {
      if (!node || typeof node !== 'object') return null;
      const source = node.legacy && typeof node.legacy === 'object' ? node.legacy : node;
      const name = typeof source.name === 'string' ? source.name : '';
      const screen = typeof source.screen_name === 'string' ? source.screen_name : '';
      if (!name && !screen) return null;
      return {name: name, screen_name: screen};
    }
    const roots = [
      r && r.core && r.core.user_results && r.core.user_results.result,
      r && r.user_results && r.user_results.result,
      r && r.author,
      r && r.user,
      legacy && legacy.user,
    ];
    for (const root of roots) {
      let node = root, found = null;
      for (let depth = 0; node && depth < 4 && !found; depth++) {
        found = read(node);
        node = node.result;
      }
      if (found) return found;
    }
    return {name: '', screen_name: ''};
  }

  function parseTweet(result) {
    try {
      // 兼容 tombstone / 包裹结构
      const r = result && result.tweet ? result.tweet : result;
      const legacy = r && r.legacy;
      if (!legacy || !(legacy.id_str || r.rest_id)) return null;
      const author = authorFrom(r, legacy);

      // 媒体：优先 extended_entities（含完整 video_info），回退 entities
      const entities = legacy.extended_entities || legacy.entities || {};
      const media = (entities.media || []).map(function (m) {
        const item = {
          type: m.type || 'photo',
          url: m.media_url_https || m.media_url || '',
          expanded_url: m.expanded_url || '',
        };
        const variants = (m.video_info && m.video_info.variants) || [];
        if (variants.length) {
          item.variants = variants.map(function (v) {
            return {
              content_type: v.content_type || '',
              url: v.url || '',
              bitrate: v.bitrate || 0,
            };
          });
        }
        return item;
      });

      const urls = ((legacy.entities && legacy.entities.urls) || []).map(function (u) {
        return u.expanded_url || u.url || '';
      }).filter(Boolean);

      const out = {
        tweet_id: legacy.id_str || r.rest_id,
        text: legacy.full_text || '',
        created_at: legacy.created_at || '',
        author: author.name,
        screen_name: author.screen_name,
        url: 'https://x.com/' + (author.screen_name || 'i') +
             '/status/' + (legacy.id_str || r.rest_id),
        media: media,
        urls: urls,
        // 是否含 X Article：timeline 多数只给元数据，正文缺失时 NAS 显示未归档。
        has_article: !!(r.article || r.article_results ||
          (legacy.entities && legacy.entities.urls || [])
          .some(function (u) { return (u.expanded_url || '').includes('/article/'); })),
      };
      const article = articleFrom(r, legacy);
      if (article) out.article = article;
      return out;
    } catch (e) {
      return null;
    }
  }

  function extractFromPayload(payload) {
    const tweets = [];
    try {
      const data = payload && payload.data;
      if (!data) return tweets;
      // Walk timeline instructions, including nested timeline_v2 and module entries.
      // Only tweet_results containers inside instructions may become bookmarks.
      function readEntries(node) {
        if (!node || typeof node !== 'object') return;
        if (node.tweet_results && node.tweet_results.result) {
          const t = parseTweet(node.tweet_results.result);
          if (t && !seen.has(t.tweet_id)) { seen.add(t.tweet_id); tweets.push(t); }
          return;
        }
        for (const value of Object.values(node)) readEntries(value);
      }
      function findTimelines(node) {
        if (!node || typeof node !== 'object') return;
        if (Array.isArray(node.instructions)) { readEntries(node.instructions); return; }
        for (const value of Object.values(node)) findTimelines(value);
      }
      findTimelines(data);
    } catch (e) { /* 解析失败就跳过这批 */ }
    return tweets;
  }

  function handleJson(url, json, account, httpStatus = 200) {
    // 只关心 GraphQL 响应；Bookmarks 相关优先，其他时间线也顺手收（去重兜底）
    if (url.indexOf('/graphql/') === -1) return;
    const operation = url.split('/graphql/')[1].split('?')[0].split('/').pop();
    diagnostics.graphqlResponses++;
    diagnostics.operations = Array.from(new Set(diagnostics.operations.concat(operation))).slice(-10);
    // Avoid parsing unrelated home/likes timelines even while the bookmarks page is open.
    if (!/bookmark/i.test(operation)) return;
    if (!account || account !== currentAccount()) return;
    diagnostics.responses++;
    diagnostics.httpStatus = httpStatus;
    diagnostics.ended = false;
    function terminal(node) {
      if (!node || typeof node !== 'object') return;
      if (node.type === 'TimelineTerminateTimeline' && node.direction === 'Bottom') diagnostics.ended = true;
      Object.values(node).forEach(terminal);
    }
    terminal(json);
    diagnostics.dataKeys = Object.keys((json && json.data) || {}).slice(0, 20);
    // Bind the response to the account at request time, never the currently selected author.
    if (!account || account !== currentAccount()) return;
    if (bufferAccount !== account) { buffer.length = 0; seen.clear(); bufferAccount = account; }
    const tweets = extractFromPayload(json);
    diagnostics.parsed += tweets.length;
    if (tweets.length) {
      buffer.push.apply(buffer, tweets);
      window.postMessage({ __xbm: true, type: 'tweets', tweets: tweets, account: account }, '*');
    }
  }

  // hook fetch（X 网页端主要通道）
  const origFetch = window.fetch;
  window.fetch = async function () {
    const args = arguments;
    let url = '';
    try {
      url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
    } catch (e) {}
    const account = currentAccount();
    const resp = await origFetch.apply(this, args);
    if (url.indexOf('/graphql/') !== -1) {
      try {
        const clone = resp.clone();
        clone.json().then(function (j) { handleJson(url, j, account, resp.status); }).catch(function () {});
      } catch (e) {}
    }
    return resp;
  };

  // hook XHR（兜底）
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__xbm_url = url;
    this.__xbm_account = currentAccount();
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    this.addEventListener('load', function () {
      try {
        const url = this.__xbm_url || '';
        if (url.indexOf('/graphql/') !== -1 && this.responseText) {
          handleJson(url, JSON.parse(this.responseText), this.__xbm_account, this.status);
        }
      } catch (e) {}
    });
    return origSend.apply(this, arguments);
  };

  // content.js 通过 postMessage 索取缓冲（用于自动滚动采集结束时）
  window.addEventListener('message', function (ev) {
    if (ev.source !== window || !ev.data || ev.data.__xbm !== true) return;
    if (ev.data.type === 'get-buffer') {
      const account = currentAccount();
      const out = account && account === bufferAccount ? buffer.slice() : [];
      // 保留页面缓冲：本地持久化失败时仍可再次读取。
      const uniq = [];
      const local = new Set();
      out.forEach(function (t) {
        if (!local.has(t.tweet_id)) { local.add(t.tweet_id); uniq.push(t); }
      });
      window.postMessage({ __xbm: true, type: 'buffer', tweets: uniq, account: account, diagnostics: diagnostics }, '*');
    }
    if (ev.data.type === 'ping') {
      window.postMessage({ __xbm: true, type: 'pong' }, '*');
    }
  });
})();
