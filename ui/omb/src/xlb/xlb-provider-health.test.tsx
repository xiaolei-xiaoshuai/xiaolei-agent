import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ProviderHealthChip } from "./ProviderHealthChip";
import type { XlbProviderHealth } from "./xlb-api";

/**
 * ProviderHealthChip (M1.7 健康灯) 静态渲染守卫：
 * 绿 = 窗口内有成功；黄 = 有调用零成功；灰 = 无数据；tooltip 带各 provider 明细。
 */
const ok: XlbProviderHealth = {
  providers: [
    { provider: "agnes-3.0-flash", success_3min: 7, rpm_eff: 4, inflight: 2, queue_depth: 0 },
  ],
  inflight: 2,
  ts: 1730000000,
};

describe("ProviderHealthChip", () => {
  it("有成功 → 绿灯 + provider 数 + tooltip 明细", () => {
    const html = renderToStaticMarkup(createElement(ProviderHealthChip, { data: ok }));
    expect(html).toContain("agnes-3.0-flash");
    expect(html).toContain("LLM ×1");
    expect(html).toContain("成功 7"); // tooltip 明细
    expect(html).toContain("var(--color-success)");
  });

  it("有调用但零成功 → 黄灯", () => {
    const bad: XlbProviderHealth = {
      providers: [{ provider: "agnes-3.0-flash", success_3min: 0, rpm_eff: 5, inflight: 0, queue_depth: 0 }],
      inflight: 0,
      ts: 1,
    };
    const html = renderToStaticMarkup(createElement(ProviderHealthChip, { data: bad }));
    expect(html).toContain("var(--color-warning)");
  });

  it("null / 空 providers → 灰「无数据」", () => {
    expect(renderToStaticMarkup(createElement(ProviderHealthChip, { data: null }))).toContain("无数据");
    const empty: XlbProviderHealth = { providers: [], inflight: 0, ts: 1 };
    expect(renderToStaticMarkup(createElement(ProviderHealthChip, { data: empty }))).toContain("无数据");
  });
});
