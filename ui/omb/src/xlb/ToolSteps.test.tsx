// ui/omb/src/xlb/ToolSteps.test.tsx
/**
 * 任务#2 运行步骤条：纯函数（toolStepLabel / normalizeToolStep / upsertToolSteps）
 * + 静态渲染守卫（步骤条结构 + 账本回放 caption + 空表不渲染）。
 * 形状兼容两种线形: 轻引擎 {id, name, args_digest?, output_digest?} 与
 * 协议形 XlbSseEventFuture.tool {tool, args_digest, ok}。
 */
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi, afterEach } from "vitest";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { resolve } from "node:path";
import type { XlbToolStep } from "./xlb-api";
import { fmtMs, LiveElapsed, ToolSteps, normalizeToolStep, toolStepLabel, upsertToolSteps } from "./ToolSteps";

function tsxSrc(): string {
  // happy-dom 环境下 import.meta.url 可能非 file scheme → cwd 兜底（vitest 从 ui/omb 根起）
  let p: string;
  try {
    p = fileURLToPath(new URL("./ToolSteps.tsx", import.meta.url));
  } catch {
    p = resolve(process.cwd(), "src/xlb/ToolSteps.tsx");
  }
  return readFileSync(p, "utf8");
}

describe("toolStepLabel", () => {
  it("小雷内置工具名人话映射", () => {
    expect(toolStepLabel("read_file")).toBe("读取文件");
    expect(toolStepLabel("execute_shell")).toBe("运行命令");
    expect(toolStepLabel("write_file")).toBe("写入文件");
    expect(toolStepLabel("orchestrate")).toBe("多代理编排");
  });

  it("mcp 前缀剥离 + 未知名回退", () => {
    expect(toolStepLabel("mcp__github__read_file")).toBe("读取文件");
    expect(toolStepLabel("some_unknown_tool")).toBe("调用 some_unknown_tool");
  });
});

describe("fmtMs（2026-10-26 耗时增强）", () => {
  it("分级：<1s→ms、<60s→一位小数秒、否则 m s", () => {
    expect(fmtMs(430)).toBe("430ms");
    expect(fmtMs(999)).toBe("999ms");
    expect(fmtMs(1250)).toBe("1.3s");
    expect(fmtMs(35_000)).toBe("35s");
    expect(fmtMs(125_000)).toBe("2m 5s");
  });
  it('缺失 / 非法 → undefined（UI 侧显 "—"）', () => {
    expect(fmtMs(undefined)).toBeUndefined();
    expect(fmtMs(-5)).toBeUndefined();
    expect(fmtMs(Number.NaN)).toBeUndefined();
  });
});

describe("normalizeToolStep", () => {
  it("轻引擎 tool_call（无 output_digest）→ 进行中步骤", () => {
    const u = normalizeToolStep({ type: "tool", id: "c1", name: "read_file", args_digest: "path=a/b" });
    expect(u).not.toBeNull();
    expect(u!.key).toBe("c1");
    expect(u!.step.tool).toBe("read_file");
    expect(u!.step.ok).toBeUndefined();
  });

  it("轻引擎 tool_result（同 id 带 output_digest）→ 完成", () => {
    const u = normalizeToolStep({ type: "tool", id: "c1", name: "read_file", output_digest: "文件内容…" });
    expect(u!.step.ok).toBe(true);
    expect(u!.step.output_digest).toBe("文件内容…");
  });

  it("协议形 {tool, args_digest, ok} 原样透传", () => {
    const u = normalizeToolStep({ type: "tool", tool: "bash", args_digest: "ls", ok: true });
    expect(u!.step.tool).toBe("bash");
    expect(u!.step.ok).toBe(true);
  });

  it("非工具事件 / 无名字段 → null", () => {
    expect(normalizeToolStep({ type: "token", text: "x" })).toBeNull();
    expect(normalizeToolStep({ type: "tool", id: "c9" })).toBeNull();
    expect(normalizeToolStep(null)).toBeNull();
  });

  it("2026-10-26 耗时键透传：started_ts/duration_ms 原样进步, 非 number 不带上", () => {
    const u = normalizeToolStep({
      type: "tool",
      id: "c1",
      name: "read_file",
      output_digest: "d",
      started_ts: 1761484800.123,
      duration_ms: 430,
    });
    expect(u!.step.started_ts).toBe(1761484800.123);
    expect(u!.step.duration_ms).toBe(430);
    const bad = normalizeToolStep({ type: "tool", name: "bash", started_ts: "x", duration_ms: null });
    expect(bad!.step.started_ts).toBeUndefined();
    expect(bad!.step.duration_ms).toBeUndefined();
  });
});

describe("upsertToolSteps", () => {
  it("同 key 的完成事件更新原步骤, 不追加第二条", () => {
    let cur: XlbToolStep[] = [];
    cur = upsertToolSteps(cur, normalizeToolStep({ type: "tool", id: "c1", name: "read_file", args_digest: "p=1" })!);
    cur = upsertToolSteps(cur, normalizeToolStep({ type: "tool", id: "c1", name: "read_file", output_digest: "done" })!);
    expect(cur).toHaveLength(1);
    expect(cur[0].ok).toBe(true);
    expect(cur[0].output_digest).toBe("done");
    expect(cur[0].args_digest).toBe("p=1");
  });

  it("不同 key / 无 key 依次追加", () => {
    let cur: XlbToolStep[] = [];
    cur = upsertToolSteps(cur, normalizeToolStep({ type: "tool", id: "a", name: "search_files" })!);
    cur = upsertToolSteps(cur, normalizeToolStep({ type: "tool", id: "b", name: "execute_shell" })!);
    cur = upsertToolSteps(cur, normalizeToolStep({ type: "tool", tool: "bash", args_digest: "ls", ok: true })!);
    expect(cur.map((s) => s.tool)).toEqual(["search_files", "execute_shell", "bash"]);
  });

  it("超长回合封顶 200 条", () => {
    let cur: XlbToolStep[] = [];
    for (let i = 0; i < 250; i++) {
      cur = upsertToolSteps(cur, { step: { tool: `t${i}`, ok: true }, key: `k${i}` });
    }
    expect(cur).toHaveLength(200);
    expect(cur[0].tool).toBe("t50");
  });
});

describe("ToolSteps 静态渲染", () => {
  it("账本回放 caption + 工具计数 + 人话标签（2026-10-27 loop 批 2 迁移: OMB header 标题/副标题拆行, 旧「运行步骤 · N 次工具调用」单串不再连写）", () => {
    const steps: XlbToolStep[] = [
      { tool: "read_file", ok: true, args_digest: "path=a", output_digest: "内容" },
      { tool: "execute_shell", ok: false, args_digest: "pytest -x", output_digest: "FAILED" },
      { tool: "write_file" },
    ];
    const html = renderToStaticMarkup(createElement(ToolSteps, { steps, source: "ledger" }));
    expect(html).toContain("运行步骤（账本回放）");
    expect(html).toContain("3 次工具调用");
    expect(html).toContain("1 失败");
    expect(html).toContain("读取文件");
    expect(html).toContain("运行命令");
  });

  it("live 来源 caption 无回放字样（同上迁移: 标题 + 计数两串分断）", () => {
    const html = renderToStaticMarkup(
      createElement(ToolSteps, { steps: [{ tool: "task", ok: true }], source: "live" }),
    );
    expect(html).toContain("运行步骤");
    expect(html).toContain("1 次工具调用");
    expect(html).not.toContain("账本回放");
  });

  it("空步骤 → 渲染 null（不占位）", () => {
    const html = renderToStaticMarkup(createElement(ToolSteps, { steps: [], source: "live" }));
    expect(html).toBe("");
  });

  it("玻璃卡皮 OMB 化（2026-10-27 loop 批 2: OMB VerifyCard L41-44 皮 + 状态图标 + pre 详情块 + >6 步默认收起）", () => {
    const s = tsxSrc();
    // 容器皮 = OMB VerifyCard L43（raised 玻璃卡）
    expect(s).toContain("rounded-2xl border border-hairline/40 bg-raised/95 shadow-lg backdrop-blur-sm");
    // OMB 状态图标（完成 CheckCircle2 success / 失败 XCircle danger / 在飞 Loader2 spin）
    expect(s).toContain("<ListChecks size={14}");
    expect(s).toContain("CheckCircle2");
    expect(s).toContain("XCircle");
    // OMB 详情 pre 块皮（VerifyCard L41/45: rounded-lg bg-inset p-2.5 font-mono text-xs）
    expect(s).toContain("rounded-lg bg-inset p-2.5 font-mono text-xs whitespace-pre-wrap break-words text-ink");
    // 超过 6 步默认收起（OMB VerifyCard L36 defaultCollapsed）
    expect(s).toContain("steps.length > 6");
  });

  it("在飞步走 OMB Loader2 spin 指示（2026-10-27 loop 批 2 迁移: animate-status-pulse 圆点 → OMB VerifyCard running 皮 animate-spin; 不再引用旧 xlb-step-pulse）", () => {
    const html = renderToStaticMarkup(
      createElement(ToolSteps, { steps: [{ tool: "execute_shell" }], source: "live" }),
    );
    expect(html).toContain("animate-spin");
    expect(html).not.toContain("xlb-step-pulse");
  });

  it("批 3 OMB run box: chevron + X 双钮常显（旧 >6 步才出钮；3 步起也带「关闭运行步骤」钮, 初值展开态显「收起步骤」）", () => {
    const html = renderToStaticMarkup(
      createElement(ToolSteps, { steps: [{ tool: "read_file", ok: true }], source: "live" }),
    );
    expect(html).toContain('aria-label="收起步骤"');
    expect(html).toContain('aria-label="关闭运行步骤"');
    // 7 步（>6）→ OMB defaultCollapsed 初值收起态（「展开步骤」）
    const many = renderToStaticMarkup(
      createElement(ToolSteps, {
        steps: Array.from({ length: 7 }, (_, i) => ({ tool: `t${i}`, ok: true })),
        source: "live",
      }),
    );
    expect(many).toContain('aria-label="展开步骤"');
    expect(many).not.toContain("展开详情"); // 收起态无步骤行
  });

  let root: Root;
  let container: HTMLElement;
  afterEach(() => {
    if (root) act(() => root.unmount());
    if (container) container.remove();
  });

  it("批 3: X 按钮摘卡（dismissed 本地态; steps 清空组件卸载即重置初值）", () => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root.render(createElement(ToolSteps, { steps: [{ tool: "read_file", ok: true }], source: "live" }));
    });
    expect(container.querySelector('[data-testid="tool-steps"]')).toBeTruthy();
    act(() => {
      (container.querySelector('button[aria-label="关闭运行步骤"]') as HTMLElement).click();
    });
    expect(container.querySelector('[data-testid="tool-steps"]')).toBeNull();
  });

  it("展开详情根节点走 OMB .step-open 手风琴（源码守卫: class + grid 单孩子包裹）", () => {
    const s = tsxSrc();
    expect(s).toContain('className="step-open"');
    // .step-open 契约: display:grid + 直接孩子 min-height:0（styles.css L1394），
    // 所以详情内容必须包在单个 div 里, 展开时整块 0fr→1fr 收放。
    expect(s).toMatch(/className="step-open">\s*<div/);
    expect(s).not.toContain("xlb-step-pulse");
  });
});

describe("ToolSteps 耗时显示（2026-10-26 增强）", () => {
  it("完成步：有 duration_ms 显分级值（430→430ms, 35000→35s）, 缺失显 —", () => {
    const steps: XlbToolStep[] = [
      { tool: "read_file", ok: true, duration_ms: 430 },
      { tool: "execute_shell", ok: true, duration_ms: 35_000 },
      { tool: "write_file", ok: true },
    ];
    const html = renderToStaticMarkup(createElement(ToolSteps, { steps, source: "live" }));
    const durs = [...html.matchAll(/data-testid="step-duration"[^>]*>([^<]*)</g)].map((m) => m[1]);
    expect(durs).toEqual(["430ms", "35s", "—"]);
  });

  it("在飞步：有 started_ts 出秒表槽 live-elapsed, 无 started_ts（旧数据）回静态 …", () => {
    const steps: XlbToolStep[] = [
      { tool: "execute_shell", started_ts: 1761484800 },
      { tool: "read_file" },
    ];
    const html = renderToStaticMarkup(createElement(ToolSteps, { steps, source: "live" }));
    expect(html).toContain('data-testid="live-elapsed"');
    expect(html).toMatch(/…/); // 第二个在飞步无 started_ts → 静态占位仍在
  });
});

describe("LiveElapsed 秒表（在飞步 1s tick, fake timers）", () => {
  let root: Root;
  let container: HTMLElement;
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
  });

  it("started_ts 起本地 1s 秒表：0ms 起走, 推进 3s 出 3.0s", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-10-26T00:00:00Z"));
    const since = Date.now() / 1000;
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root.render(createElement(LiveElapsed, { since }));
    });
    expect(container.querySelector("[data-testid=live-elapsed]")?.textContent).toBe("0ms");
    act(() => {
      vi.advanceTimersByTime(3_000);
    });
    expect(container.querySelector("[data-testid=live-elapsed]")?.textContent).toBe("3.0s");
  });
});
