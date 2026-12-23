// ui/omb/src/xlb/xlb-views/dag-layout.test.ts
/**
 * DAG 画布纯几何守卫（任务#3, 2026-10-25）：
 * layoutLevels 列间距/垂直居中/世界尺寸；edgePath 端点=节点缘中点、
 * 同高时退化成水平直线；fitView 缩放区间与居中、非法尺寸恒等；
 * zoomAt 点锚不动 + scale 夹逼。全纯函数，无 DOM。
 */
import { describe, expect, it } from "vitest";
import {
  DAG_COL_GAP,
  DAG_LABEL_H,
  DAG_MARGIN,
  DAG_NODE_H,
  DAG_NODE_W,
  DAG_ROW_GAP,
  edgePath,
  fitView,
  layoutLevels,
  zoomAt,
} from "./dag-layout";

const CENTER_OFF = (DAG_NODE_H + DAG_ROW_GAP) / 2; // 1 行块相对 2 行块的居中偏移

describe("layoutLevels", () => {
  it("三层 1/2/1 节点 → 列 x 按列间距排布, 每层相对最高层垂直居中", () => {
    const g = layoutLevels([[{ id: "a" }], [{ id: "b" }, { id: "c" }], [{ id: "d" }]]);
    const [l0, l1, l2] = g.levels;
    const baseTop = DAG_MARGIN + DAG_LABEL_H;
    expect(l0[0].x).toBe(DAG_MARGIN);
    expect(l1[0].x).toBe(DAG_MARGIN + DAG_NODE_W + DAG_COL_GAP);
    expect(l2[0].x).toBe(DAG_MARGIN + 2 * (DAG_NODE_W + DAG_COL_GAP));
    // 最高层（2 行）贴基准顶
    expect(l1[0].y).toBe(baseTop);
    expect(l1[1].y).toBe(baseTop + DAG_NODE_H + DAG_ROW_GAP);
    // 单行层垂直居中
    expect(l0[0].y).toBe(baseTop + CENTER_OFF);
    expect(l2[0].y).toBe(baseTop + CENTER_OFF);
  });

  it("世界尺寸 = 包围盒 + 边距（1 列 1 行 / 3 列含空列）", () => {
    const g1 = layoutLevels([[{ id: "solo" }]]);
    expect(g1.worldW).toBe(DAG_MARGIN * 2 + DAG_NODE_W);
    expect(g1.worldH).toBe(DAG_MARGIN * 2 + DAG_LABEL_H + DAG_NODE_H);

    const g3 = layoutLevels([[{ id: "a" }], [], [{ id: "b" }]]);
    expect(g3.levels[1]).toEqual([]);
    expect(g3.levels[2][0].x).toBe(DAG_MARGIN + 2 * (DAG_NODE_W + DAG_COL_GAP));
    expect(g3.worldW).toBe(DAG_MARGIN * 2 + 3 * DAG_NODE_W + 2 * DAG_COL_GAP);
  });

  it("空 levels → 单列, 尺寸不崩", () => {
    const g = layoutLevels([]);
    expect(g.levels).toHaveLength(1);
    expect(g.levels[0]).toEqual([]);
    expect(g.worldW).toBe(DAG_MARGIN * 2 + DAG_NODE_W);
    expect(g.worldH).toBe(DAG_MARGIN * 2 + DAG_LABEL_H);
  });
});

describe("edgePath", () => {
  it("端点 = from 右缘中点 / to 左缘中点（y 取节点竖直中心）", () => {
    // 输出 token 布局: "M336 120 C318 120 318 150 300 150"（M/C 与首坐标连写, 共 8 token）
    const p = edgePath({ x: 100, y: 50 }, { x: 300, y: 80 });
    const t = p.trim().split(/\s+/);
    expect(t[0]).toBe(`M${100 + DAG_NODE_W}`); // M + from 右缘
    expect(t[1]).toBe(String(50 + DAG_NODE_H / 2)); // from 竖直中心
    expect(t[2]).toBe(`C${(100 + DAG_NODE_W + 300) / 2}`); // C + 控制点 x=中点
    expect(t[3]).toBe(t[1]); // c1y = y1（出射水平）
    expect(t[4]).toBe(t[2].slice(1)); // c2x 与 c1x 同为 mx
    expect(t[6]).toBe("300"); // to 左缘
    expect(t[7]).toBe(String(80 + DAG_NODE_H / 2)); // to 竖直中心
  });

  it("两节点同高 → 所有 y 分量相等, 曲线退化为水平直线", () => {
    const p = edgePath({ x: 0, y: 20 }, { x: 400, y: 20 });
    const t = p.trim().split(/\s+/);
    const ys = [t[1], t[3], t[5], t[7]]; // y1, c1y, c2y, y2
    expect(new Set(ys).size).toBe(1);
    expect(ys[0]).toBe(String(20 + DAG_NODE_H / 2));
  });
});

describe("fitView", () => {
  it("内容大于视口 → 缩到 [0.35,1] 内并居中", () => {
    const v = fitView(1000, 800, 500, 400);
    expect(v.scale).toBeLessThanOrEqual(1);
    expect(v.scale).toBeGreaterThanOrEqual(0.35);
    expect(v.x).toBeCloseTo((500 - 1000 * v.scale) / 2);
    expect(v.y).toBeCloseTo((400 - 800 * v.scale) / 2);
  });

  it("内容小于视口 → scale=1 居中（偏移可为正）", () => {
    const v = fitView(200, 100, 800, 500);
    expect(v.scale).toBe(1);
    expect(v.x).toBe(300);
    expect(v.y).toBe(200);
  });

  it("缩放比撞 0.35 下限（内容超大视口超小）", () => {
    expect(fitView(100_000, 100_000, 100, 100).scale).toBe(0.35);
  });

  it("非法尺寸 → 恒等视图不崩", () => {
    expect(fitView(0, 100, 500, 400)).toEqual({ x: 0, y: 0, scale: 1 });
    expect(fitView(100, 100, -1, 400)).toEqual({ x: 0, y: 0, scale: 1 });
  });
});

describe("zoomAt", () => {
  it("点锚缩放：锚点对应的世界坐标不动", () => {
    const v0 = { x: 50, y: 60, scale: 1 };
    const anchor = { x: 200, y: 120 };
    const v1 = zoomAt(v0, 2, anchor);
    expect(v1.scale).toBe(2);
    const wx = (anchor.x - v0.x) / v0.scale;
    const wy = (anchor.y - v0.y) / v0.scale;
    expect((anchor.x - v1.x) / v1.scale).toBeCloseTo(wx);
    expect((anchor.y - v1.y) / v1.scale).toBeCloseTo(wy);
  });

  it("越界 scale 夹到 [0.2, 2.5]；不变时返回原对象", () => {
    const v0 = { x: 0, y: 0, scale: 1 };
    expect(zoomAt(v0, 99, { x: 0, y: 0 }).scale).toBe(2.5);
    expect(zoomAt(v0, 0.01, { x: 0, y: 0 }).scale).toBe(0.2);
    expect(zoomAt(v0, 1, { x: 0, y: 0 })).toBe(v0);
  });
});
