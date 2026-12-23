/**
 * main.mjs — 小雷版 Agent 桌面壳（Electron main）
 *
 * 设计稿 M2 口径：取壳取件，不搬 OMB server。本壳只做三件事：
 *   1. 服务生命周期 — 8001 健康则复用（external，退出不杀），否则 spawn
 *      worktree .venv/bin/python main.py；
 *   2. 同源网关 — dist/ 静态 + /api 反代（static-server.mjs），窗口加载
 *      http://127.0.0.1:<gw>/index-xlb.html（vite 绝对路径产物 + 跨域一并解决）；
 *   3. tray — 显示窗口 / 重启服务 / 停止服务 / 退出。
 * 聊天/审批/SSE 全走 HTTP，不进 IPC（preload 只暴露最小面）。
 */
import path from "node:path";
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { spawn } from "node:child_process";
import electron from "electron";
const { app, BrowserWindow, Menu, Tray, nativeImage, shell, ipcMain, dialog } = electron;
import { startGateway } from "./static-server.mjs";
import { XLB_API_PORT, spawnArgs, waitUntilReady } from "./service.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const uiOmbDir = path.resolve(__dirname, "..");
const distDir = path.join(uiOmbDir, "dist");
const { cmd: PYTHON, args: [MAIN_PY], venv, root } = spawnArgs(uiOmbDir);

/** tray 16x16 纯色 PNG（服务在跑=蓝, 无=灰）— base64 内嵌, 零资源文件。 */
const TRAY_ICONS = {
  on: "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAEUlEQVR4nGOw6P77HwWPbAEAyfKzCfyYlNMAAAAASUVORK5CYII=",
  off: "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAYAAAAf8/9hAAAAEUlEQVR4nGOoqGj4j4pHtAAATLqiyeA5mHwAAAAASUVORK5CYII=",
};

let win = null;
let service = { proc: null, external: false, started: false };
let gateway = { url: "", port: 0, close: async () => {} };

async function ensureService(log) {
  if (service.started) return true;
  const target = `http://127.0.0.1:${XLB_API_PORT}`;
  // 短探针判"外部已有服务"（external 绝不杀）；冷启动才 spawn + 长等
  const external = await waitUntilReady(globalThis.fetch, { target, timeoutMs: 2500, pollMs: 800 });
  if (external) {
    service.external = true;
    log(`8001 已有健康服务 → 复用 (external, 本壳退出不会杀它)`);
  } else {
    log(`8001 未就绪 → spawn ${venv ? "venv" : PYTHON} main.py (cwd=${root})`);
    service.proc = spawn(PYTHON, [MAIN_PY], {
      cwd: root,
      stdio: "inherit",
      detached: false,
    });
  }
  const ready = await waitUntilReady(globalThis.fetch, { target, timeoutMs: 60_000 });
  service.started = true;
  if (!ready && !service.external) {
    log("服务 60s 未就绪 — 窗口仍会打开, 页面 /api/health 可见失败");
  }
  setTrayIcon();
  return ready;
}

function stopService(log) {
  if (service.proc) {
    log("停止自起的服务（external 服务不受影响）");
    try {
      service.proc.kill("SIGTERM");
    } catch {
      /* 已退出 */
    }
    service.proc = null;
  }
  service.started = false;
  setTrayIcon();
}

async function restartService(log) {
  stopService(log);
  await ensureService(log);
}

/** 打开 DAG 监控窗口（独立 BrowserWindow，加载 index-xlb.html?monitor=1&runId=...） */
const openMonitorWindow = (runId) => {
  if (!gateway?.url) {
    console.log("[xlb-shell] 网关未就绪，监控窗口延后打开");
    return;
  }
  const monitorWin = new BrowserWindow({
    width: 1000,
    height: 700,
    minWidth: 800,
    title: `小雷版 · DAG 监控${runId ? ` · ${String(runId).slice(0, 8)}` : ""}`,
    backgroundColor: "#0d1117",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  const url = `${gateway.url}/dag-monitor.html${runId ? `?runId=${encodeURIComponent(String(runId))}` : ""}`;
  monitorWin.loadURL(url);
};

function setTrayIcon() {
  tray?.setImage(
    trayIcon(fs.existsSync(MAIN_PY) && service.started ? TRAY_ICONS.on : TRAY_ICONS.off),
  );
}

/** base64 PNG → 16x16 nativeImage（Electron 43 无 createFromBase64） */
const trayIcon = (b64) => nativeImage.createFromBuffer(Buffer.from(b64, "base64"), 16, 16);
let tray = null;

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", (argv) => {
    if (win) {
      if (win.minimized) win.restore();
      win.show();
      win.focus();
    }
    const monitorArg = (argv || []).find((a) => a.startsWith("--monitor="));
    if (monitorArg) openMonitorWindow(monitorArg.slice("--monitor=".length));
  });
}

app.whenReady().then(async () => {
  const log = (...a) => console.log("[xlb-shell]", ...a);
  if (!fs.existsSync(distDir)) {
    log(`dist 不存在 — 先跑 npm run build (当前 ${distDir})`);
    dialog.showErrorBox("小雷版 Agent", "未找到构建产物 dist/，请先在 ui/omb 执行 npm run build");
  }

  const ready = await ensureService(log);
  log(ready ? "服务就绪" : "服务未就绪（继续开窗，页面内提示）");

  // 网关（dist 缺失时也要开 — 页面能看到 404, 好排查）
  try {
    gateway = await startGateway({
      distDir,
      port: Number(process.env.XLB_UI_PORT || 8801),
    });
    log(`网关: ${gateway.url} (静态 dist/ + /api → 8001)`);
  } catch (e) {
    log("网关启动失败:", e);
  }

  win = new BrowserWindow({
    width: 1200,
    height: 800,
    minWidth: 900,
    title: "小雷版 Agent",
    backgroundColor: "#0d1117",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  if (gateway.url) {
    await win.loadURL(`${gateway.url}/index-xlb.html`);
  } else {
    await win.loadURL("about:blank");
    dialog.showErrorBox("小雷版 Agent", "同源网关启动失败，无法加载页面（见控制台日志）");
  }
  win.webContents.setWindowOpenHandler(({ url }) => {
    // 同源网关 URL（如 XlbShell 顶栏"样张"按钮 → /xlb-preview.html）→ 壳内单例窗, 不外弹
    if (gateway.url && String(url).startsWith(gateway.url)) { openPreview(); return { action: "deny" }; }
    if (/^https?:/i.test(url)) shell.openExternal(url);
    return { action: "deny" };
  });

  // 启动参数 --monitor=<runId> → 打开监控窗口
  const monitorArg = process.argv.find((a) => a.startsWith("--monitor="));
  if (monitorArg) openMonitorWindow(monitorArg.slice("--monitor=".length));

  // tray — 失败不致命（某些 Linux 无 tray 守护）
  // 设计样张窗口（xlb-preview.html，同网关源；常驻单例，菜单点击聚焦或重开）
  let previewWin = null;
  const openPreview = () => {
    if (previewWin && !previewWin.isDestroyed()) { previewWin.show(); previewWin.focus(); return; }
    previewWin = new BrowserWindow({
      width: 1100, height: 760, minWidth: 860,
      title: "小雷版 · 设计样张",
      backgroundColor: "#070707",
      parent: win, modal: false,
      webPreferences: { contextIsolation: true, nodeIntegration: false },
    });
    if (gateway.url) previewWin.loadURL(`${gateway.url}/xlb-preview.html`);
    previewWin.on("closed", () => { previewWin = null; });
  };
  try {
    tray = new Tray(trayIcon(TRAY_ICONS.on));
    tray.setToolTip("小雷版 Agent");
    const refreshTray = () => {
      const svc = service.external
        ? "外部 8001（壳退出不杀）"
        : service.proc
          ? "自起 Python 服务"
          : "服务未运行";
      tray.setContextMenu(
        Menu.buildFromTemplate([
          { label: "显示窗口", click: () => { win?.show(); win?.focus(); } },
          { label: "设计样张", click: () => openPreview() },
          { label: `服务：${svc}`, enabled: false },
          { type: "separator" },
          { label: "重启服务", click: async () => restartService(log) },
          { label: "停止服务", click: () => stopService(log) },
          { type: "separator" },
          { label: "退出", click: () => app.quit() },
        ]),
      );
    };
    refreshTray();
    refreshTrayInterval = setInterval(refreshTray, 5000);
  } catch (e) {
    log("tray 不可用（继续无 tray 运行）:", e.message);
  }

  ipcMain.handle("xlb:service-state", () => ({
    port: XLB_API_PORT,
    external: service.external,
    running: Boolean(service.proc?.pid || service.external),
  }));
  ipcMain.handle("xlb:stop-service", () => {
    stopService(log);
    return true;
  });
  ipcMain.handle("xlb:restart-service", async () => {
    await restartService(log);
    return true;
  });
  ipcMain.handle("xlb:open-external", (_e, url) => {
    if (/^https?:\/\//i.test(String(url))) return shell.openExternal(url);
    return false;
  });
  ipcMain.handle("xlb:open-monitor", async (_e, runId) => {
    openMonitorWindow(runId);
    return true;
  });
  setTrayIcon();
});

let refreshTrayInterval = null;

app.on("will-quit", () => {
  clearInterval(refreshTrayInterval);
  stopService(console.log);
});

// macOS 惯例：关窗不退出（tray 常驻）；其它平台关窗即退
app.on("window-all-closed", () => {
  if (process.platform !== "darwin") app.quit();
});
