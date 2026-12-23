/**
 * vendor 版 vite 配置（源：OpenMausBot v0.1.117，Apache-2.0）
 * 相对原版只改三处：
 *   1. 去掉对已裁掉的 server/testing/* 的依赖（测试序列器/超时器）
 *   2. dev/preview 的 /api 代理指向小雷版后端（8000 代理 → 8001 核心）
 *   3. build 双入口：index.html（OMB 原 App，留作 sanity）+ index-xlb.html（小雷 M0）
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// The About dialog's version, inlined at build time: the preload bridge is
// absent in dev.
const { version } = JSON.parse(
  readFileSync(fileURLToPath(new URL("./package.json", import.meta.url)), "utf8"),
) as { version: string };

const XLB_API_TARGET = process.env.XLB_API_TARGET || "http://127.0.0.1:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  define: {
    __APP_VERSION__: JSON.stringify(version),
  },
  test: {
    environment: "happy-dom",
    // M0 只跑小雷侧的测试；OMB 原组件测试套（依赖其 server）留 M1 再谈
    include: ["src/xlb/**/*.test.{ts,tsx}", "shared/**/*.test.ts"],
    // 该测试扫描 OMB 的 server/ 目录（vendor 已裁掉），与 XLB 数据层无关
    exclude: ["shared/failed-turn.test.ts", "**/node_modules/**"],
    testTimeout: 20_000,
    hookTimeout: 30_000,
  },
  resolve: {
    alias: {
      "@": fileURLToPath(new URL("./src", import.meta.url)),
    },
  },
  server: {
    host: "127.0.0.1",
    port: Number(process.env.OMB_UI_PORT) || 5199,
    watch: {
      ignored: ["**/release/**", "**/build/**", "**/dist/**", "**/electron/resources/**"],
    },
    proxy: {
      "/api": { target: XLB_API_TARGET, ws: false },
    },
  },
  preview: {
    host: "127.0.0.1",
    port: Number(process.env.OMB_UI_PORT) || 5199,
    proxy: {
      "/api": { target: XLB_API_TARGET, ws: false },
    },
  },
  build: {
    rollupOptions: {
      input: {
        index: fileURLToPath(new URL("./index.html", import.meta.url)),
        xlb: fileURLToPath(new URL("./index-xlb.html", import.meta.url)),
      },
    },
  },
});
