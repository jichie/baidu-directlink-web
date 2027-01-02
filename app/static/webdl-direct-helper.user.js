// ==UserScript==
// @name         直链提取站 · 直连下载助手
// @namespace    webdl-direct-helper
// @version      1.3.2
// @description  为「直链提取站」提供油猴特权下载：绕过浏览器 CORS/UA/Cookie 限制，多线程直接下载百度/夸克/UC/移动/天翼网盘文件。仅响应本站页面的下载指令，不主动发起任何请求。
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
// @connect      139.com
// @connect      189.cn
// @connect      ctyun.cn
// @connect      myhuaweicloud.com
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
 * 1.2.0：修复下载越来越慢与尾块卡死问题——
 *        1) 增加分块停滞看门狗（首字节 20s / 无新字节 15s 立刻 abort 重试），不再干等 120s；
 *        2) 移除每块 await writeChain 串行阻塞，改为顺序游标合并写入 + 32MB 有界缓冲回退落盘，
 *           大幅减少 OPFS 随机偏移写放大；
 *        3) 尾部剩余字节动态降块、慢速/重试自动降块与 maxSpeed 衰减；修复 got 计数漂移。
 * 1.3.0：彻底根治下载越来越慢与中途/尾部卡死——
 *        1) 修复看门狗/取消只调 req.abort() 不 settle Promise 导致 Tampermonkey MV3 下线程逐个假死；
 *           新增低速龟爬检测（持续 <16KB/s 主动断连重连）与硬壁钟超时；
 *        2) OPFS 优先使用独立 Web Worker + FileSystemSyncAccessHandle 预分配随机直写（零主线程阻塞、
 *           零 .crswap 关闭卡顿、ArrayBuffer 零拷贝转移）；降级路径修复 nextWritePos 永久卡死并合并连续块写盘；
 *        3) 百度复用 302 后的 CDN 节点 URL（异常自动回退重取），分块提升至 512KB–6MB 消除缩块死亡螺旋，
 *           匿名请求隔绝浏览器旧 Cookie 干扰；
 *        4) 新增尾部对冲（Work-Stealing）竞速慢块；异常/降级时立即中止其余线程杜绝僵尸连接。
 */

(function () {
  'use strict';

  const VERSION = '1.3.2';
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

  const IS_MOBILE = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || '');
  const MIN_CHUNK = 512 * 1024;
  const MAX_CHUNK = IS_MOBILE ? (4 * 1024 * 1024) : (6 * 1024 * 1024);
  const THREADS = 6;
  const RANGE_UNSUPPORTED = 'RANGE_UNSUPPORTED';
  const CANCELED = 'CANCELED';
  const HEDGED_ABORT = 'HEDGED_ABORT';
  /* 超过这个大小就分块落盘，不再把整个文件攒在 JS 堆里（移动端 WebView 内存有限） */
  const OPFS_THRESHOLD = 32 * 1024 * 1024;
  /* OPFS 降级写缓冲上限（SyncAccessHandle 模式下不需要此缓冲） */
  const OPFS_BUF_LIMIT = 32 * 1024 * 1024;
  /* 单块看门狗：防 0 B/s 假死与持续低速龟爬连接占死线程 */
  const FIRST_BYTE_TIMEOUT = 15000;
  const STALL_TIMEOUT = 12000;
  const LOW_SPEED_GRACE = 8000;
  const LOW_SPEED_WINDOW = 10000;
  const LOW_SPEED_MIN_BPS = 16 * 1024;
  const CHUNK_TIMEOUT = 60000;
  const HEDGE_DELAY_MS = 4000;
  const STALL_ERR = 'STALL_TIMEOUT';
  /* 可安全复用 302 后节点 URL 的百度 CDN 域名（均已在 @connect 中声明） */
  const BAIDU_CDN_RE = /(?:^|\.)(?:baidupcs\.com|bcebos\.com)$/i;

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
    for (let i = 0; i < 4; i++) {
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

  /* OPFS 独立 Worker（FileSystemSyncAccessHandle 预分配随机直写） */
  const OPFS_WORKER_SRC = [
    'let handle = null;',
    'self.onmessage = async (ev) => {',
    '  const m = ev.data || {};',
    '  const id = m.id;',
    '  try {',
    '    if (m.cmd === "open") {',
    '      const root = await navigator.storage.getDirectory();',
    '      const fh = await root.getFileHandle(m.name, { create: true });',
    '      if (typeof fh.createSyncAccessHandle !== "function") throw new Error("NO_SYNC_HANDLE");',
    '      handle = await fh.createSyncAccessHandle();',
    '      if (m.total > 0) await handle.truncate(m.total);',
    '      self.postMessage({ id, ok: true });',
    '    } else if (m.cmd === "write") {',
    '      if (!handle) throw new Error("HANDLE_CLOSED");',
    '      const view = m.buf instanceof ArrayBuffer ? new Uint8Array(m.buf) : new Uint8Array(m.buf);',
    '      const written = await handle.write(view, { at: m.pos });',
    '      if (written !== view.byteLength) throw new Error("SHORT_WRITE");',
    '      self.postMessage({ id, ok: true });',
    '    } else if (m.cmd === "close") {',
    '      if (handle) {',
    '        await handle.flush();',
    '        await handle.close();',
    '        handle = null;',
    '      }',
    '      self.postMessage({ id, ok: true });',
    '    } else if (m.cmd === "abort") {',
    '      if (handle) {',
    '        try { await handle.close(); } catch (e) {}',
    '        handle = null;',
    '      }',
    '      self.postMessage({ id, ok: true });',
    '    }',
    '  } catch (err) {',
    '    self.postMessage({ id, ok: false, error: String((err && err.message) || err) });',
    '  }',
    '};',
  ].join('\n');

  async function tryCreateSyncOpfsWriter(tmpName, total, ctx) {
    if (typeof Worker !== 'function' || typeof Blob !== 'function' || !URL || typeof URL.createObjectURL !== 'function') {
      return null;
    }
    let blobUrl = '';
    let worker = null;
    let seq = 0;
    let writeErr = null;
    let closed = false;
    const inflight = new Map();
    const drainWaiters = [];

    const notifyDrain = () => {
      if (inflight.size < 6) {
        while (drainWaiters.length) drainWaiters.shift()();
      }
    };

    const failAll = (err) => {
      if (!writeErr) writeErr = err;
      inflight.forEach((p) => { try { p.reject(err); } catch (e) {} });
      inflight.clear();
      while (drainWaiters.length) drainWaiters.shift()();
      if (ctx) ctx.cancel();
    };

    const callWorker = (msg, transfer, timeoutMs) => new Promise((resolve, reject) => {
      if (writeErr) { reject(writeErr); return; }
      const id = ++seq;
      const payload = Object.assign({ id }, msg);
      let timer = null;
      const cleanup = () => { if (timer) { clearTimeout(timer); timer = null; } };
      inflight.set(id, {
        resolve: (v) => { cleanup(); resolve(v); },
        reject: (e) => { cleanup(); reject(e); },
      });
      if (timeoutMs) {
        timer = setTimeout(() => {
          if (inflight.has(id)) {
            inflight.delete(id);
            reject(new Error('OPFS Worker 响应超时'));
          }
        }, timeoutMs);
      }
      try {
        if (transfer && transfer.length) {
          try {
            worker.postMessage(payload, transfer);
          } catch (e) {
            /* 跨沙箱无法 transfer 时回退普通拷贝 */
            worker.postMessage(payload);
          }
        } else {
          worker.postMessage(payload);
        }
      } catch (e) {
        inflight.delete(id);
        cleanup();
        reject(e);
      }
    });

    const destroy = () => {
      if (worker) { try { worker.terminate(); } catch (e) {} worker = null; }
      if (blobUrl) { try { URL.revokeObjectURL(blobUrl); } catch (e) {} blobUrl = ''; }
    };

    try {
      blobUrl = URL.createObjectURL(new Blob([OPFS_WORKER_SRC], { type: 'text/javascript' }));
      worker = new Worker(blobUrl);
      worker.onmessage = (ev) => {
        const d = ev.data || {};
        const p = inflight.get(d.id);
        if (!p) return;
        inflight.delete(d.id);
        if (d.ok) {
          p.resolve();
          notifyDrain();
        } else {
          const err = new Error('OPFS 写盘失败：' + (d.error || '未知错误'));
          p.reject(err);
          failAll(err);
        }
      };
      worker.onerror = (ev) => {
        const err = new Error('OPFS Worker 异常：' + ((ev && ev.message) || 'error'));
        failAll(err);
      };
      await callWorker({ cmd: 'open', name: tmpName, total }, null, 3000);
    } catch (e) {
      destroy();
      return null;
    }

    const pendingPromises = new Set();
    return {
      mode: 'sync-worker',
      getError: () => writeErr,
      async write(pos, buf) {
        if (writeErr) throw writeErr;
        if (closed || (ctx && ctx.canceled)) return;
        const transfer = (buf instanceof ArrayBuffer) ? [buf] : null;
        const p = callWorker({ cmd: 'write', pos, buf }, transfer, 30000).catch((e) => {
          if (!writeErr) writeErr = e;
          if (ctx) ctx.cancel();
        });
        pendingPromises.add(p);
        p.finally(() => pendingPromises.delete(p));
        /* 仅当磁盘落后较多（>=10 块待写）时轻背压，正常 SSD 下几乎零等待 */
        if (inflight.size >= 10) {
          await new Promise((r) => drainWaiters.push(r));
          if (writeErr) throw writeErr;
        }
      },
      async close() {
        if (closed) return;
        await Promise.all(Array.from(pendingPromises));
        if (writeErr) throw writeErr;
        closed = true;
        try {
          await callWorker({ cmd: 'close' }, null, 15000);
        } finally {
          destroy();
        }
      },
      async abort() {
        if (closed) { destroy(); return; }
        closed = true;
        try {
          if (worker) {
            await callWorker({ cmd: 'abort' }, null, 1500).catch(() => {});
          }
        } finally {
          destroy();
        }
      },
    };
  }

  /* 降级 OPFS 写盘（FileSystemWritableFileStream）：修复 nextWritePos 永久卡死 + 合并连续块减少 IPC */
  async function createWritableOpfsWriter(tmpHandle, ctx) {
    const writer = await tmpHandle.createWritable();
    const pendingChunks = new Map();   // start -> ArrayBuffer
    const writtenRanges = new Map();   // start -> end（已提前乱序落盘的区间，防止 nextWritePos 卡死）
    let bufferedBytes = 0;
    let nextWritePos = 0;
    let writeCursorDirty = false;
    let writeQueueCount = 0;
    let writeChain = Promise.resolve();
    let writeErr = null;
    let closed = false;

    const enqueueWrite = (position, data, sequential) => {
      writeQueueCount += 1;
      writeChain = writeChain.then(() => {
        if (writeErr || closed || (ctx && ctx.canceled)) return;
        const payload = sequential && !writeCursorDirty
          ? data
          : { type: 'write', position, data };
        return writer.write(payload).catch((e) => {
          if (!writeErr) writeErr = e;
          if (ctx) ctx.cancel();
        });
      }).finally(() => {
        writeQueueCount = Math.max(0, writeQueueCount - 1);
      });
    };

    const advancePastWritten = () => {
      while (writtenRanges.has(nextWritePos)) {
        const nextEnd = writtenRanges.get(nextWritePos);
        writtenRanges.delete(nextWritePos);
        nextWritePos = nextEnd;
      }
    };

    const drainContiguous = () => {
      advancePastWritten();
      while (pendingChunks.has(nextWritePos)) {
        const startPos = nextWritePos;
        const batch = [];
        let batchBytes = 0;
        while (pendingChunks.has(nextWritePos) && batchBytes < 16 * 1024 * 1024) {
          const buf = pendingChunks.get(nextWritePos);
          pendingChunks.delete(nextWritePos);
          bufferedBytes = Math.max(0, bufferedBytes - buf.byteLength);
          batch.push(buf);
          batchBytes += buf.byteLength;
          nextWritePos += buf.byteLength;
        }
        const outData = batch.length === 1 ? batch[0] : new Blob(batch);
        enqueueWrite(startPos, outData, true);
        advancePastWritten();
      }
    };

    return {
      mode: 'writable-stream',
      getError: () => writeErr,
      async write(startPos, buf) {
        if (writeErr) throw writeErr;
        if (closed || (ctx && ctx.canceled)) return;
        pendingChunks.set(startPos, buf);
        bufferedBytes += buf.byteLength;
        drainContiguous();
        /* 仅当未落盘缓冲超过上限时，把最早的一段连续乱序块合并落盘并登记 writtenRanges */
        while (bufferedBytes > OPFS_BUF_LIMIT && pendingChunks.size > 0) {
          let minKey = Infinity;
          for (const k of pendingChunks.keys()) {
            if (k < minKey) minKey = k;
          }
          if (!isFinite(minKey)) break;
          const runStart = minKey;
          const batch = [];
          let cursor = minKey;
          let runBytes = 0;
          while (pendingChunks.has(cursor) && runBytes < 8 * 1024 * 1024) {
            const b = pendingChunks.get(cursor);
            pendingChunks.delete(cursor);
            bufferedBytes = Math.max(0, bufferedBytes - b.byteLength);
            batch.push(b);
            cursor += b.byteLength;
            runBytes += b.byteLength;
          }
          writtenRanges.set(runStart, cursor);
          writeCursorDirty = true;
          const outData = batch.length === 1 ? batch[0] : new Blob(batch);
          enqueueWrite(runStart, outData, false);
          drainContiguous();
        }
        if (writeQueueCount >= 6) {
          await writeChain;
          if (writeErr) throw writeErr;
        }
      },
      async close() {
        if (closed) return;
        drainContiguous();
        if (pendingChunks.size > 0) {
          const keys = Array.from(pendingChunks.keys()).sort((a, b) => a - b);
          let i = 0;
          while (i < keys.length) {
            const runStart = keys[i];
            const batch = [];
            let cursor = runStart;
            while (i < keys.length && keys[i] === cursor) {
              const b = pendingChunks.get(cursor);
              pendingChunks.delete(cursor);
              bufferedBytes = Math.max(0, bufferedBytes - b.byteLength);
              batch.push(b);
              cursor += b.byteLength;
              i += 1;
            }
            const outData = batch.length === 1 ? batch[0] : new Blob(batch);
            writeCursorDirty = true;
            enqueueWrite(runStart, outData, false);
          }
        }
        await writeChain;
        if (writeErr) throw writeErr;
        closed = true;
        await writer.close();
      },
      async abort() {
        pendingChunks.clear();
        writtenRanges.clear();
        bufferedBytes = 0;
        if (closed) return;
        closed = true;
        try { await writeChain; } catch (e) {}
        try { await writer.abort(); } catch (e) {}
      },
    };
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
        let isUc = false;
        try { isUc = /(?:^|\.)uc\.cn$/i.test(new URL(opts.url || '').hostname); } catch (e) {}
        opts.headers.Origin = isUc ? 'https://drive.uc.cn' : 'https://pan.quark.cn';
        opts.headers.Referer = isUc ? 'https://drive.uc.cn/' : 'https://pan.quark.cn/';
      } else if (ckMode === 'header-anon' || (ckMode === 'auto' && /Violentmonkey/i.test(getHandlerName()))) {
        opts.anonymous = true;
        opts.headers.Cookie = ck;
      } else {
        opts.anonymous = true;
        opts.cookie = ck;
      }
    } else {
      /* 百度 dlink 已携带 access_token，匿名发送避免浏览器自身旧/非会员 Cookie 污染 CDN 鉴权 */
      opts.anonymous = true;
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

  function canCacheBaiduFinalUrl(finalUrl, origUrl) {
    if (!finalUrl || finalUrl === origUrl) return false;
    try {
      const u = new URL(finalUrl);
      if (u.protocol !== 'https:' && u.protocol !== 'http:') return false;
      return BAIDU_CDN_RE.test(u.hostname);
    } catch (e) {
      return false;
    }
  }

  /* 通用 GET（底层单次请求：首字节 + 0字节停滞 + 持续低速龟爬 + 硬超时；触发立即 settle 绝不干等 onabort） */
  function gmGetOnce(url, headers, length, onprogress, ctx, ckMode, abortSignal) {
    return new Promise((resolve, reject) => {
      if (ctx && ctx.canceled) { reject(new Error(CANCELED)); return; }
      if (abortSignal && abortSignal.aborted) { reject(new Error(HEDGED_ABORT)); return; }
      let req = null, settled = false, off = null, offSig = null;
      let rangeHit = false, stalled = false;
      const reqStart = Date.now();
      let lastLoaded = 0, lastActivity = reqStart, stallTimer = null;
      const speedSamples = [{ t: reqStart, b: 0 }];

      const clearStall = () => {
        if (stallTimer) { clearInterval(stallTimer); stallTimer = null; }
      };
      const settle = (fn, v) => {
        if (settled) return;
        settled = true;
        clearStall();
        if (off) { off(); off = null; }
        if (offSig) { offSig(); offSig = null; }
        fn(v);
      };
      const hardAbortWith = (err, isStall) => {
        if (settled) return;
        if (isStall) {
          stalled = true;
          err.isStall = true;
        }
        /* 先 settle Promise，再调用 req.abort()，彻底杜绝 Tampermonkey MV3 下 abort 不触发回调导致线程永久卡死 */
        settle(reject, err);
        try { req && req.abort(); } catch (e) {}
      };

      stallTimer = setInterval(() => {
        if (settled) { clearStall(); return; }
        const now = Date.now();
        if (now - reqStart >= CHUNK_TIMEOUT) {
          hardAbortWith(new Error(STALL_ERR), true);
          return;
        }
        const limit = lastLoaded > 0 ? STALL_TIMEOUT : FIRST_BYTE_TIMEOUT;
        if (now - lastActivity >= limit) {
          hardAbortWith(new Error(STALL_ERR), true);
          return;
        }
        /* 低速龟爬检测：避免 1~10 KB/s 的限速/半死连接不断刷新 lastActivity 拖垮整条线程 */
        speedSamples.push({ t: now, b: lastLoaded });
        while (speedSamples.length > 2 && now - speedSamples[0].t > LOW_SPEED_WINDOW + 2000) {
          speedSamples.shift();
        }
        if (length > 131072 && (length - lastLoaded) > 65536 && (now - reqStart) >= LOW_SPEED_GRACE) {
          const s0 = speedSamples[0];
          const dt = (now - s0.t) / 1000;
          if (dt >= 8) {
            const bps = (lastLoaded - s0.b) / dt;
            if (bps < LOW_SPEED_MIN_BPS) {
              hardAbortWith(new Error(STALL_ERR), true);
            }
          }
        }
      }, 2000);

      off = ctx ? ctx.add(() => hardAbortWith(new Error(CANCELED), false)) : null;
      offSig = abortSignal ? abortSignal.add(() => hardAbortWith(new Error(HEDGED_ABORT), false)) : null;

      const handleProgress = (p) => {
        if (!p || settled) return;
        if (length && p.loaded > length + 262144) {
          rangeHit = true;
          hardAbortWith(new Error(RANGE_UNSUPPORTED), false);
          return;
        }
        if (p.loaded > lastLoaded) {
          lastLoaded = p.loaded;
          lastActivity = Date.now();
          if (onprogress) onprogress(p);
        }
      };

      const opts = applyGmHeaders({
        method: 'GET',
        url,
        responseType: 'arraybuffer',
        timeout: CHUNK_TIMEOUT,
        onload: (res) => settle(resolve, res),
        onerror: (res) => {
          const err = new Error(
            rangeHit ? RANGE_UNSUPPORTED
              : (stalled ? STALL_ERR
                : ((ctx && ctx.canceled) ? CANCELED : formatGmErr(res, url))));
          err.isNetErr = !rangeHit && !stalled && !(ctx && ctx.canceled);
          err.isStall = stalled;
          err.gmStatus = (res && res.status) || 0;
          err.gmDetail = (res && (res.error || res.statusText)) || '';
          settle(reject, err);
        },
        ontimeout: () => {
          const err = new Error((ctx && ctx.canceled) ? CANCELED : STALL_ERR);
          err.isStall = !(ctx && ctx.canceled);
          settle(reject, err);
        },
        onabort: () => settle(reject, new Error(
          rangeHit ? RANGE_UNSUPPORTED
            : (stalled ? STALL_ERR
              : ((abortSignal && abortSignal.aborted) ? HEDGED_ABORT : CANCELED)))),
      }, headers, ckMode);

      /* Tampermonkey 下仅挂 onprogress 即可，避免与 ondownloadprogress 造成双倍 IPC 进度回调 */
      opts.onprogress = handleProgress;
      if (!/Tampermonkey/i.test(getHandlerName())) {
        opts.ondownloadprogress = handleProgress;
      }
      opts.onheadersreceived = () => { if (!settled) lastActivity = Date.now(); };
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
          const res = await gmGetOnce(url, Object.assign({}, headers, { Range: 'bytes=0-0' }), 1, null, ctx, mode, null);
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

  async function gmGet(url, headers, length, onprogress, ctx, abortSignal) {
    const hasCk = !!extractCookieHeader(headers).ck;
    if (!hasCk) return gmGetOnce(url, headers, length, onprogress, ctx, 'auto', abortSignal);
    const mode = await detectCkMode(url, headers, ctx);
    const res = await gmGetOnce(url, headers, length, onprogress, ctx, mode, abortSignal);
    if (res.status === 412) {
      preferredCkMode = '';
      const mode2 = await detectCkMode(url, headers, ctx);
      return gmGetOnce(url, headers, length, onprogress, ctx, mode2, abortSignal);
    }
    return res;
  }

  /* 大小未知时轻量探测：拿到响应头就中止，绝不把整个文件拖下来。
     返回 { status, total, supportRange } 或 null（连接失败）。 */
  function probeSize(url, headers, ctx) {
    return new Promise((resolve) => {
      let req = null, settled = false, off = null, timer = null;
      const done = (v) => {
        if (settled) return;
        settled = true;
        if (timer) { clearTimeout(timer); timer = null; }
        if (off) { off(); off = null; }
        resolve(v);
      };
      const abortQuiet = () => { try { req && req.abort(); } catch (e) {} };
      timer = setTimeout(() => { done(null); abortQuiet(); }, 25000);
      off = ctx ? ctx.add(() => { done(null); abortQuiet(); }) : null;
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
      const opts = applyGmHeaders({
        method: 'GET',
        url,
        responseType: 'arraybuffer',
        timeout: 25000,
        onload: (res) => { fromHeaders(res); abortQuiet(); },
        onerror: () => done(null),
        ontimeout: () => done(null),
        onabort: () => done(null),
        onheadersreceived: (res) => { fromHeaders(res); abortQuiet(); },
        onprogress: (p) => {
          if (p && p.loaded > 262144) { done({ status: 200, total: 0, supportRange: false }); abortQuiet(); }
        },
      }, Object.assign({}, headers, { Range: 'bytes=0-0' }));
      if (!/Tampermonkey/i.test(getHandlerName())) {
        opts.ondownloadprogress = opts.onprogress;
      }
      try { req = gm(opts); } catch (e) { done(null); }
    });
  }

  /* 单次请求的轻量中止信号（用于尾部对冲竞速，一方胜出即中止另一方） */
  function makeAbortSignal() {
    const fns = new Set();
    const sig = {
      aborted: false,
      add(fn) {
        if (sig.aborted) { try { fn(); } catch (e) {} return () => {}; }
        fns.add(fn);
        return () => fns.delete(fn);
      },
      abort() {
        if (sig.aborted) return;
        sig.aborted = true;
        for (const fn of fns) { try { fn(); } catch (e) {} }
        fns.clear();
      },
    };
    return sig;
  }

  /* 多线程直连下载：大方块自适应 + 百度 CDN 节点复用 + OPFS Worker 直写 + 尾部对冲竞速。
     取消后：在途请求全部立即 settle 并 abort，临时文件清理，不会产生半截文件。 */
  async function download(payload) {
    const { url } = payload;
    const headers = payload.headers || {};
    const fileName = payload.name || 'download';
    let total = Number(payload.size) || 0;

    const ctx = makeCtx();
    const segs = [];
    const task = { ctx, segs, cancel: () => ctx.cancel() };

    /* 大文件落盘状态 */
    let diskWriter = null, tmpHandle = null, tmpName = '', opfsRoot = null;
    let completed = false;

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

    /* 精确进度聚合：已完成分块字节 + 所有在途槽位的当前最大已收字节（不漂移、不对冲双计） */
    let completedBytes = 0;
    const inFlight = new Map();   // start -> slot
    let singleGot = 0;
    let useSingleGot = false;
    let lastPct = -1, lastPostAt = 0;

    const currentGot = () => {
      if (useSingleGot) return total ? Math.min(total, Math.max(0, singleGot)) : Math.max(0, singleGot);
      let sum = completedBytes;
      inFlight.forEach((s) => { sum += Math.min(s.want, s.loaded); });
      return total ? Math.min(total, Math.max(0, sum)) : Math.max(0, sum);
    };

    const tick = (force) => {
      const now = Date.now();
      const shown = currentGot();
      if (!total) {
        if (force || now - lastPostAt >= 300) { lastPostAt = now; post('progress', null, shown); }
        return;
      }
      const pct = Math.min(100, Math.floor(shown / total * 100));
      if (force || pct !== lastPct || now - lastPostAt >= 300) {
        lastPct = pct;
        lastPostAt = now;
        post('progress', pct, shown);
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

      /* 大文件走 OPFS：优先 Worker SyncAccessHandle 预分配随机直写，失败回退合并块 WritableStream */
      if (supportRange && total > OPFS_THRESHOLD) {
        await cleanupStaleOpfs();
        opfsRoot = await getOpfsRoot();
        if (opfsRoot) {
          tmpName = '.webdl-' + Date.now() + '-' + Math.random().toString(36).slice(2) + '.part';
          activeOpfs.add(tmpName);
          try {
            tmpHandle = await opfsRoot.getFileHandle(tmpName, { create: true });
            diskWriter = await tryCreateSyncOpfsWriter(tmpName, total, ctx);
            if (!diskWriter) {
              diskWriter = await createWritableOpfsWriter(tmpHandle, ctx);
            }
          } catch (e) {
            if (tmpName) activeOpfs.delete(tmpName);
            diskWriter = null;
            tmpHandle = null;
            opfsRoot = null;
            tmpName = '';
          }
        }
        if (!diskWriter) {
          throw new Error('当前浏览器不支持分块落盘（OPFS），'
            + Math.floor(total / 1048576) + 'MB 文件可能撑爆内存；'
            + '请用 HTTPS 域名打开、改用电脑，或推送下载器');
        }
      }

      const singleShot = async () => {
        check();
        if (diskWriter || total > OPFS_THRESHOLD) {
          throw new Error('网盘未开启分块下载，无法在浏览器内安全合成大文件；请改用推送下载器');
        }
        useSingleGot = true;
        singleGot = 0; lastPct = -1;
        post('progress', 0, 0);
        const res = await gmGet(url, headers, 0, (p) => { singleGot = p.loaded; tick(); }, ctx, null);
        check();
        if (res.status !== 200 && res.status !== 206) throw new Error('HTTP ' + res.status);
        const buf = res.response;
        post('saving', 100, buf.byteLength);
        saveBlob(new Blob([buf]), fileName);
        post('done', 100, buf.byteLength);
        completed = true;
      };

      if (!supportRange) { await singleShot(); return; }

      let isQuark = false;
      try { isQuark = /(?:^|\.)(?:quark\.cn|uc\.cn)$/i.test(new URL(url).hostname); } catch (e) {}
      if (!isQuark) isQuark = !!extractCookieHeader(headers).ck;

      const workerThreads = isQuark ? 3 : THREADS;
      const minChunk = isQuark ? (1024 * 1024) : MIN_CHUNK;
      const maxChunk = MAX_CHUNK;
      const maxRetry = 6;

      let offset = 0;
      let chunk = Math.min(maxChunk, Math.max(minChunk, 2 * 1024 * 1024));
      let lastShrinkAt = 0;
      /* 百度 302 后的真实 CDN 节点 URL 缓存：省去每块 302 跳转并复用 HTTP Keep-Alive */
      let directUrl = '';

      /* 专用于分块阶段的子取消令牌：出错或降级单连接时立刻终止其余所有线程，杜绝僵尸请求 */
      const rangeCtx = makeCtx();
      const unbindRange = ctx.add(() => rangeCtx.cancel());
      const rangeCheck = () => {
        if (ctx.canceled) throw new Error(CANCELED);
        if (rangeCtx.canceled) throw new Error(CANCELED);
        if (diskWriter && diskWriter.getError()) throw diskWriter.getError();
      };

      /* 唤醒等待尾部对冲的空闲线程 */
      const tailWaiters = [];
      const wakeTailWaiters = () => {
        while (tailWaiters.length) tailWaiters.shift()();
      };
      const waitTailOrMs = (ms) => new Promise((resolve) => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          clearTimeout(tm);
          resolve();
        };
        const tm = setTimeout(finish, ms);
        tailWaiters.push(finish);
      });

      const writeCompletedChunk = async (startPos, buf) => {
        if (diskWriter) {
          await diskWriter.write(startPos, buf);
          rangeCheck();
        } else {
          segs.push({ start: startPos, data: buf });
        }
      };

      /* 下载单个槽位（isHedge=true 表示尾部对冲竞速，不因自身失败拖垮主任务） */
      const runSlotAttempt = async (slot, isHedge) => {
        let attempt = 0;
        const limitRetries = isHedge ? 2 : maxRetry;
        for (;;) {
          if (slot.finished) return true;
          rangeCheck();
          const sig = makeAbortSignal();
          const abortFn = () => sig.abort();
          slot.aborters.add(abortFn);
          const t0 = Date.now();
          /* 尾部对冲和重试失败后绕过 directUrl，强制走原始链接重新调度到更快的 CDN 边缘节点 */
          const useCached = !isQuark && !isHedge && attempt === 0 && !!directUrl;
          const reqUrl = useCached ? directUrl : url;
          let attemptLoaded = 0;

          try {
            const res = await gmGet(reqUrl, Object.assign({}, headers, {
              Range: 'bytes=' + slot.start + '-' + slot.end,
            }), slot.want, (p) => {
              if (slot.finished) return;
              attemptLoaded = Math.min(slot.want, p.loaded);
              if (attemptLoaded > slot.loaded) {
                slot.loaded = attemptLoaded;
                tick();
              }
            }, rangeCtx, sig);

            slot.aborters.delete(abortFn);
            if (slot.finished) return true;
            rangeCheck();

            if (res.status === 200 && slot.want < total) {
              throw new Error(RANGE_UNSUPPORTED);
            }
            if (res.status !== 206) {
              if (useCached) directUrl = '';
              throw new Error('HTTP ' + res.status + '（Range 被拒绝）');
            }
            if (!res.response || res.response.byteLength !== slot.want) {
              if (useCached) directUrl = '';
              throw new Error('分块长度不符');
            }

            /* 原子抢占胜出权：谁先下完谁写盘，并立即中止同槽位的另一路对冲请求 */
            if (slot.finished) return true;
            slot.finished = true;
            inFlight.delete(slot.start);
            for (const fn of slot.aborters) {
              if (fn !== abortFn) { try { fn(); } catch (e) {} }
            }
            slot.aborters.clear();

            if (!isQuark && !directUrl && canCacheBaiduFinalUrl(res.finalUrl, url)) {
              directUrl = res.finalUrl;
            }

            completedBytes += slot.want;
            tick();

            /* 平滑自适应分块：鼓励放大到 4~6MB 降低请求频次，不因单次抖动缩块雪崩 */
            if (!isHedge) {
              const duration = Math.max(0.05, (Date.now() - t0) / 1000);
              let next = chunk;
              if (duration < 1.5) next = chunk * 1.35;
              else if (duration < 3.0) next = chunk * 1.1;
              else if (duration > 10.0) next = chunk * 0.72;
              else if (duration > 7.0) next = chunk * 0.85;
              chunk = Math.max(minChunk, Math.min(maxChunk, Math.floor(chunk * 0.65 + next * 0.35)));
            }

            await writeCompletedChunk(slot.start, res.response);
            wakeTailWaiters();
            return true;
          } catch (e) {
            slot.aborters.delete(abortFn);
            if (slot.finished) return true;
            if (diskWriter && diskWriter.getError()) throw diskWriter.getError();
            if (ctx.canceled || rangeCtx.canceled) throw new Error(CANCELED);
            if (e && e.message === RANGE_UNSUPPORTED) throw e;
            if (e && e.message === HEDGED_ABORT) return true;

            if (useCached) directUrl = '';

            /* 仅在主请求且未进入对冲时，才重置槽位进度估算，避免误降进度条 */
            if (!isHedge && !slot.hedged) {
              slot.loaded = 0;
              tick(true);
            }

            if (isHedge) {
              attempt += 1;
              if (attempt >= limitRetries) {
                if (!slot.finished) slot.hedged = false;
                return false;
              }
              await new Promise((r) => setTimeout(r, 600));
              continue;
            }

            /* 带 3 秒冷却的温和缩块（×0.8），杜绝 6 线程同时重试把分块瞬间砍到极小 */
            const now = Date.now();
            if (now - lastShrinkAt >= 3000) {
              lastShrinkAt = now;
              chunk = Math.max(minChunk, Math.floor(chunk * 0.8));
            }
            attempt += 1;
            if (attempt >= limitRetries) {
              if (e && e.message === STALL_ERR) {
                throw new Error('分块持续停滞或限速无响应（已重试 ' + limitRetries + ' 次）');
              }
              throw e;
            }
            tick(true);
            const delay = Math.min(4000, 700 * attempt + Math.floor(Math.random() * 400));
            await new Promise((r) => setTimeout(r, delay));
          }
        }
      };

      const worker = async () => {
        for (;;) {
          rangeCheck();
          if (offset < total) {
            const start = offset;
            const remaining = total - offset;
            let targetChunk = chunk;
            if (remaining < workerThreads * chunk) {
              targetChunk = Math.max(minChunk, Math.ceil(remaining / workerThreads));
            }
            const end = Math.min(start + targetChunk - 1, total - 1);
            const want = end - start + 1;
            offset += want;

            const slot = {
              start,
              end,
              want,
              startedAt: Date.now(),
              loaded: 0,
              finished: false,
              hedged: false,
              aborters: new Set(),
            };
            inFlight.set(start, slot);
            await runSlotAttempt(slot, false);
            continue;
          }

          /* 所有区间均已派发：空闲线程检查是否有耗时过长的尾块，发起对冲竞速 */
          if (inFlight.size === 0) return;
          const now = Date.now();
          let candidate = null;
          for (const s of inFlight.values()) {
            if (!s.finished && !s.hedged && (now - s.startedAt >= HEDGE_DELAY_MS)) {
              if (!candidate || s.startedAt < candidate.startedAt) candidate = s;
            }
          }
          if (candidate) {
            candidate.hedged = true;
            await runSlotAttempt(candidate, true);
            continue;
          }
          await waitTailOrMs(800);
        }
      };

      try {
        await Promise.all(Array(workerThreads).fill(0).map(worker));
      } catch (e) {
        /* 任意线程异常时立刻中止其余所有线程，杜绝僵尸连接残留 */
        rangeCtx.cancel();
        wakeTailWaiters();
        if (diskWriter && diskWriter.getError()) throw diskWriter.getError();
        check();
        if (e && e.message === RANGE_UNSUPPORTED) {
          unbindRange();
          if (diskWriter) {
            await diskWriter.abort();
            diskWriter = null;
          }
          await singleShot();
          return;
        }
        throw e;
      } finally {
        unbindRange();
        wakeTailWaiters();
      }

      if (diskWriter && diskWriter.getError()) throw diskWriter.getError();
      check();
      post('saving', 100, total);
      if (diskWriter) {
        await diskWriter.close();
        const file = await tmpHandle.getFile();
        saveBlob(file, fileName);   /* OPFS 磁盘文件 → 浏览器下载器 */
        completed = true;
      } else {
        segs.sort((a, b) => a.start - b.start);
        saveBlob(new Blob(segs.map((s) => s.data)), fileName);
        completed = true;
      }
      post('done', 100, total);
    } finally {
      if (!completed) ctx.cancel();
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
          if (diskWriter) { try { await diskWriter.abort(); } catch (e) {} }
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
