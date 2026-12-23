/**
 * static-server.mjs — 桌面壳的同源网关（纯 node，不 import electron → node 可测）
 *
 * 为什么需要它：vite build 产物 dist/index-xlb.html 里资源是绝对路径 /assets/*，
 * file:// 加载会碎；直接 loadURL 8001 又是跨域。网关在 127.0.0.1:XLB_UI_PORT 上：
 *   - /api/*   → 反向代理到 XLB_API_TARGET（chat/审批/SSE 全同源，CORS 无关）
 *   - /api/health → 网关本地答 {"ok":true,"gateway":true}（前端区分"壳活着"）
 *   - 其余 GET → 服务 dist/ 静态（防目录穿越）
 * 端口被占用 → 换下一个，直到成功。
 */
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { XLB_API_TARGET } from "./service.mjs";

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".woff2": "font/woff2",
  ".txt": "text/plain; charset=utf-8",
};

/**
 * WebSocket 反向代理：浏览器到网关的 WS 升级请求，原样转到上游 8001。
 * 没有这段时 HTTP /api 反代正常，但所有 WS（实时画面帧流 / 锁 / 接管 / DAG
 * 监控）握手会超时——真机 EGO 测试才暴露。只代理 /api/* 且必须带 Upgrade 头。
 */
function proxyWebSocket(req, socket, head, apiTarget) {
  const targetUrl = new URL(req.url, apiTarget);
  targetUrl.protocol = targetUrl.protocol === "https:" ? "wss:" : "ws:";
  const upstream = http.request({
    hostname: targetUrl.hostname,
    port: targetUrl.port || 80,
    path: targetUrl.pathname + targetUrl.search,
    method: req.method,
    headers: { ...req.headers, host: targetUrl.host },
  });
  upstream.on("upgrade", (upRes, upSocket, upHead) => {
    socket.write(
      "HTTP/1.1 101 Switching Protocols\r\n" +
      "Upgrade: websocket\r\n" +
      "Connection: Upgrade\r\n" +
      // 必须转发 Accept: 上游按我们转发的 sec-websocket-key 算出, 客户端 WS 会校验它,
      // 缺失即握手失败 (python websockets 报 InvalidHeader missing Sec-WebSocket-Accept)
      (upRes.headers["sec-websocket-accept"] ? `Sec-WebSocket-Accept: ${upRes.headers["sec-websocket-accept"]}\r\n` : "") +
      (upRes.headers["sec-websocket-protocol"] ? `Sec-WebSocket-Protocol: ${upRes.headers["sec-websocket-protocol"]}\r\n` : "") +
      // permessage-deflate 同理: 客户端的 ext 报价我们原样转给了上游, 上游若接受,
      // 帧就带 RSV1 压缩位; 不回传这行, 客户端不知道压缩已激活, 收到 RSV1 帧即
      // 判协议错误 (python websockets 实测报 "reserved bits must be 0")
      (upRes.headers["sec-websocket-extensions"] ? `Sec-WebSocket-Extensions: ${upRes.headers["sec-websocket-extensions"]}\r\n` : "") +
      "\r\n"
    );
    if (upHead.length) socket.write(upHead);
    upSocket.pipe(socket);
    socket.pipe(upSocket);
    // upgrade 后两个裸 socket 脱离 request 对象的错误处理; 任一侧 ECONNRESET 若没有
    // error 监听, 会变成未捕获异常直接杀掉整个网关进程 (真机: LiveView 反复断连把壳带崩)。
    // 一侧死, 另一侧跟着销毁, 双方都静默 (断连重连是常态, 不打日志)。
    upSocket.on("error", () => socket.destroy());
    socket.on("error", () => upSocket.destroy());
    upSocket.on("close", () => socket.destroy());
    socket.on("close", () => upSocket.destroy());
  });
  upstream.on("error", () => socket.destroy());
  upstream.end();
  if (head.length) upstream.write(head);
}

function proxyRequest(req, res, apiTarget) {
  const targetUrl = new URL(req.url, apiTarget);
  const upstream = http.request(
    targetUrl,
    {
      method: req.method,
      headers: { ...req.headers, host: targetUrl.host },
    },
    (up) => {
      // SSE：逐块转发 + 关代理头, 不缓冲
      res.writeHead(up.statusCode || 502, {
        ...up.headers,
        "cache-control": "no-cache",
        "connection": "keep-alive",
      });
      up.pipe(res);
    },
  );
  upstream.on("error", () => {
    if (!res.headersSent) res.writeHead(502, { "content-type": "application/json" });
    res.end(JSON.stringify({ detail: "上游小雷版服务不可达" }));
  });
  req.pipe(upstream);
}

/**
 * 起网关。返回 { url, port, close }。
 * @param {object} opts { distDir, apiTarget, port, host }
 */
export function startGateway(opts) {
  const { distDir, apiTarget = XLB_API_TARGET, host = "127.0.0.1", port = 8801 } = opts;
  const root = path.resolve(distDir);
  // 监控页是 ui/omb/dag-monitor.html 源码（自包含单文件，不进 vite dist），
  // 但 Electron 监控窗从同源网关加载它（main.mjs openMonitorWindow）——
  // dist/ 里没有该文件 → 真机 404 "not found"。显式同源兜底，默认取 dist 兄弟目录。
  const monitorHtml = path.join(path.dirname(root), "dag-monitor.html");

  const server = http.createServer((req, res) => {
    const u = new URL(req.url, `http://${host}`);
    if (u.pathname === "/api/health") {
      res.writeHead(200, { "content-type": "application/json" });
      return res.end(JSON.stringify({ ok: true, gateway: true }));
    }
    if (u.pathname.startsWith("/api/") || u.pathname === "/api") {
      return proxyRequest(req, res, apiTarget);
    }
    // DAG 监控页：源码单文件，不在 vite dist 里；同源直供（Electron 监控窗要用）
    if (u.pathname === "/dag-monitor.html") {
      fs.readFile(monitorHtml, (err, buf) => {
        if (err) {
          res.writeHead(404);
          return res.end("not found");
        }
        res.writeHead(200, { "content-type": MIME[".html"] });
        res.end(req.method === "HEAD" ? undefined : buf);
      });
      return;
    }
    // 静态
    if (req.method !== "GET" && req.method !== "HEAD") {
      res.writeHead(405);
      return res.end();
    }
    let file = u.pathname === "/" ? "/index-xlb.html" : u.pathname;
    const resolved = path.normalize(path.join(root, file));
    if (!resolved.startsWith(root + path.sep) && resolved !== root) {
      res.writeHead(403);
      return res.end("forbidden");
    }
    fs.readFile(resolved, (err, buf) => {
      if (err) {
        res.writeHead(404);
        return res.end("not found");
      }
      res.writeHead(200, {
        "content-type": MIME[path.extname(resolved).toLowerCase()] || "application/octet-stream",
      });
      res.end(req.method === "HEAD" ? undefined : buf);
    });
  });

  // WS 升级：HTTP createServer 默认不处理 Upgrade，必须显式挂；不挂则所有 WS 握手超时
  server.on("upgrade", (req, socket, head) => {
    const u = new URL(req.url, `http://${host}`);
    if (u.pathname.startsWith("/api/") || u.pathname === "/api") {
      proxyWebSocket(req, socket, head, apiTarget);
    } else {
      socket.destroy();
    }
  });

  return new Promise((resolve, reject) => {
    let attempt = port;
    const tryListen = (p) => {
      server.removeAllListeners("error");
      server.once("error", (e) => {
        if (e.code === "EADDRINUSE" && p + 10 <= port + 100) tryListen(p + 1);
        else reject(e);
      });
      server.once("listening", () => {
        // port=0 (ephemeral) 时按真实绑定端口回报
        const real = server.address().port;
        resolve({
          url: `http://${host}:${real}`,
          port: real,
          close: () =>
            new Promise((r) => {
              server.close(() => r());
              // ECONNRESET 的长连接 (SSE) 会挂住 close — 强制销毁
              setTimeout(() => {
                server.closeAllConnections?.();
                r();
              }, 1500).unref?.();
            }),
        });
      });
      server.listen(p, host);
    };
    tryListen(attempt);
  });
}
