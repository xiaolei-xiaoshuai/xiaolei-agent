// node --test electron-xlb/static-server.node-test.mjs — 同源网关守卫（不碰真实 8001/8801）
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { startGateway } from "./static-server.mjs";

function tempDist() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "xlb-dist-"));
  fs.mkdirSync(path.join(dir, "assets"));
  fs.writeFileSync(path.join(dir, "index-xlb.html"), "<html>XLB</html>");
  fs.writeFileSync(path.join(dir, "assets", "app.js"), "console.log(1)");
  return dir;
}

/** 假上游 8001：/api/echo 回显 method+path, /api/sse 流式 2 块；close() 必须调（否则 node --test 挂住） */
function fakeUpstream() {
  return new Promise((resolve) => {
    const s = http.createServer((req, res) => {
      if (req.url === "/api/echo") {
        let body = "";
        req.on("data", (c) => (body += c));
        req.on("end", () => {
          res.writeHead(200, { "content-type": "application/json" });
          res.end(JSON.stringify({ method: req.method, url: req.url, body: body || null }));
        });
        return;
      }
      if (req.url === "/api/sse") {
        res.writeHead(200, { "content-type": "text/event-stream" });
        res.write("data: one\n\n");
        setTimeout(() => {
          res.write("data: two\n\n");
          res.end();
        }, 50);
        return;
      }
      res.writeHead(404);
      res.end();
    });
    s.listen(0, "127.0.0.1", () =>
      resolve({
        url: `http://127.0.0.1:${s.address().port}`,
        close: () =>
          new Promise((r) => {
            s.closeAllConnections?.();
            s.close(r);
          }),
      }),
    );
  });
}

test("网关: /api/health 本地答 + 静态 + /api 代理 + 穿越拒绝", async () => {
  const dist = tempDist();
  const up = await fakeUpstream();
  const gw = await startGateway({ distDir: dist, apiTarget: up.url, port: 0, host: "127.0.0.1" });

  try {
    const base = `http://127.0.0.1:${gw.port}`;

    // /api/health = 网关本地
    let r = await fetch(`${base}/api/health`);
    assert.equal(r.status, 200);
    assert.deepEqual(await r.json(), { ok: true, gateway: true });

    // 静态 index
    r = await fetch(`${base}/index-xlb.html`);
    assert.equal(r.status, 200);
    assert.ok((await r.text()).includes("XLB"));
    // / → index-xlb.html
    r = await fetch(`${base}/`);
    assert.ok((await r.text()).includes("XLB"));
    // 资源文件
    r = await fetch(`${base}/assets/app.js`);
    assert.equal(r.headers.get("content-type"), "text/javascript; charset=utf-8");

    // /api 代理（含 POST body 转发）
    r = await fetch(`${base}/api/echo`, { method: "POST", body: "x=1" });
    assert.deepEqual(await r.json(), { method: "POST", url: "/api/echo", body: "x=1" });

    // SSE 流式转发（两块都要到, 不被缓冲吞）
    r = await fetch(`${base}/api/sse`);
    assert.ok(r.headers.get("content-type").includes("event-stream"));
    const text = await r.text();
    assert.ok(text.includes("data: one") && text.includes("data: two"));

    // 目录穿越 → 403
    r = await fetch(`${base}/${encodeURIComponent("../..")}etc`);
    assert.ok([403, 404].includes(r.status), `穿越应 403/404, 实际 ${r.status}`);
  } finally {
    await gw.close();
    await up.close();
  }
});

test("网关: /dag-monitor.html 同源直供源码单文件（不进 vite dist 也能打开）", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "xlb-monitor-dist-"));
  const dist = path.join(dir, "dist");
  fs.mkdirSync(dist);
  fs.writeFileSync(path.join(dist, "index-xlb.html"), "<html>XLB</html>");
  // 监控页在 dist 的兄弟目录（= ui/omb/dag-monitor.html）
  fs.writeFileSync(path.join(dir, "dag-monitor.html"), "<html>DAG MONITOR SOURCE</html>");
  const up = await fakeUpstream();
  const gw = await startGateway({ distDir: dist, apiTarget: up.url, port: 0, host: "127.0.0.1" });
  try {
    const r = await fetch(`http://127.0.0.1:${gw.port}/dag-monitor.html?runId=abc`);
    assert.equal(r.status, 200);
    assert.ok(r.headers.get("content-type").includes("text/html"));
    assert.ok((await r.text()).includes("DAG MONITOR SOURCE"));
    // 同路径的 API 仍走代理（不被静态路由吞）
    const a = await fetch(`http://127.0.0.1:${gw.port}/api/echo`);
    assert.deepEqual(await a.json(), { method: "GET", url: "/api/echo", body: null });
  } finally {
    await gw.close();
    await up.close();
  }
});

test("网关: 端口占用自动顺延", async () => {
  const dist = tempDist();
  const up = await fakeUpstream();
  let g1 = null, g2 = null;
  try {
    g1 = await startGateway({ distDir: dist, apiTarget: up.url, port: 8910 });
    g2 = await startGateway({ distDir: dist, apiTarget: up.url, port: 8910 });
    assert.notEqual(g1.port, g2.port, "第二个网关必须换端口");
  } finally {
    if (g1) await g1.close();
    if (g2) await g2.close();
    await up.close();
  }
});
