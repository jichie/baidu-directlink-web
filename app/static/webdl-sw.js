/* 直链提取站 · 流式下载 Service Worker
 *
 * 页面把 OPFS 里的大文件通过 MessageChannel 分片喂进来，这里以 HTTP 响应流的
 * 形式交给浏览器下载器。这样下载器拿到的是普通网络流，会边收边写盘，不再像
 * Blob URL 那样可能被移动端 WebView 整包读进内存导致崩溃。
 *
 * 协议（页面 -> SW）：
 *   {type:'stream', token, name, size} + MessagePort
 *   port: {type:'chunk', data: ArrayBuffer} / {type:'end'} / {type:'error', error}
 * SW -> 页面：
 *   {type:'ready'} / {type:'pull'} / {type:'cancel'}
 */

const streams = new Map();

self.addEventListener('install', () => self.skipWaiting());

self.addEventListener('activate', (ev) => {
  ev.waitUntil(self.clients.claim());
});

self.addEventListener('message', (ev) => {
  const d = ev.data || {};
  if (d.type !== 'stream' || !d.token || !ev.ports || !ev.ports[0]) return;
  const port = ev.ports[0];
  let controller = null;
  let closed = false;

  const stream = new ReadableStream({
    start(c) {
      controller = c;
      try { port.postMessage({ type: 'ready' }); } catch (e) {}
    },
    pull() {
      try { if (!closed) port.postMessage({ type: 'pull' }); } catch (e) {}
    },
    cancel() {
      closed = true;
      try { port.postMessage({ type: 'cancel' }); } catch (e) {}
      streams.delete(d.token);
    },
  }, { highWaterMark: 1 });

  streams.set(d.token, { stream, name: d.name || 'download', size: Number(d.size) || 0 });

  port.onmessage = (e) => {
    const m = e.data || {};
    if (!controller || closed) return;
    try {
      if (m.type === 'chunk' && m.data) {
        controller.enqueue(new Uint8Array(m.data));
      } else if (m.type === 'end') {
        closed = true;
        controller.close();
        streams.delete(d.token);
      } else if (m.type === 'error') {
        closed = true;
        controller.error(new Error(m.error || 'stream error'));
        streams.delete(d.token);
      }
    } catch (err) {
      /* 下载器取消后 enqueue 会抛错，忽略即可 */
    }
  };
});

self.addEventListener('fetch', (ev) => {
  const url = new URL(ev.request.url);
  if (url.origin !== self.location.origin) return;
  if (!url.pathname.startsWith('/__webdl/')) return;

  const token = url.pathname.slice('/__webdl/'.length);
  const s = streams.get(token);
  if (!s) {
    ev.respondWith(new Response('download stream not found', { status: 404 }));
    return;
  }

  const headers = {
    'Content-Type': 'application/octet-stream',
    'Content-Disposition': "attachment; filename*=UTF-8''" + encodeURIComponent(s.name),
    'Cache-Control': 'no-store',
  };
  if (s.size) headers['Content-Length'] = String(s.size);
  ev.respondWith(new Response(s.stream, { headers }));
});