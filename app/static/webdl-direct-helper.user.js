// ==UserScript==
// @name         直链提取站 · 直连下载助手
// @namespace    webdl-direct-helper
// @version      1.1.9
// @description  为「直链提取站」提供油猴特权下载：绕过浏览器 CORS/UA/Cookie 限制，多线程直接下载百度/夸克网盘文件（LinkSwift 同款机制）。仅响应本站页面的下载指令，不主动发起任何请求。
// @author       webdl
// @match        http://127.0.0.1:9600/*
// @match        http://localhost:9600/*
// 部署到你自己的域名后，请把下面这一行替换为你的站点地址并取消注释：
// @match        https://your-domain.example.com/*
// @updateURL    https://your-domain.example.com/webdl-direct-helper.user.js
// @downloadURL  https://your-domain.example.com/webdl-direct-helper.user.js
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @connect      baidu.com
// @connect      baidupcs.com
// @connect      bcebos.com
// @connect      quark.cn
// @connect      drive.quark.cn
// @connect      pds.quark.cn
// @connect      uc.cn
// @connect      aliyuncs.com
// @connect      alicdn.com
// @connect      myqcloud.com
// @run-at       document-idle
// ==/UserScript==

/*
 * 工作方式：站点页面检测到本脚本（window.__WEBDL_HELPER__ 或 ping 握手）后，
 * 「API 下载」按钮自动切换为直连模式——页面把 {url, headers, name, size} 通过
 * postMessage 发给脚本，脚本用 GM_xmlhttpRequest 多线程（Range 分块）直连
 * 网盘服务器下载，Blob 合成后触发保存。数据不经过站点服务器。
 *
 * 1.0.2：收到指令立即回 accepted（页面不再干等）；文件大小已知时直接分块，
 * 不再先做 Range 探测（部分 dlink 忽略 Range 时会整包下载导致界面卡在「准备」）；
 * 服务端不支持 Range 时自动降级单连接；消息来源改用 origin 判定，兼容沙箱。
 * 1.0.3：加入 @updateURL / @downloadURL，油猴可自动检查并更新脚本。
 * 1.0.4：@connect 改为显式列出百度/夸克下载域名，避免每次下载弹权限申请
 *        （百度 dlink 会跳到 dXX.baidupcs.com 等多个域名，通配 * 会逐个询问）。
 * 1.0.5：并发从 4 提到 6 —— 百度下载域是 HTTP/1.1，浏览器单域名并发上限为 6，
 *        再高只会在队列里排队；夸克若走 HTTP/2 也受服务端账号限速约束。
 * 1.0.6：支持真正取消 —— 页面发 cancel 后中止所有在途请求、丢弃已下载分块
 *        （内存回收，不会产生半截文件），并回执 cancelled 让页面确认。
 * 1.0.7：大于 32MB 的文件改用 OPFS 分块落盘，分块直接写磁盘临时文件后再交给
 *        下载器，避免 ArrayBuffer + Blob 双份内存把手机 WebView 撑爆。
 * 1.1.1：回滚 1.0.8–1.1.0 的 Service Worker / iframe / GM_download 方案，
 *        恢复 OPFS 分块落盘 + 直接保存（1.0.7 行为）。
 * 1.1.3：修复夸克网盘直接下载 412 问题——拆分自定义 Cookie 并配合 anonymous:true
 *        与 Tampermonkey 专用 cookie 字段发送（兼容 Violentmonkey），补全夸克/阿里云 CDN @connect。
 * 1.1.4：恢复原 @name 保持油猴脚本唯一标识一致，支持从 1.1.2 原地无缝覆盖更新。
 * 1.1.5：修正 @connect 为官方根域名格式（去 *. 前缀）；夸克精简为单 __puus Cookie
 *        规避 Tampermonkey v5 多 Cookie 截断并加双模式回退；300ms 节流上报进度支撑实时速度显示。
 * 1.1.6：夸克自定义 Cookie 四策略自动回退（anonymous+cookie / anonymous+header / plain+header / fetch+Origin），
 *        并透出版本、管理器与状态码诊断信息。
 * 1.1.7：夸克直链改为 3 线程 + 2~4MB 大分块 + 6 次指数退避重试，避免 6 线程高频 TLS 建连被
 *        dl-pc-*.drive.quark.cn 掐断（百度维持 6 线程）；首块模式探测串行防并发冲突。
 * 1.1.8：启用 proto:2（download-v2 / cancel-v2）独立消息通道，彻底屏蔽浏览器中残留旧版重名脚本抢消息。
 * 1.1.9：完善 OPFS 临时文件自动清理——启动时、开新任务前、页面关闭/刷新（pagehide/beforeunload）
 *        及取消/中断后自动清理所有未完成或残留的 .webdl-*.part 旧文件，释放磁盘空间。
 */

(function () {
  'use strict';

  const VERSION = '1.1.9';
  const PROTO = 2;
  const gm = (typeof GM_xmlhttpRequest === 'function')
    ? GM_xmlhttpRequest
    : (typeof GM !== 'undefined' && GM.xmlHttpRequest) ? GM.xmlHttpRequest : null;
  if (!gm) return;
  /* 清理 1.0.8–1.1.0 注册过的流式下载 Service Worker，避免遗留拦截 */
  try {
    if ('serviceWorker' in navigator && navigator.serviceWorker.getRegistrations) {
      navigator.serviceWorker.getRegistrations().then((rs) => {
        for (const r of rs) {
          const u = (r.active || r.waiting || r.installing || {}).scriptURL || '';
          if (u.indexOf('/webdl-sw.js') !== -1) r.unregister();
        }
      }).catch(() => {});
    }
  } catch (e) {}

  const MIN_CHUNK = 64 * 1024;
  const MAX_CHUNK = 2 * 1024 * 1024;
  const THREADS = 6;
  const MAX_RETRY = 3;
  const RANGE_UNSUPPORTED = 'RANGE_UNSUPPORTED';
  const CANCELED = 'CANCELED';
  /* 超过这个大小就分块落盘，不再把整个文件攒在 JS 堆里（移动端 WebView 内存有限） */
  const OPFS_THRESHOLD = 32 * 1024 * 1024;

  /* 进行中的任务：name -> { cancel, segs }；以及 OPFS 活跃/待清理临时文件集合 */
  const active = new Map();
  const activeOpfs = new Set();
  const completedOpfs = new Set();

  let opfsRootCache = null;
  async function getOpfsRoot() {
    if (!window.isSecureContext) return null;
    if (!(navigator.storage && typeof navigator.storage.getDirectory === 'function')) return null;
    try {
      if (!opfsRootCache) opfsRootCache = await navigator.storage.getDirectory();
      return opfsRootCache;
    } catch (e) {
      return null;
    }
  }

  async function removeOpfsEntry(root, name) {
    if (!root || !name) return;
    for (let i = 0; i < 3; i++) {
      try {
        await root.removeEntry(name);
        return;
      } catch (e) {
        if (e && e.name === 'NotFoundError') return;
        await new Promise((r) => setTimeout(r, 250 * (i + 1)));
      }
    }
  }

  /* 清理 OPFS 中所有未在进行的残留 .webdl-*.part 临时文件（如页面崩溃、刷新、异常中断遗留） */
  async function cleanupStaleOpfs() {
    const root = await getOpfsRoot();
    if (!root || typeof root.entries !== 'function') return;
    try {
      const stale = [];
      for await (const [name] of root.entries()) {
        if (/^\.webdl-.*\.part$/.test(name) && !activeOpfs.has(name) && !completedOpfs.has(name)) {
          stale.push(name);
        }
      }
      for (const name of stale) {
        await removeOpfsEntry(root, name);
      }
    } catch (e) {}
  }

  /* 脚本启动时立即清理上次中断或关闭页面遗留的临时文件 */
  cleanupStaleOpfs();

  /* 页面刷新/关闭时取消进行中任务并尽力清理临时文件 */
  function abortAllOnUnload() {
    active.forEach((t) => {
      try { t.cancel(); } catch (e) {}
    });
  }
  window.addEventListener('pagehide', abortAllOnUnload);
  window.addEventListener('beforeunload', abortAllOnUnload);

  /* 取消令牌：统一管理一次下载的所有在途请求，cancel 时逐个 abort */
  function makeCtx() {
    const fns = new Set();
    const ctx = {
      canceled: false,
      add(fn) {
        if (ctx.canceled) { try { fn(); } catch (e) {} return () => {}; }
        fns.add(fn);
        return () => fns.delete(fn);
      },
      cancel() {
        if (ctx.canceled) return;
        ctx.canceled = true;
        for (const fn of fns) { try { fn(); } catch (e) {} }
        fns.clear();
      },
    };
    return ctx;
  }

  /* 拆分并精简自定义 Cookie：
     1) 夸克 CDN 仅校验 __puus，提取单条可规避 Tampermonkey v5 多 Cookie 截断 Bug (#2829)；
     2) 开启 anonymous:true 屏蔽浏览器本地 Cookie；支持 'cookie' 与 'header' 两种传参模式自动回退。 */
  function extractCookieHeader(rawHeaders) {
    const h = Object.assign({}, rawHeaders || {});
    let ck = '';
    for (const k of Object.keys(h)) {
      if (k.toLowerCase() === 'cookie') {
        ck = String(h[k] || '').trim();
        delete h[k];
      }
    }
    if (ck) {
      const m = ck.match(/(?:^|;\s*)(__puus=[^;\r\n]+)/i);
      if (m) ck = m[1];
    }
    return { h, ck };
  }

  function getHandlerName() {
    return (typeof GM_info !== 'undefined' && GM_info && GM_info.scriptHandler) || 'GM';
  }

  function applyGmHeaders(opts, rawHeaders, ckMode) {
    const { h, ck } = extractCookieHeader(rawHeaders);
    opts.headers = h;
    if (ck) {
      if (ckMode === 'header-plain') {
        opts.headers.Cookie = ck;
      } else if (ckMode === 'header-fetch') {
        opts.anonymous = true;
        opts.fetch = true;
        opts.headers.Cookie = ck;
        opts.headers.Origin = 'https://pan.quark.cn';
        opts.headers.Referer = 'https://pan.quark.cn/';
      } else if (ckMode === 'header-anon' || (ckMode === 'auto' && /Violentmonkey/i.test(getHandlerName()))) {
        opts.anonymous = true;
        opts.headers.Cookie = ck;
      } else {
        opts.anonymous = true;
        opts.cookie = ck;
      }
    }
    return opts;
  }

  function formatGmErr(res, url) {
    let host = '';
    try { host = new URL(url).hostname; } catch (e) {}
    const d = res && (res.error || res.statusText || (res.status ? ('HTTP ' + res.status) : ''));
    const tag = 'v' + VERSION + '/' + getHandlerName() + (host ? '/' + host : '');
    return '网络错误（' + (d ? (d + ' · ') : '') + tag + '）';
  }

  /* 通用 GET（底层单次请求） */
  function gmGetOnce(url, headers, length, onprogress, ctx, ckMode) {
    return new Promise((resolve, reject) => {
      if (ctx && ctx.canceled) { reject(new Error(CANCELED)); return; }
      let req = null, settled = false, off = null, rangeHit = false;
      const settle = (fn, v) => {
        if (settled) return;
        settled = true;
        if (off) off();
        fn(v);
      };
      off = ctx ? ctx.add(() => { try { req && req.abort(); } catch (e) {} }) : () => {};
      const handleProgress = (p) => {
        if (!p || settled) return;
        if (length && p.loaded > length + 262144) {
          rangeHit = true;
          try { req.abort(); } catch (e) {}
          return;
        }
        if (onprogress) onprogress(p);
      };
      const opts = applyGmHeaders({
        method: 'GET',
        url,
        responseType: 'arraybuffer',
        timeout: 120000,
        onload: (res) => settle(resolve, res),
        onerror: (res) => {
          const err = new Error(
            rangeHit ? RANGE_UNSUPPORTED : ((ctx && ctx.canceled) ? CANCELED : formatGmErr(res, url)));
          err.isNetErr = !rangeHit && !(ctx && ctx.canceled);
          err.gmStatus = (res && res.status) || 0;
          err.gmDetail = (res && (res.error || res.statusText)) || '';
          settle(reject, err);
        },
        ontimeout: () => settle(reject, new Error(
          (ctx && ctx.canceled) ? CANCELED : '请求超时')),
        onabort: () => settle(reject, new Error(rangeHit ? RANGE_UNSUPPORTED : CANCELED)),
      }, headers, ckMode);
      /* 不同管理器用的回调名不同，两个都挂上 */
      opts.ondownloadprogress = handleProgress;
      opts.onprogress = handleProgress;
      try { req = gm(opts); } catch (e) { settle(reject, e); }
    });
  }

  /* 通用 GET：带自定义 Cookie 时按四策略自动探测并缓存可用模式；并发首块共用同一探测避免同时撞限流 */
  let preferredCkMode = '';
  let probingCkMode = null;

  async function detectCkMode(url, headers, ctx) {
    if (preferredCkMode) return preferredCkMode;
    if (probingCkMode) return probingCkMode;
    probingCkMode = (async () => {
      const modes = /Violentmonkey/i.test(getHandlerName())
        ? ['header-anon', 'header-plain', 'cookie', 'header-fetch']
        : ['cookie', 'header-anon', 'header-plain', 'header-fetch'];
      const trace = [];
      let lastRes = null;
      for (const mode of modes) {
        if (ctx && ctx.canceled) throw new Error(CANCELED);
        try {
          const res = await gmGetOnce(url, Object.assign({}, headers, { Range: 'bytes=0-0' }), 1, null, ctx, mode);
          if (res.status === 200 || res.status === 206) {
            preferredCkMode = mode;
            return mode;
          }
          lastRes = res;
          trace.push(mode + ':' + res.status);
          if (res.status !== 412 && res.status !== 403) return mode;
        } catch (e) {
          if (!e || !e.isNetErr) throw e;
          trace.push(mode + ':err' + (e.gmStatus || 0) + (e.gmDetail ? '(' + e.gmDetail + ')' : ''));
        }
      }
      if (lastRes) throw new Error('HTTP ' + lastRes.status + '（夸克鉴权被拒）');
      let host = '';
      try { host = new URL(url).hostname; } catch (e) {}
      throw new Error('网络错误 [v' + VERSION + '/' + getHandlerName() + '/' + host + ' ' + trace.join(', ') + ']');
    })().finally(() => { probingCkMode = null; });
    return probingCkMode;
  }

  async function gmGet(url, headers, length, onprogress, ctx) {
    const hasCk = !!extractCookieHeader(headers).ck;
    if (!hasCk) return gmGetOnce(url, headers, length, onprogress, ctx, 'auto');
    const mode = await detectCkMode(url, headers, ctx);
    const res = await gmGetOnce(url, headers, length, onprogress, ctx, mode);
    if (res.status === 412) {
      preferredCkMode = '';
      const mode2 = await detectCkMode(url, headers, ctx);
      return gmGetOnce(url, headers, length, onprogress, ctx, mode2);
    }
    return res;
  }

  /* 大小未知时轻量探测：拿到响应头就中止，绝不把整个文件拖下来。
     返回 { status, total, supportRange } 或 null（连接失败）。 */
  function probeSize(url, headers, ctx) {
    return new Promise((resolve) => {
      let req = null, settled = false, off = null;
      const done = (v) => {
        if (settled) return;
        settled = true;
        if (off) off();
        resolve(v);
      };
      off = ctx ? ctx.add(() => { try { req && req.abort(); } catch (e) {} }) : () => {};
      const fromHeaders = (res) => {
        const h = res.responseHeaders || '';
        const cr = h.match(/content-range:\s*bytes\s+\d+-\d+\/(\d+)/i);
        const cl = h.match(/content-length:\s*(\d+)/i);
        const status = Number(res.status) || 0;
        done({
          status,
          total: cr ? parseInt(cr[1], 10) : (status === 200 && cl ? parseInt(cl[1], 10) : 0),
          supportRange: status === 206 || !!cr,
        });
      };
      const abortQuiet = () => { try { req && req.abort(); } catch (e) {} };
      const opts = applyGmHeaders({
        method: 'GET',
        url,
        responseType: 'arraybuffer',
        timeout: 30000,
        onload: (res) => { fromHeaders(res); abortQuiet(); },
        onerror: () => done(null),
        ontimeout: () => done(null),
        onabort: () => done(null),
        /* 有 onheadersreceived 时拿头即停，连 2 字节都不用等 */
        onheadersreceived: (res) => { fromHeaders(res); abortQuiet(); },
        ondownloadprogress: (p) => {
          /* 兜底：管理器不支持 onheadersreceived 且服务端无视 Range，超 256KB 即中止 */
          if (p && p.loaded > 262144) { done({ status: 200, total: 0, supportRange: false }); abortQuiet(); }
        },
      }, Object.assign({}, headers, { Range: 'bytes=0-0' }));
      opts.onprogress = opts.ondownloadprogress;
      try { req = gm(opts); } catch (e) { done(null); }
    });
  }

  /* 多线程直连下载：动态分块（LinkSwift 自适应模型）。
     取消后：在途请求全部 abort，segs 清空，函数退出后分块内存可被回收；
     未走到 saveBlob 就不会产生半截文件。 */
  async function download(payload) {
    const { url } = payload;
    const headers = payload.headers || {};
    const fileName = payload.name || 'download';
    let total = Number(payload.size) || 0;

    const ctx = makeCtx();
    const segs = [];
    const task = { ctx, segs, cancel: () => ctx.cancel() };

    /* 大文件落盘状态 */
    let writer = null, tmpHandle = null, tmpName = '', opfsRoot = null;
    let writeChain = Promise.resolve(), writeErr = null, completed = false;

    /* 同名旧任务先取消，避免两份数据同时占内存 */
    const prev = active.get(fileName);
    if (prev) prev.cancel();
    active.set(fileName, task);

    const post = (state, pct, loaded, extra) => {
      try {
        window.postMessage(Object.assign({
          source: 'webdl-helper', proto: PROTO, version: VERSION, state, pct, loaded, total, name: fileName,
        }, extra || {}), '*');
      } catch (e) {}
    };
    const check = () => { if (ctx.canceled) throw new Error(CANCELED); };

    let got = 0, lastPct = -1, lastPostAt = 0;
    const tick = () => {
      const now = Date.now();
      if (!total) {
        if (now - lastPostAt >= 300) { lastPostAt = now; post('progress', null, got); }
        return;
      }
      const pct = Math.min(100, Math.floor(got / total * 100));
      if (pct !== lastPct || now - lastPostAt >= 300) {
        lastPct = pct;
        lastPostAt = now;
        post('progress', pct, got);
      }
    };

    try {
      let supportRange = total > 0;
      if (!total) {
        const pr = await probeSize(url, headers, ctx);
        check();
        if (!pr) throw new Error('无法连接网盘服务器');
        if (pr.status >= 400) throw new Error('HTTP ' + pr.status);
        total = pr.total || 0;
        supportRange = pr.supportRange && total > 0;
      }

      /* 大文件走 OPFS：分块直接写磁盘临时文件，避免 ArrayBuffer + Blob 双份内存 */
      if (supportRange && total > OPFS_THRESHOLD) {
        await cleanupStaleOpfs();
        opfsRoot = await getOpfsRoot();
        if (opfsRoot) {
          try {
            tmpName = '.webdl-' + Date.now() + '-' + Math.random().toString(36).slice(2) + '.part';
            activeOpfs.add(tmpName);
            tmpHandle = await opfsRoot.getFileHandle(tmpName, { create: true });
            writer = await tmpHandle.createWritable();
          } catch (e) {
            if (tmpName) activeOpfs.delete(tmpName);
            writer = null;
            opfsRoot = null;
            tmpName = '';
          }
        }
        if (!writer) {
          throw new Error('当前浏览器不支持分块落盘（OPFS），'
            + Math.floor(total / 1048576) + 'MB 文件可能撑爆内存；'
            + '请用 HTTPS 域名打开、改用电脑，或推送下载器');
        }
      }

      const enqueueWrite = (position, data) => {
        writeChain = writeChain.then(() => {
          if (writeErr) return;
          return writer.write({ type: 'write', position, data }).catch((e) => {
            writeErr = e;
            ctx.cancel();   /* 写盘失败直接中止下载 */
          });
        });
      };

      const singleShot = async () => {
        check();
        if (writer) {
          throw new Error('网盘未开启分块下载，无法在手机上合成大文件；请改用电脑或推送下载器');
        }
        got = 0; lastPct = -1;
        post('progress', 0, 0);
        const res = await gmGet(url, headers, 0, (p) => { got = p.loaded; tick(); }, ctx);
        check();
        if (res.status !== 200 && res.status !== 206) throw new Error('HTTP ' + res.status);
        const buf = res.response;
        post('saving', 100, buf.byteLength);
        saveBlob(new Blob([buf]), fileName);
        post('done', 100, buf.byteLength);
      };

      if (!supportRange) { await singleShot(); return; }

      let isQuark = false;
      try { isQuark = /(?:^|\.)quark\.cn$/i.test(new URL(url).hostname); } catch (e) {}
      if (!isQuark) isQuark = !!extractCookieHeader(headers).ck;

      const workerThreads = isQuark ? 3 : THREADS;
      const minChunk = isQuark ? (1024 * 1024) : MIN_CHUNK;
      const maxChunk = isQuark ? (4 * 1024 * 1024) : MAX_CHUNK;
      const maxRetry = isQuark ? 6 : 5;

      let offset = 0;
      let chunk = isQuark ? (2 * 1024 * 1024) : Math.floor(minChunk + (maxChunk - minChunk) * 0.37);
      let maxSpeed = 0;

      const worker = async () => {
        for (;;) {
          check();
          if (offset >= total) return;
          const start = offset;
          const end = Math.min(start + chunk - 1, total - 1);
          const want = end - start + 1;
          offset += want;

          let res = null, attemptLoaded = 0, attempt = 0;
          for (;;) {
            check();
            attemptLoaded = 0;
            const t0 = Date.now();
            try {
              res = await gmGet(url, Object.assign({}, headers, {
                Range: 'bytes=' + start + '-' + end,
              }), want, (p) => {
                const diff = p.loaded - attemptLoaded;
                if (diff > 0) { got += diff; attemptLoaded = p.loaded; tick(); }
              }, ctx);
              check();
              if (res.status === 200 && want < total) {
                /* 服务端无视 Range：中止分块，整体降级单连接 */
                got -= attemptLoaded;
                throw new Error(RANGE_UNSUPPORTED);
              }
              if (res.status !== 206) throw new Error('HTTP ' + res.status + '（Range 被拒绝）');
              if (res.response.byteLength !== want) throw new Error('分块长度不符');
              const duration = (Date.now() - t0) / 1000 || 0.1;
              const speed = want / duration;
              let next;
              if (speed > maxSpeed * 0.9) { next = chunk * 1.5; maxSpeed = Math.max(maxSpeed, speed); }
              else if (duration < 0.75) next = chunk * 1.2;
              else if (duration > 3) next = chunk * 0.8;
              else next = chunk;
              chunk = Math.max(minChunk, Math.min(maxChunk, Math.floor(chunk * 0.7 + next * 0.3)));
              if (writer) {
                enqueueWrite(start, res.response);
                await writeChain;      /* 背压：最多只有几个分块在内存里排队 */
                check();
                if (writeErr) throw writeErr;
              } else {
                segs.push({ start, data: res.response });
              }
              break;
            } catch (e) {
              got -= attemptLoaded;
              if (writeErr) throw writeErr;
              check();   /* 取消优先：不再重试 */
              if (e && e.message === RANGE_UNSUPPORTED) throw e;
              attempt += 1;
              if (attempt >= maxRetry) throw e;
              const delay = Math.min(8000, 1000 * attempt + Math.floor(Math.random() * 500));
              await new Promise((r) => setTimeout(r, delay));
              check();
            }
          }
        }
      };

      try {
        await Promise.all(Array(workerThreads).fill(0).map(worker));
      } catch (e) {
        if (writeErr) throw writeErr;
        check();
        if (e && e.message === RANGE_UNSUPPORTED) { await singleShot(); return; }
        throw e;
      }

      if (writeErr) throw writeErr;
      check();
      post('saving', 100, total);
      if (writer) {
        await writeChain;
        if (writeErr) throw writeErr;
        await writer.close();
        const file = await tmpHandle.getFile();
        saveBlob(file, fileName);   /* OPFS 磁盘文件 → 浏览器下载器 */
        completed = true;
      } else {
        segs.sort((a, b) => a.start - b.start);
        saveBlob(new Blob(segs.map((s) => s.data)), fileName);
      }
      post('done', 100, total);
    } finally {
      if (active.get(fileName) === task) active.delete(fileName);
      task.segs = null;
      segs.length = 0;   /* 取消/结束后释放已下载分块，回收内存 */
      if (opfsRoot && tmpName) {
        activeOpfs.delete(tmpName);
        if (completed) {
          /* 磁盘文件还要供下载器读取，留足时间再清理；下次打开页面也会自动兜底清理 */
          const keepName = tmpName;
          const keepRoot = opfsRoot;
          completedOpfs.add(keepName);
          setTimeout(() => {
            completedOpfs.delete(keepName);
            removeOpfsEntry(keepRoot, keepName);
          }, 600000);
        } else {
          /* 先排空未完成写队列，再中止 writer 并重试删除，防止锁占用删不掉 */
          try { await writeChain; } catch (e) {}
          if (writer) { try { await writer.abort(); } catch (e) {} }
          await removeOpfsEntry(opfsRoot, tmpName);
        }
      }
    }
  }

  function saveBlob(blob, name) {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name || 'download';
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 600000);
  }

  function postReady() {
    try {
      window.postMessage({
        source: 'webdl-helper', proto: PROTO, state: 'ready', version: VERSION, threads: THREADS,
      }, '*');
    } catch (e) {}
  }

  /* 接收站点指令（origin 判定，兼容油猴沙箱） */
  window.addEventListener('message', (ev) => {
    if (ev.origin && location.origin && ev.origin !== location.origin) return;
    const msg = ev.data;
    if (!msg || msg.source !== 'webdl-page') return;
    if (msg.type === 'ping') { postReady(); return; }
    if (msg.type === 'cancel' || msg.type === 'cancel-v2') {
      const nm = (msg.payload && msg.payload.name) || msg.name;
      let t = nm != null ? active.get(nm) : null;
      if (!t && active.size === 1) t = active.values().next().value;
      if (t) t.cancel();
      return;
    }
    if (msg.type !== 'download' && msg.type !== 'download-v2') return;
    const payload = msg.payload || {};
    /* 立即回执：页面把「准备」切到「启动中」，并用于判断脚本是否真的收到指令 */
    try {
      window.postMessage({
        source: 'webdl-helper', proto: PROTO, version: VERSION, state: 'accepted', name: payload.name, total: payload.size,
      }, '*');
    } catch (e) {}
    download(payload).catch((err) => {
      const canceled = err && err.message === CANCELED;
      try {
        window.postMessage({
          source: 'webdl-helper',
          proto: PROTO,
          version: VERSION,
          state: canceled ? 'cancelled' : 'error',
          error: canceled ? '' : String((err && err.message) || err),
          name: payload.name,
        }, '*');
      } catch (e) {}
    });
  });

  /* 握手：告知站点脚本已就绪（附版本与能力） */
  window.__WEBDL_HELPER__ = { version: VERSION, threads: THREADS, proto: PROTO };
  postReady();
})();