# P0 UI缺陷修复任务清单

**分支**: fix/p0-ui-defects
**创建时间**: 2026-11-20
**最后更新**: 2026-11-20

## 任务列表

- [x] **P0-1: 修复API超时竞态条件**
  - 文件: `ui/omb/src/state/api.ts:29-37`
  - 状态: ✅ 已完成
  - 修法: 把 `AbortSignal.timeout(timeoutMs)` 的创建提到 `AbortSignal.any` 之前（消除 signal 已 abort 但 timeout 还在建立的竞态）；同时保留 `timeoutMs === undefined` 时直接用原 signal 的语义（避免 `AbortSignal.timeout(undefined)` 抛 TypeError）

- [x] **P0-2: 修复WebSocket无限重连**
  - 文件: `ui/omb/src/xlb/xlb-api.ts`
  - 状态: ✅ 已完成
  - 修法: 新增 `MAX_RECONNECT_ATTEMPTS = 10` / `RECONNECT_DELAY_BASE = 1000`；`ws.onclose` 超过最大次数后 `setReconnecting(false)` 并 `console.error` 放弃重连，不再无限循环

- [x] **P0-3: IPC通信统一错误处理**
  - 文件: `ui/omb/electron/preload.cjs`
  - 状态: ✅ 已完成
  - 修法: 新增 `invoke(channel, ...args)` 包装函数，统一剥离 `Error invoking remote method '<channel>': Error: ` 前缀并规范化非 Error rejection；全文件 152 处 `ipcRenderer.invoke(` 改走该包装；`saveFile` 冗余的双重 catch 简化为单次

- [x] **P0-4: 系统托盘跨平台兼容**
  - 文件: `ui/omb/electron/system-tray.mjs`
  - 状态: ✅ 已完成
  - 修法: 用 `crypto.randomUUID()` 生成每进程唯一 tray id（替代硬编码 GUID，消 Windows 多实例冲突）；`click` 与 `double-click` 分离；上下文菜单新增 Hide Window 项

- [x] **P0-5: Sentry错误追踪集成**
  - 文件: `ui/omb/sentry-integration.ts`（渲染进程）、`ui/omb/electron-xlb/sentry-integration.mjs`（主进程）
  - 状态: ✅ 代码完成
  - 内容: 渲染进程 init（DSN/环境/release/tracing/replay/错误边界/敏感路径脱敏/常见噪音 ignore）；主进程 init（uncaughtException/unhandledRejection/IPC/崩溃捕获 + will-quit flush）；`captureException` / `addBreadcrumb` / `setUser` / `setTag` API
  - 依赖: `@sentry/react` + `@sentry/electron` 已写入 `ui/omb/package.json`（pnpm add 网络超时中断，依赖需后续 `pnpm install` 补齐）

- [x] **P0-6: Playwright E2E 测试框架**
  - 文件: `ui/omb/playwright.config.ts`、`ui/omb/e2e/app.spec.ts`、`ui/omb/e2e/global-setup.ts`、`ui/omb/e2e/global-teardown.ts`
  - 状态: ✅ 脚手架完成
  - 内容: 4 项目（chromium/electron/mobile-chrome/mobile-safari）、webServer 自动起 dev server、trace/screenshot/video、global setup/teardown、app.spec.ts 覆盖加载/导航/设置/聊天/键盘/响应式
  - 依赖: `@playwright/test` 已写入 devDependencies + `e2e`/`e2e:ui` scripts

- [x] **P0-7: CI/CD 集成前端测试**
  - 文件: `.github/workflows/ci-cd.yml`
  - 状态: ✅ 已完成
  - 内容: 拆 `backend`（原 pytest）与 `frontend` 两 job；frontend 走 pnpm/setup-node + `typecheck` + `lint` + `test` + `playwright/action@v1` 跑 E2E

## 验证结果

- `node --check` 通过: `electron/preload.cjs`、`electron/system-tray.mjs`
- `python3 -m json.tool` 通过: `ui/omb/package.json`
- `yaml.safe_load` 通过: `.github/workflows/ci-cd.yml`
- `git diff --stat` 确认改动范围与目标文件一致

## 遗留项

1. `pnpm install` 需补跑（网络慢导致 @sentry/* 与 @playwright/test 未实际落到 node_modules）
2. Sentry DSN 需在部署环境注入（`VITE_SENTRY_DSN` / `SENTRY_DSN`），当前为空时优雅降级
3. E2E 用例为脚手架，需按真实 DOM 结构调整选择器
4. Electron 主进程 sentry 集成需在 `main.mjs` 显式调用 `initSentryMain()` 才生效