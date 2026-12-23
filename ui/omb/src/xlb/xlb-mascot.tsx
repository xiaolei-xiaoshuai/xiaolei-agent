/**
 * xlb-mascot — OMB mascot Maus 轻全运动版（2026-10-26 移植）。
 *
 * 单源 = OMB 镜像的纯数据资产（不改 OMB 原件）：
 *   shared/mascot-bodies.ts        身体轮廓 SVG + 面部 anchor/fit（10 造型）
 *   components/cursor-face-data.ts 表情 25×双眼×48 点 / 嘴型 / 注视 / 面部几何
 * 状态参数值快照自 OMB 头像渲染器（POOLS / EXPR_CADENCE / BLINK / MOTION @2026-10-26）：
 *   idle    慢呼吸 + 偶发眨眼 + 偶尔换表情
 *   working 快节奏 bob + squash + 快换表情（LLM busy 时"在打字"）
 *   happy   高弹跳 + 压扁回弹（刚完成任务）
 * 未移植：CursorAvatar 1441 行 canvas 特效（confetti/trails/glyphs/spin 旋转/透视）与
 * lib/mascot 的 OMB store 状态机 —— 砍掉后是纯 SVG + 单 rAF 引擎（眼睛/嘴/身体），
 * 注视/眨眼/表情 morph 保留 OMB 手感（spring f=7、blink 320ms、lookAround 系数）。
 * 渐变 = OMB DEFAULT_GRADIENT（Maus 品牌绿），不随皮肤变（角色自带配色, OMB 主 UI 同款）。
 *
 * reduced-motion 双保险（壳内惯例）: prefers-reduced-motion media +
 * :root[data-reduced-motion="true"] 属性 —— 命中时停 rAF, 画一张静止脸（当前表情不闭眼）。
 */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { MASCOT_BODIES, type MascotBodyId } from "../../shared/mascot-bodies";
import {
  EXPRESSIONS,
  GAZE,
  GAZE_TRAVEL,
  MOUTHS,
  MOUTH_STROKE,
  mouthFrame,
  type Ring,
} from "../components/cursor-face-data";

export type XlbMausMode = "idle" | "working" | "happy";

/** OMB 值快照（CursorAvatar POOLS/EXPR_CADENCE/BLINK/MOTION, 三态各取所需行） */
const MODES: Record<
  XlbMausMode,
  {
    pools: number[];
    cadence: [number, number];
    blink: [number, number];
    /** lookAround 系数: 眼睛朝 GAZE 目标走动的幅度（working 聚焦, happy 活泼） */
    look: number;
    motion: { bob?: [number, number]; squash?: number; pulse?: [number, number] };
  }
> = {
  idle: {
    pools: [6, 0, 8],
    cadence: [9000, 16000],
    blink: [6000, 14000],
    look: 0.35,
    motion: { pulse: [0.014, 3600] },
  },
  working: {
    pools: [10, 7, 16, 11],
    cadence: [1800, 3200],
    blink: [2800, 5500],
    look: 0.15,
    motion: { bob: [2.5, 900], squash: 0.22 },
  },
  happy: {
    pools: [19, 2, 11, 17],
    cadence: [2500, 4500],
    blink: [2500, 5000],
    look: 0.5,
    motion: { bob: [5, 820], squash: 0.28 },
  },
};

/** OMB DEFAULT_GRADIENT（CursorAvatar L44, Maus 品牌绿三段） */
const GRADIENT: [string, string, string] = ["#9FE6B5", "#3FAE6E", "#1C7A4C"];
export const VIEW_BOX = "-15 -15 258.541 258.541";
const FACE_CENTRE: [number, number] = [120, 122.5]; // 同 cursor-face-data FACE_CENTRE
const SPRING_F = 7; // OMB 默认 spring

const clamp = (v: number, lo: number, hi: number): number => Math.max(lo, Math.min(hi, v));

/** Ring → SVG path d（同 OMB toPath） */
function toPath(ring: Ring): string {
  return "M" + ring.map((p) => p[0].toFixed(2) + " " + p[1].toFixed(2)).join("L") + "Z";
}

const ringCentre = (ring: Ring): [number, number] => {
  let x = 0;
  let y = 0;
  for (const p of ring) {
    x += p[0];
    y += p[1];
  }
  return [x / ring.length, y / ring.length];
};

const cloneRings = (rings: Ring[]): Ring[] => rings.map((r) => r.map((p): [number, number] => [p[0], p[1]]));

/** 嘴型 spec 逐分量 lerp（同 OMB displayedMouth） */
function lerpMouth(a: number[], b: number[], t: number): number[] {
  return a.map((v, i) => v + ((b[i] ?? 0) - v) * t);
}

/** 双环逐点 lerp（当前显示形 = current + (target-current)*m） */
function lerpRings(a: Ring[], b: Ring[], t: number): Ring[] {
  return a.map((ring, r) =>
    ring.map((pt, j): [number, number] => [
      pt[0] + ((b[r]?.[j]?.[0] ?? pt[0]) - pt[0]) * t,
      pt[1] + ((b[r]?.[j]?.[1] ?? pt[1]) - pt[1]) * t,
    ]),
  );
}

/** 眨眼 Y 缩放（同 OMB blinkScale: 320ms, 42% 闭合 → 复原, 底 0.04） */
function blinkScale(blinkStart: number | null, now: number): number {
  if (blinkStart === null) return 1;
  const t = (now - blinkStart) / 320;
  if (t >= 1) return 1;
  return Math.max(t < 0.42 ? 1 - t / 0.42 : (t - 0.42) / 0.58, 0.04);
}

/** 身体运动（OMB bodyTransform 简化: 只留 bob/squash/pulse 三支, 无旋转, strength=1） */
function bodyTransform(
  motion: { bob?: [number, number]; squash?: number; pulse?: [number, number] },
  elapsedMs: number,
): string {
  const centre = 114.2705; // FACE_BOX/2
  const ground = 228.541; // FACE_BOX
  const wave = (period: number): number => Math.sin((elapsedMs / period) * Math.PI * 2);
  let dy = 0;
  let scale = 1;
  let sx = 1;
  let sy = 1;
  if (motion.bob) {
    const [amplitude, period] = motion.bob;
    const p = wave(period);
    dy -= amplitude * p;
    if (motion.squash) {
      const amount = motion.squash * Math.max(0, -p);
      sy = 1 - amount * 0.5;
      sx = 1 + amount * 0.5;
    }
  }
  if (motion.pulse) {
    const [fraction, period] = motion.pulse;
    scale *= 1 + fraction * wave(period);
  }
  const parts: string[] = [];
  if (dy) parts.push(`translate(0 ${dy.toFixed(2)})`);
  if (scale !== 1) {
    parts.push(`translate(${centre} ${centre}) scale(${scale.toFixed(4)}) translate(${-centre} ${-centre})`);
  }
  if (sx !== 1 || sy !== 1) {
    parts.push(`translate(${centre} ${ground}) scale(${sx.toFixed(4)} ${sy.toFixed(4)}) translate(${-centre} ${-ground})`);
  }
  return parts.join(" ");
}

const pickBounded = (lo: number, hi: number): number => lo + Math.random() * (hi - lo);

/** 嘴位（同 cursor-face-data mouthFrame 的下游消费: OMB mouthPath(frame, spec)） */
function mouthPathD(frame: { x: number; y: number; angle: number }, spec: number[]): string {
  const ca = Math.cos(frame.angle);
  const sa = Math.sin(frame.angle);
  const at = (lx: number, ly: number): [number, number] => [
    frame.x + lx * ca - ly * sa,
    frame.y + lx * sa + ly * ca,
  ];
  const a = at(-spec[0], 0);
  const c = at(0, spec[1]);
  const b = at(spec[0], 0);
  return `M${a[0].toFixed(2)} ${a[1].toFixed(2)} Q${c[0].toFixed(2)} ${c[1].toFixed(2)} ${b[0].toFixed(2)} ${b[1].toFixed(2)}`;
}

/** reduced-motion 双保险: 系统偏好 + 壳内 data-reduced-motion 属性（MutationObserver 跟切换） */
function useXlbReducedMotion(): boolean {
  const read = (): boolean => {
    const attr = document.documentElement.getAttribute("data-reduced-motion") === "true";
    const mq =
      typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    return attr || mq;
  };
  const [reduced, setReduced] = useState(read);
  useEffect(() => {
    const mq =
      typeof window.matchMedia === "function" ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
    const onChange = () => setReduced(read());
    mq?.addEventListener("change", onChange);
    const observer = typeof MutationObserver !== "undefined" ? new MutationObserver(() => setReduced(read())) : null;
    observer?.observe(document.documentElement, { attributes: true, attributeFilter: ["data-reduced-motion"] });
    return () => {
      mq?.removeEventListener("change", onChange);
      observer?.disconnect();
    };
  }, []);
  return reduced;
}

export interface XlbMausProps {
  /** idle 待机 / working LLM busy 打字态 / happy 刚完成 */
  mode?: XlbMausMode;
  /** 渲染边长（px） */
  size?: number;
  /** 身体造型（默认 cursor = OMB 默认 mascot） */
  body?: MascotBodyId;
  /** aria 标签（缺省则 aria-hidden 纯装饰） */
  label?: string;
  className?: string;
}

/** OMB mascot Maus（轻全运动版）: 纯 SVG + 单 rAF 引擎, 无 canvas / 无 OMB store 依赖 */
export function XlbMaus({ mode = "idle", size = 96, body = "cursor", label, className }: XlbMausProps) {
  const uid = useId().replace(/[:]/g, "x");
  const silhouette = MASCOT_BODIES[body];
  const bodySvg = useMemo(
    () => silhouette.body.replace(/\{\{GRADIENT\}\}/g, `url(#xlb-maus-${uid}-grad)`),
    [silhouette, uid],
  );
  const reduced = useXlbReducedMotion();

  const bodyRef = useRef<SVGGElement>(null);
  const eye0Ref = useRef<SVGPathElement>(null);
  const eye1Ref = useRef<SVGPathElement>(null);
  const mouthRef = useRef<SVGPathElement>(null);

  // 引擎状态全走 ref（每帧只写 SVG 属性, 不触发 React 渲染 —— 同 OMB 手法）
  const engine = useRef({
    morph: 1,
    velocity: 0,
    expression: 0,
    current: cloneRings(EXPRESSIONS[0]),
    target: cloneRings(EXPRESSIONS[0]),
    currentMouth: [...MOUTHS[0]],
    targetMouth: [...MOUTHS[0]],
    currentGaze: [...GAZE[0]],
    targetGaze: [...GAZE[0]],
    blinkStart: null as number | null,
    nextBlink: 0,
    nextExpr: 0,
    modeStart: 0,
    lastMode: mode as XlbMausMode,
    last: 0,
  });

  const selectExpression = (index: number) => {
    const e = engine.current;
    const i = ((index % EXPRESSIONS.length) + EXPRESSIONS.length) % EXPRESSIONS.length;
    if (i === e.expression && e.morph >= 1) return;
    // 定住当前显示形再换新目标（同 OMB: e.current = displayed(e)）
    e.current = lerpRings(e.current, e.target, clamp(e.morph, 0, 1));
    e.currentMouth = lerpMouth(e.currentMouth, e.targetMouth, clamp(e.morph, 0, 1));
    e.currentGaze = e.currentGaze.map((v, k) => v + ((e.targetGaze[k] ?? 0) - v) * clamp(e.morph, 0, 1));
    e.target = cloneRings(EXPRESSIONS[i]);
    e.targetMouth = [...MOUTHS[i]];
    e.targetGaze = [...GAZE[i]];
    e.expression = i;
    e.morph = 0;
    e.velocity = 0;
  };

  // mode 变化: 换状态表 + 立即切该态首表情 + 重置计时器
  useEffect(() => {
    const e = engine.current;
    e.lastMode = mode;
    e.modeStart = performance.now();
    selectExpression(MODES[mode].pools[0]);
    e.nextBlink = performance.now() + pickBounded(...MODES[mode].blink);
    e.nextExpr = performance.now() + pickBounded(...MODES[mode].cadence);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mode]);

  // 每帧渲染 / reduced-motion 静止渲染
  useEffect(() => {
    const e = engine.current;
    const eyeEls = [eye0Ref.current, eye1Ref.current];

    const draw = (now: number) => {
      const spec = MODES[e.lastMode];
      const m = clamp(e.morph, 0, 1);
      const blink = blinkScale(e.blinkStart, now);
      const eyes = lerpRings(e.current, e.target, m);
      const mouth = lerpMouth(e.currentMouth, e.targetMouth, m);
      const gaze = e.currentGaze.map((v, i) => v + ((e.targetGaze[i] ?? 0) - v) * m);
      const look = spec.look;
      const gx = gaze[0] * look * GAZE_TRAVEL.x;
      const gy = gaze[1] * look * GAZE_TRAVEL.y;
      const frame = mouthFrame(eyes, mouth);
      eyeEls.forEach((el, index) => {
        if (!el) return;
        const ring = eyes[index];
        const c = ringCentre(ring);
        el.setAttribute("d", toPath(ring));
        el.setAttribute(
          "transform",
          `translate(${(c[0] + gx).toFixed(2)} ${(c[1] + gy).toFixed(2)}) scale(1 ${blink.toFixed(4)}) translate(${(-c[0]).toFixed(2)} ${(-c[1]).toFixed(2)})`,
        );
      });
      const mouthEl = mouthRef.current;
      if (mouthEl) {
        mouthEl.setAttribute("d", mouthPathD(frame, mouth));
        mouthEl.setAttribute("transform", `translate(${gx.toFixed(2)} ${gy.toFixed(2)})`);
      }
      const bodyEl = bodyRef.current;
      if (bodyEl) {
        bodyEl.setAttribute("transform", reduced ? "" : bodyTransform(spec.motion, now - e.modeStart));
      }
    };

    if (reduced) {
      // 静止脸: 当前显示形定住, 不闭眼不呼吸
      draw(performance.now());
      return;
    }

    e.last = performance.now();
    e.nextBlink = e.nextBlink || e.last + pickBounded(...MODES[e.lastMode].blink);
    e.nextExpr = e.nextExpr || e.last + pickBounded(...MODES[e.lastMode].cadence);
    let frameId = 0;
    const step = (now: number) => {
      frameId = requestAnimationFrame(step);
      const dt = Math.min((now - e.last) / 1000, 0.1);
      e.last = now;
      const spec = MODES[e.lastMode];

      // 表情 spring（OMB f=7 欠阻尼）
      e.velocity += (-2 * SPRING_F * e.velocity - SPRING_F * SPRING_F * (e.morph - 1)) * dt;
      e.morph += e.velocity * dt;
      if (!Number.isFinite(e.morph)) {
        e.morph = 1;
        e.velocity = 0;
      }

      // 自动换表情（随机间隔, 池内避开当前）
      if (now >= e.nextExpr) {
        const pool = spec.pools;
        const others = pool.filter((x) => x !== e.expression);
        selectExpression(others.length ? others[Math.floor(Math.random() * others.length)] : pool[0]);
        e.nextExpr = now + pickBounded(...spec.cadence);
      }
      // 眨眼（随机间隔）
      if (now >= e.nextBlink) {
        e.blinkStart = now;
        e.nextBlink = now + pickBounded(...spec.blink);
      }

      draw(now);
    };
    frameId = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frameId);
  }, [reduced]); // engine ref 跨帧自持, 只跟 reduced 开关

  const gradId = `xlb-maus-${uid}-grad`;
  const clipId = `xlb-maus-${uid}-clip`;
  const anchor = silhouette.anchor;

  return (
    <svg
      viewBox={VIEW_BOX}
      width={size}
      height={size}
      className={className}
      role={label ? "img" : undefined}
      aria-label={label ?? undefined}
      aria-hidden={label ? undefined : true}
      style={{ overflow: "visible", flexShrink: 0 }}
    >
      <defs>
        <linearGradient id={gradId} x1="1" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor={GRADIENT[0]} />
          <stop offset="55%" stopColor={GRADIENT[1]} />
          <stop offset="100%" stopColor={GRADIENT[2]} />
        </linearGradient>
        {/* OMB 注: fit 挂 clipPath 本身（浏览器忽略 clipPath 内的 <g>, silhouette.clip 已预展平） */}
        <clipPath
          id={clipId}
          transform={silhouette.fit || undefined}
          dangerouslySetInnerHTML={{ __html: silhouette.clip }}
        />
      </defs>
      <g ref={bodyRef}>
        <g transform={silhouette.fit || undefined} dangerouslySetInnerHTML={{ __html: bodySvg }} />
        <g clipPath={`url(#${clipId})`}>
          <g
            transform={`translate(${anchor.x} ${anchor.y}) scale(${anchor.scale}) translate(${-FACE_CENTRE[0]} ${-FACE_CENTRE[1]})`}
          >
            <path ref={eye0Ref} fill="#ffffff" />
            <path ref={eye1Ref} fill="#ffffff" />
            <path ref={mouthRef} fill="none" stroke="#ffffff" strokeWidth={MOUTH_STROKE} strokeLinecap="round" />
          </g>
        </g>
      </g>
    </svg>
  );
}
