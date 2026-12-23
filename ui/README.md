# ui/ — 小雷版 Agent 页面层（OpenMausBot 壳引入）

设计稿：`docs/design/2026-10-23-openmausbot-ui-integration.md`

## 布局

```
ui/
├── xiaolei-protocol/   事件/会话契约（M0 对齐 api/routes/session_adapter.py 既有事实）
│   └── protocol.ts
└── omb/               OpenMausBot v0.1.117 vendor（Apache-2.0，保留 LICENSE/NOTICE）
    ├── src/            OMB 原组件层（580 组件，未裁剪，留 M1/M2 取件）
    │   └── xlb/        ★ 小雷 M0：main.tsx / XlbShell.tsx / XlbMarkdown / xlb-api
    ├── shared/         OMB 协议薄层（types only）
    ├── public/         静态资源（图标/manifest）
    ├── index.html      OMB 原入口（留作 sanity，不强求可运行——其数据层连 OMB server）
    ├── index-xlb.html  ★ 小雷 M0 入口（vite 双入口 build 之一）
    ├── vite.config.ts  vendor 版（/api 代理 → 127.0.0.1:8000）
    └── node_modules    → 软链 /Users/Admin/Desktop/OpenMausBot/node_modules（仅本机开发用，不入库）
```

## 用法（M0）

```bash
# 1. 起小雷后端（8000 代理 + 8001 核心，任一环境）
cd <小雷版agent 根>
python main.py &                      # 8001
python api/web_server.py &           # 8000（可选，前端也可直连 8001）

# 2. 起页面
cd ui/omb
../node_modules/.bin/vite            # 或 node_modules/.bin/vite（本机软链）
# 浏览器开 http://127.0.0.1:5199/index-xlb.html
# 后端不在 8000：XLB_API_TARGET=http://127.0.0.1:8001 pnpm dev

# 构建
node_modules/.bin/tsc -b && node_modules/.bin/vite build   # 双入口 → dist/
node_modules/.bin/vitest run                                  # 小雷侧测试
```

> vendor 的 node_modules 是**软链**到桌面 OpenMausBot 那份（离线可用）。正式开发用
> `pnpm install` 换真实依赖并删软链（.gitignore 已忽略 node_modules/）。

## 阶段对照（设计稿 §5）

- **M0（当前）**：侧栏会话列表 + 线程 + 消息流 + 输入区；数据 = session_adapter REST + SSE；
  皮肤/暗色/中文（zh 优先）；`XlbShell` 只用 OMB 视觉层，不挂 OMB store。
- **M1**：接 OMB `ApprovalCard`/`AskCard`（后端 approve 现是占位，需真接工具确认）；
  `ActivityPanel` 接子代理 mailbox；`provider.health` 事件；接 `ChatMarkdown`（shiki/mermaid）。
- **M2**：Electron main + 服务生命周期 + tray + electron-builder 三平台（`electron-builder.yml` 已随 vendor 保留）。

## 合规

OpenMausBot 源码为 Apache-2.0（`ui/omb/LICENSE` + `NOTICE`），已随 vendor 保留；
后续分发页面二进制时需一并携带这两份文件。
