/**
 * preload.cjs — 小雷版桌面壳最小 IPC 面（设计稿 M2：聊天/审批全走 HTTP, 不进 IPC）
 * 渲染层拿到 window.xlb = { serviceState, stopService, restartService, openExternal }
 */
const { contextBridge, ipcRenderer, webUtils } = require("electron");

contextBridge.exposeInMainWorld("xlb", {
  /** 服务状态 { port, external, running } */
  serviceState: () => ipcRenderer.invoke("xlb:service-state"),
  stopService: () => ipcRenderer.invoke("xlb:stop-service"),
  restartService: () => ipcRenderer.invoke("xlb:restart-service"),
  /** 外部链接走系统浏览器（http/https 白名单在主进程再检一次） */
  openExternal: (url) => ipcRenderer.invoke("xlb:open-external", String(url || "")),
  /** 拖进窗口的真实文件路径（webUtils 是安全取法） */
  getDropFilePath: (file) => webUtils.getPathForFile(file),
});

contextBridge.exposeInMainWorld("xlbApi", {
  /** 打开 DAG 监控窗口（runId 可选；不给则按当前运行显示） */
  openMonitor: (runId) => ipcRenderer.invoke("xlb:open-monitor", String(runId || "")),
});
