// ui/omb/src/xlb/XlbShell.busyReconcile.test.ts
/**
 * SSE 静默断连兜底的纯判定守卫（任务#2 附带缺陷修复, 2026-10-25 实测）：
 * 8801 网关把 /events 长连接静默掐掉后 EventSource 可能一直不重连 →
 * done/tool 事件全丢 → busy 永不清（UI 卡「运行中」）。修法 = busy 期间
 * 静默 ≥10s 就 getSession 对账。这里锁判定函数语义（轮询时序本身在组件里,
 * 静态渲染测不到, 判定抽成纯函数即可单测）。
 */
import { describe, expect, it } from "vitest";
import { BUSY_RECONCILE_SILENCE_MS, busyReconcileDue } from "./XlbShell";

describe("busyReconcileDue", () => {
  it("默认静默阈值 10s", () => {
    expect(BUSY_RECONCILE_SILENCE_MS).toBe(10_000);
    expect(busyReconcileDue(100_000, 89_999)).toBe(true);
    expect(busyReconcileDue(100_000, 90_001)).toBe(false);
  });

  it("恰好等于阈值 = 到点（>=, 轮询 tick 抖动 1ms 不致漏）", () => {
    expect(busyReconcileDue(100_000, 90_000)).toBe(true);
  });

  it("时钟回拨（now < lastEventAt）不当作静默", () => {
    expect(busyReconcileDue(1_000, 2_000)).toBe(false);
  });

  it("自定义阈值", () => {
    expect(busyReconcileDue(5_000, 1_000, 4_000)).toBe(true);
    expect(busyReconcileDue(5_000, 1_000, 4_001)).toBe(false);
  });
});
