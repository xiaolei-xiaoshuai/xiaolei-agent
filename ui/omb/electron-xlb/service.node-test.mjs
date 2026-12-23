// node --test electron-xlb/service.node-test.mjs — 服务生命周期纯逻辑守卫（不碰真实 8001）
import test from "node:test";
import assert from "node:assert/strict";
import { spawnArgs, probeHealth, waitUntilReady, worktreeRoot, XLB_API_TARGET } from "./service.mjs";

const uiOmbDir = "/Volumes/应用及项目扩展/小雷版agent-ui/ui/omb";

test("worktreeRoot: ui/omb → worktree 根", () => {
  assert.equal(worktreeRoot(uiOmbDir), "/Volumes/应用及项目扩展/小雷版agent-ui");
});

test("spawnArgs: venv 存在 → 用 venv 解释器 + main.py 绝对路径", () => {
  const a = spawnArgs(uiOmbDir);
  assert.equal(a.cmd, `${a.root}/.venv/bin/python`);
  assert.equal(a.args[0], `${a.root}/main.py`);
  assert.equal(a.venv, true);
});

test("spawnArgs: XLB_PYTHON 显式覆盖优先", () => {
  process.env.XLB_PYTHON = "/opt/custom/python3";
  try {
    const a = spawnArgs(uiOmbDir);
    assert.equal(a.cmd, "/opt/custom/python3");
    assert.equal(a.venv, false);
  } finally {
    delete process.env.XLB_PYTHON;
  }
});

test("probeHealth: 200 → true; 404/异常 → false", async () => {
  assert.equal(
    await probeHealth(() => Promise.resolve({ ok: true })),
    true,
  );
  assert.equal(
    await probeHealth(() => Promise.resolve({ ok: false, status: 404 })),
    false,
  );
  assert.equal(
    await probeHealth(() => Promise.reject(new Error("econnrefused"))),
    false,
  );
  // 无注入 fetch → 走 globalThis.fetch; 指向必然拒绝的端口 → false 不抛
  assert.equal(
    await probeHealth(undefined, "http://127.0.0.1:1", 500),
    false,
  );
});

test("waitUntilReady: 第 3 次探活成功 → true (不真等 30s)", async () => {
  let n = 0;
  const fakeFetch = () => {
    n += 1;
    return Promise.resolve({ ok: n >= 3 });
  };
  const result = await waitUntilReady(fakeFetch, {
    target: XLB_API_TARGET,
    timeoutMs: 10_000,
    pollMs: 1,
    sleep: async () => {},
  });
  assert.equal(result, true);
  assert.equal(n, 3);
});

test("waitUntilReady: 永不就绪 → 超时 false", async () => {
  const result = await waitUntilReady(() => Promise.resolve({ ok: false }), {
    target: XLB_API_TARGET,
    timeoutMs: 5,
    pollMs: 2,
    sleep: async () => {},
  });
  assert.equal(result, false);
});
