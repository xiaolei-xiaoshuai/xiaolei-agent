/**
 * service.mjs — 小雷版 Python 服务生命周期（纯逻辑，不 import electron → node 可测）
 *
 * 语义（设计稿 M2）：
 *   - 8001 已有健康服务 → external=true，直接复用（桌面壳退出绝不杀它）
 *   - 未起 → spawn 仓库 .venv/bin/python main.py，轮询 /api/health 直到就绪
 *   - 就绪探针：GET http://127.0.0.1:8001/api/health → 2xx
 */
import fs from "node:fs";
import { fileURLToPath } from "node:url";

export const XLB_API_PORT = Number(process.env.XLB_API_PORT || 8001);
export const XLB_API_TARGET = `http://127.0.0.1:${XLB_API_PORT}`;

/** worktree 根（小雷版agent-ui）= ui/omb 上两级。非 ASCII 路径必须走 fileURLToPath
 *  (URL.pathname 是百分号编码形态, 直接拼 fs 路径会碎)。 */
export function worktreeRoot(uiOmbDir) {
  const abs = uiOmbDir.startsWith("/") ? uiOmbDir : `/${uiOmbDir}`;
  return fileURLToPath(new URL("../../", `file://${abs}/`)).replace(/\/+$/, "");
}

/** 服务启动命令：优先 .venv 解释器（存在才算），否则 XLB_PYTHON，否则 python3。 */
export function spawnArgs(uiOmbDir) {
  const root = worktreeRoot(uiOmbDir);
  const venv = `${root}/.venv/bin/python`;
  const mainPy = `${root}/main.py`;
  if (fs.existsSync(venv) && !process.env.XLB_PYTHON) {
    return { root, cmd: venv, args: [mainPy], venv: true };
  }
  return { root, cmd: process.env.XLB_PYTHON || "python3", args: [mainPy], venv: false };
}

/** 健康探针（fetch 注入以便测试）：2xx → true。 */
export async function probeHealth(fetchImpl, target = XLB_API_TARGET, timeoutMs = 2000) {
  const fetchFn = fetchImpl || globalThis.fetch;
  if (!fetchFn) return false;
  try {
    const r = await fetchFn(`${target}/api/health`, {
      signal: AbortSignal.timeout(timeoutMs),
    });
    return r.ok;
  } catch {
    return false;
  }
}

/** 等服务就绪：polling fetch 直到 2xx 或超时。返回 true=就绪。 */
export async function waitUntilReady(fetchImpl, {
  target = XLB_API_TARGET,
  timeoutMs = 30_000,
  pollMs = 500,
  sleep = (ms) => new Promise((res) => setTimeout(res, ms)),
} = {}) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    if (await probeHealth(fetchImpl, target)) return true;
    if (Date.now() >= deadline) return false;
    await sleep(pollMs);
  }
}
