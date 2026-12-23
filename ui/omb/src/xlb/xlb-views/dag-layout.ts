// ui/omb/src/xlb/xlb-views/dag-layout.ts
/**
 * DAG 画布纯几何（任务#3 图化, 2026-10-25；参考 OMB team-canvas / team-canvas-computers：
 * fitTeams 内容盒居中缩放 + zoomAt 点锚缩放 + polylinePath 连线，节点卡保持 DOM、
 * 连线走全屏 SVG overflow-visible，不引 reactflow）。
 * 全部纯函数，守卫直测；DagView 组件只消费坐标，不自算几何。
 */

export interface Pt {
  x: number;
  y: number;
}
export interface View extends Pt {
  scale: number;
}

/** 节点卡宽度（与 OMB CARD_WIDTH 236 同档，内容 1-2 行摘要放得下） */
export const DAG_NODE_W = 236;
/** 节点卡固定高（id+徽章 / 依赖行 / 摘要截断 / 详情按钮 全含，140 留余量） */
export const DAG_NODE_H = 140;
/** 相邻拓扑层的水平间距（留出走线空间） */
export const DAG_COL_GAP = 96;
/** 同层相邻节点垂直间距 */
export const DAG_ROW_GAP = 14;
/** 世界四周外边距 */
export const DAG_MARGIN = 16;
/** 层标签行高（列头「⌘ 起点」/「↳ 第 N 层」占位，世界顶部预留） */
export const DAG_LABEL_H = 26;

export interface DagGeometry {
  /** 每层每个节点的左上角坐标（与该层任务数组同序） */
  levels: Pt[][];
  worldW: number;
  worldH: number;
}

/**
 * 拓扑层 → 二维坐标：层 = x 方向列，层内序号 = y 方向行；
 * 每层相对最高层**垂直居中**（单节点层不顶天立地）；世界尺寸 = 包围盒 + 边距。
 * levels[i] 为空数组合法（中间层无任务），只占列不占节点。
 */
export function layoutLevels(levels: unknown[][]): DagGeometry {
  const nCols = Math.max(1, levels.length);
  const maxRows = Math.max(0, ...levels.map((l) => l.length));
  const rowsBlockH = maxRows > 0 ? maxRows * (DAG_NODE_H + DAG_ROW_GAP) - DAG_ROW_GAP : 0;
  const worldW = DAG_MARGIN * 2 + nCols * DAG_NODE_W + (nCols - 1) * DAG_COL_GAP;
  const worldH = DAG_MARGIN + DAG_LABEL_H + rowsBlockH + DAG_MARGIN;

  const out: Pt[][] = [];
  for (let li = 0; li < nCols; li++) {
    const rows = levels[li]?.length ?? 0;
    const blockH = rows > 0 ? rows * (DAG_NODE_H + DAG_ROW_GAP) - DAG_ROW_GAP : 0;
    const top = DAG_MARGIN + DAG_LABEL_H + Math.max(0, (rowsBlockH - blockH) / 2);
    out.push(
      (levels[li] ?? []).map((_, ri) => ({
        x: DAG_MARGIN + li * (DAG_NODE_W + DAG_COL_GAP),
        y: top + ri * (DAG_NODE_H + DAG_ROW_GAP),
      })),
    );
  }
  return { levels: out, worldW, worldH };
}

/** 依赖边路径：from 右缘中点 → to 左缘中点，水平 S 型贝塞尔（控制点取两锚点 x 中点）。 */
export function edgePath(from: Pt, to: Pt): string {
  const x1 = from.x + DAG_NODE_W;
  const y1 = from.y + DAG_NODE_H / 2;
  const x2 = to.x;
  const y2 = to.y + DAG_NODE_H / 2;
  const mx = (x1 + x2) / 2;
  return `M${x1} ${y1} C${mx} ${y1} ${mx} ${y2} ${x2} ${y2}`;
}

/**
 * 内容盒适配视口（参考 OMB fitTeams：scale ∈ [0.35, 1]，居中放置；
 * 内容比视口小也居中——x/y 允许正偏移，不留左上死角）。
 * 任一尺寸非法（0/负）→ 恒等视图，不崩。
 */
export function fitView(contentW: number, contentH: number, viewW: number, viewH: number): View {
  if (!(contentW > 0) || !(contentH > 0) || !(viewW > 0) || !(viewH > 0)) {
    return { x: 0, y: 0, scale: 1 };
  }
  const scale = Math.max(0.35, Math.min(1, (viewW - 24) / contentW, (viewH - 24) / contentH));
  return {
    x: (viewW - contentW * scale) / 2,
    y: (viewH - contentH * scale) / 2,
    scale,
  };
}

/** 点锚缩放（参考 OMB zoomAt）：缩放后 point 对应的世界坐标不动。scale 夹到 [min, max]。 */
export function zoomAt(view: View, nextScale: number, point: Pt, minScale = 0.2, maxScale = 2.5): View {
  const scale = Math.max(minScale, Math.min(maxScale, nextScale));
  if (scale === view.scale) return view;
  const ratio = scale / view.scale;
  return {
    x: point.x - (point.x - view.x) * ratio,
    y: point.y - (point.y - view.y) * ratio,
    scale,
  };
}
