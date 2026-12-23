/**
 * LiveView — 网页实时画面（对标 OpenMausBot Team 地图）。
 *
 * 两个 tab：
 *  - Browser Live：WS 订阅 /api/live/browser/ws 的 CDP 截图帧，<img> 实时渲染；
 *    可点「发送测试帧」用 canvas 生成一帧推上总线，验证全链路（agent 截图工具
 *    或外部脚本调 POST /api/live/browser/frame 走同一入口）。
 *  - Screen Watch：getDisplayMedia 本地屏幕流 + 人机互斥锁（锁定期间 agent 的
 *    browser_* / computer_* / gui_* 工具在权限层被 deny，防人机抢鼠标键盘）。
 *
 * 所有颜色走 CSS 变量；组件卸载时停流、断 WS（hooks 自管）。
 */
import { useEffect, useRef, useState } from "react";
import { MonitorPlay, Radio, MonitorUp, Monitor, Lock, Unlock, RefreshCw, Send, Hand, MousePointer2 } from "lucide-react";
import {
  type XlbSessionApi,
  type XlbLiveFrame,
  type XlbLiveLock,
  type XlbLiveStatus,
  type XlbTakeoverStatus,
  type XlbTargetWindow,
  useLiveFrameWs,
  useLiveLockWs,
  useTakeoverWs,
} from "../xlb-api";
import { CARD, Badge, SectionTitle, PILL } from "./ViewKit";

const BTN: React.CSSProperties = {
  display: "inline-flex", alignItems: "center", gap: 5, cursor: "pointer",
  fontSize: 12, fontWeight: 500, padding: "6px 12px", borderRadius: 8,
  border: "1px solid var(--color-hairline)", background: "var(--color-inset)",
  color: "var(--color-ink-secondary)",
};
const BTN_PRIMARY: React.CSSProperties = {
  ...BTN, background: "var(--color-accent)", color: "var(--color-ink-inverse, #fff)", borderColor: "transparent",
};
const FIELD: React.CSSProperties = {
  width: "100%", boxSizing: "border-box", padding: "7px 10px", fontSize: 13,
  fontFamily: "inherit", color: "var(--color-ink)", background: "var(--color-inset)",
  border: "1px solid var(--color-hairline)", borderRadius: 8, outline: "none",
};

function timeLabel(ts: number | null): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleTimeString();
}

export function LiveView({ api }: { api: XlbSessionApi }) {
  const [tab, setTab] = useState<"browser" | "screen" | "agent">("browser");
  const [channel, setChannel] = useState("default");
  const [frame, setFrame] = useState<XlbLiveFrame | null>(null);
  const [status, setStatus] = useState<XlbLiveStatus | null>(null);
  const [lock, setLock] = useState<XlbLiveLock>({ locked: false, reason: "", since: null });
  const [err, setErr] = useState("");
  const [sharing, setSharing] = useState(false);
  // 操作目标：把 Screen Watch 看到的窗口绑成 agent 的 a11y 操作目标
  const [target, setTarget] = useState<XlbTargetWindow | null>(null);
  const [candidates, setCandidates] = useState<Array<{ window_id: string; app: string; title: string; accessible: boolean; visible: boolean }>>([]);
  const [picked, setPicked] = useState("");
  const videoRef = useRef<HTMLVideoElement>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const [takeover, setTakeover] = useState<XlbTakeoverStatus | null>(null);
  const ownerRef = useRef<string>(`web-${Math.random().toString(36).slice(2, 10)}`);
  const imgWrapRef = useRef<HTMLDivElement>(null);
  const takeWs = useTakeoverWs(ownerRef.current, setTakeover);

  const frameWs = useLiveFrameWs(channel, setFrame);
  const lockWs = useLiveLockWs(setLock);
  const held = takeover?.held ?? false;

  useEffect(() => {
    api.liveStatus(channel).then((s) => {
      setStatus(s);
      if (s.target_window) setTarget(s.target_window);
    }).catch(() => setStatus(null));
  }, [api, channel]);

  // 切到 Screen Watch 时拉一次候选窗口列表
  useEffect(() => {
    if (tab !== "screen") return;
    api.targetWindowCandidates().then((r) => {
      setCandidates(r.windows || []);
      setPicked((p) => p || r.windows?.[0]?.window_id || "");
    }).catch(() => setCandidates([]));
  }, [api, tab]);

  async function applyTarget() {
    if (!picked) { setErr("请先选一个窗口"); return; }
    const w = candidates.find((c) => c.window_id === picked);
    if (!w) return;
    setErr("");
    try {
      setTarget(await api.setTargetWindow({ window_id: w.window_id, app: w.app, title: w.title, source: "screen-watch" }));
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function clearTarget() {
    setErr("");
    try {
      setTarget(await api.clearTargetWindow());
      setPicked("");
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function switchDesktop(direction: "next" | "prev") {
    setErr("");
    try {
      const r = await api.switchSpace(direction);
      if (!r.ok) setErr(r.note || "切换桌面失败");
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function applyDisplay(displayId: number) {
    setErr("");
    try {
      setStatus(await api.liveStatus(channel));
      await api.displayConfig({ display_id: displayId });
      setStatus(await api.liveStatus(channel));
    } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  useEffect(() => () => {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
  }, []);

  async function refreshStatus() {
    try { setStatus(await api.liveStatus(channel)); } catch (e) { setErr(e instanceof Error ? e.message : String(e)); }
  }

  async function sendTestFrame() {
    setErr("");
    try {
      const canvas = document.createElement("canvas");
      canvas.width = 480; canvas.height = 270;
      const ctx = canvas.getContext("2d");
      if (!ctx) { setErr("浏览器不支持 canvas"); return; }
      ctx.fillStyle = "#10141c"; ctx.fillRect(0, 0, 480, 270);
      ctx.fillStyle = "#7dd3fc"; ctx.font = "16px monospace";
      ctx.fillText("Browser Live test frame", 16, 32);
      ctx.fillText(new Date().toLocaleTimeString(), 16, 60);
      ctx.fillStyle = "#334155"; ctx.fillRect(16, 80, 448, 160);
      const data = canvas.toDataURL("image/png").replace(/^data:image\/png;base64,/, "");
      await api.publishLiveFrame({ data, channel, mime: "image/png", meta: { source: "web-test-frame" } });
      await refreshStatus();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  async function startShare() {
    setErr("");
    try {
      if (!navigator.mediaDevices?.getDisplayMedia) {
        setErr("当前浏览器不支持 getDisplayMedia（需 HTTPS 或 localhost）"); return;
      }
      const stream = await navigator.mediaDevices.getDisplayMedia({ video: true });
      streamRef.current = stream;
      if (videoRef.current) videoRef.current.srcObject = stream;
      setSharing(true);
      stream.getVideoTracks()[0]?.addEventListener("ended", () => {
        streamRef.current = null; setSharing(false);
        if (videoRef.current) videoRef.current.srcObject = null;
      });
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  function stopShare() {
    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    if (videoRef.current) videoRef.current.srcObject = null;
    setSharing(false);
  }

  // ── 双向接管：把 DOM 的鼠标/键盘事件映射成注入协议 ──
  function imgPoint(e: React.MouseEvent): { x: number; y: number } | null {
    const img = imgWrapRef.current?.querySelector("img");
    if (!img) return null;
    const r = img.getBoundingClientRect();
    const nw = img.naturalWidth, nh = img.naturalHeight;
    if (!nw || !nh) return null;
    const x = Math.round(((e.clientX - r.left) / r.width) * nw);
    const y = Math.round(((e.clientY - r.top) / r.height) * nh);
    if (x < 0 || y < 0 || x > 8192 || y > 8192) return null;
    return { x, y };
  }

  const lastMove = useRef(0);
  function onOverlayMouseMove(e: React.MouseEvent) {
    if (!held) return;
    const now = Date.now();
    if (now - lastMove.current < 40) return;  // 节流 25fps
    lastMove.current = now;
    const p = imgPoint(e);
    if (p) takeWs.send({ type: "input_mouse", eventType: "mouseMoved", ...p, button: "none", clickCount: 0, modifiers: 0, deltaX: 0, deltaY: 0 });
  }
  function onOverlayMouseDown(e: React.MouseEvent) {
    if (!held) return;
    const p = imgPoint(e);
    if (!p) return;
    const button = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
    takeWs.send({ type: "input_mouse", eventType: "mousePressed", ...p, button, clickCount: e.detail || 1, modifiers: 0, deltaX: 0, deltaY: 0 });
  }
  function onOverlayMouseUp(e: React.MouseEvent) {
    if (!held) return;
    const p = imgPoint(e);
    if (!p) return;
    const button = e.button === 2 ? "right" : e.button === 1 ? "middle" : "left";
    takeWs.send({ type: "input_mouse", eventType: "mouseReleased", ...p, button, clickCount: e.detail || 1, modifiers: 0, deltaX: 0, deltaY: 0 });
  }
  function onOverlayWheel(e: React.WheelEvent) {
    if (!held) return;
    const p = imgPoint(e);
    if (!p) return;
    takeWs.send({ type: "input_mouse", eventType: "mouseWheel", ...p, button: "none", clickCount: 0, modifiers: 0, deltaX: e.deltaX, deltaY: e.deltaY });
  }
  function onOverlayKeyDown(e: React.KeyboardEvent) {
    if (!held) return;
    // 输入框里打字不注入（避免干扰导航/地址栏）
    const t = e.target as HTMLElement;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA")) return;
    const key = e.key.length === 1 ? e.key : e.key;
    takeWs.send({ type: "input_keyboard", eventType: "keyDown", key, code: e.code, modifiers: (e.altKey ? 1 : 0) | (e.ctrlKey ? 2 : 0) | (e.metaKey ? 4 : 0) | (e.shiftKey ? 8 : 0) });
  }
  function onOverlayKeyUp(e: React.KeyboardEvent) {
    if (!held) return;
    const t = e.target as HTMLElement;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA")) return;
    takeWs.send({ type: "input_keyboard", eventType: "keyUp", key: e.key, code: e.code, modifiers: 0 });
  }

  async function toggleTakeover() {
    setErr("");
    try {
      if (held) setTakeover(await api.takeoverRelease(ownerRef.current));
      else setTakeover(await api.takeoverTake(ownerRef.current, "人在网页接管浏览器"));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  async function toggleLock() {
    setErr("");
    try {
      const next = !lock.locked;
      setLock(await api.setLiveLock(next, next ? "Screen Watch 共享中" : ""));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div style={{ maxWidth: 960, margin: "0 auto", padding: "8px 2px 40px" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 14 }}>
        <SectionTitle icon={<Radio size={16} aria-hidden />} title="实时画面" meta="Browser Live · Agent Display · Screen Watch" />
        <span style={{ ...PILL, color: frameWs.connected || lockWs.connected ? "var(--color-success, #3f9d6b)" : "var(--color-ink-tertiary)" }}>
          WS {frameWs.connected || lockWs.connected ? "已连接" : "连接中"}
        </span>
      </div>
      {err ? <div style={{ fontSize: 12, color: "var(--color-danger, #c0392b)", marginBottom: 10 }}>{err}</div> : null}

      <div style={{ display: "flex", gap: 6, marginBottom: 14 }}>
        <button type="button" onClick={() => { setTab("browser"); setChannel("default"); }} aria-pressed={tab === "browser"}
          style={tab === "browser" ? BTN_PRIMARY : BTN}>
          <MonitorPlay size={14} aria-hidden /> Browser Live
        </button>
        <button type="button" onClick={() => { setTab("agent"); setChannel("agent-display"); }} aria-pressed={tab === "agent"}
          style={tab === "agent" ? BTN_PRIMARY : BTN}>
          <Monitor size={14} aria-hidden /> Agent Display
        </button>
        <button type="button" onClick={() => setTab("screen")} aria-pressed={tab === "screen"}
          style={tab === "screen" ? BTN_PRIMARY : BTN}>
          <MonitorUp size={14} aria-hidden /> Screen Watch
        </button>
      </div>

      {tab === "agent" ? (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 12 }}>
            <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginBottom: 8 }}>
              Agent 独立屏 · agent 在这块屏上用 computer_* 干活，你的主屏不受影响；这里实时显示它。
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <span style={{ fontSize: 12 }}>显示器</span>
              <select value={status?.agent_display?.display_id ?? ""} onChange={(e) => void applyDisplay(Number(e.target.value))}
                style={{ ...FIELD, width: 260 }} aria-label="选择 agent 显示器">
                {(status?.agent_display?.displays ?? []).map((d) => (
                  <option key={d.id} value={d.id}>
                    display {d.id} · {d.width}×{d.height}{d.main ? " (主屏)" : " (副屏)"}
                  </option>
                ))}
              </select>
              <span style={{ ...PILL }}>
                {status?.agent_display?.frames ?? 0} 帧 · {status?.agent_display?.fps ?? 0} fps
                {status?.agent_display?.running ? " · 运行中" : " · 已停"}
              </span>
              <button type="button" onClick={() => void refreshStatus()} style={BTN}>
                <RefreshCw size={13} aria-hidden /> 刷新
              </button>
            </div>
            <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 8, lineHeight: 1.6 }}>
              默认用非主屏那块。装了 BetterDisplay 建虚拟屏后，选它的 display id 即可让 agent 独占虚拟屏。
              或设环境变量 <code>XIAOLEI_AGENT_DISPLAY_ID=&lt;id&gt;</code> 固定。
            </div>
          </div>
          <div style={{ ...CARD, padding: 12, background: "#0b0e14" }}>
            {frame ? (
              <div style={{ textAlign: "center" }}>
                <img src={frame.data.startsWith("data:") ? frame.data : `data:${frame.mime};base64,${frame.data}`}
                  alt="Agent Display 实时帧"
                  style={{ maxWidth: "100%", maxHeight: 560, borderRadius: 8, display: "block", margin: "0 auto" }} />
                <div style={{ fontSize: 11, color: "#94a3b8", marginTop: 8 }}>
                  收到 {timeLabel(frame.ts)}{Object.keys(frame.meta).length ? ` · ${JSON.stringify(frame.meta)}` : ""}
                </div>
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", alignItems: "center", padding: "72px 20px", gap: 8, color: "#64748b" }}>
                <Monitor size={28} aria-hidden />
                <div style={{ fontSize: 13 }}>等待 agent 独立屏画面…</div>
                <div style={{ fontSize: 11 }}>后端 display_stream 定时抓屏推到 agent-display 频道；确认 XIAOLEI_DISPLAY_STREAM 未关闭</div>
              </div>
            )}
          </div>
        </>
      ) : tab === "browser" ? (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 12, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <span style={{ fontSize: 12, color: "var(--color-ink-secondary)" }}>频道</span>
            <input value={channel} onChange={(e) => setChannel(e.target.value || "default")}
              style={{ ...FIELD, width: 140 }} aria-label="画面频道" />
            <button type="button" onClick={() => void sendTestFrame()} style={BTN_PRIMARY}>
              <Send size={13} aria-hidden /> 发送测试帧
            </button>
            <button type="button" onClick={() => void refreshStatus()} style={BTN}>
              <RefreshCw size={13} aria-hidden /> 刷新状态
            </button>
            <button type="button" onClick={() => void toggleTakeover()}
              style={held ? { ...BTN, color: "var(--color-warning, #c78a2c)" } : BTN_PRIMARY}>
              {held ? <Unlock size={13} aria-hidden /> : <Hand size={13} aria-hidden />}
              {held ? "还给他" : "我来接管"}
            </button>
            {held ? <Badge tone="warn">你正在操控 agent 的浏览器</Badge> : null}
            {status ? (
              <span style={{ ...PILL, marginLeft: "auto" }}>
                {status.browser.frame_count} 帧 · 最近 {timeLabel(status.browser.last_ts)} · {status.browser.subscribers} 订阅
              </span>
            ) : null}
          </div>
          <div style={{ ...CARD, padding: 12, background: "#0b0e14" }}>
            {frame ? (
              <div style={{ textAlign: "center" }}>
                <div
                  ref={imgWrapRef}
                  tabIndex={held ? 0 : -1}
                  onMouseMove={onOverlayMouseMove}
                  onMouseDown={onOverlayMouseDown}
                  onMouseUp={onOverlayMouseUp}
                  onWheel={onOverlayWheel}
                  onKeyDown={onOverlayKeyDown}
                  onKeyUp={onOverlayKeyUp}
                  onContextMenu={(e) => { if (held) e.preventDefault(); }}
                  style={{ position: "relative", display: "inline-block", maxWidth: "100%",
                    cursor: held ? "crosshair" : "default", outline: held ? "2px solid var(--color-warning, #c78a2c)" : "none", borderRadius: 8 }}
                >
                  <img src={frame.data.startsWith("data:") ? frame.data : `data:${frame.mime};base64,${frame.data}`} alt="Browser Live 实时帧"
                    style={{ maxWidth: "100%", maxHeight: 520, borderRadius: 8, display: "block", pointerEvents: "none" }} />
                  {held ? (
                    <span style={{ position: "absolute", top: 8, left: 8, background: "rgba(199,138,44,.85)", color: "#fff",
                      fontSize: 11, padding: "2px 8px", borderRadius: 6, display: "inline-flex", alignItems: "center", gap: 4 }}>
                      <MousePointer2 size={11} /> 操控中 · 点画面即点进 agent 的浏览器
                    </span>
                  ) : null}
                </div>
                <div style={{ fontSize: 11, color: "#94a3b8", marginTop: 8 }}>
                  收到 {timeLabel(frame.ts)}{Object.keys(frame.meta).length ? ` · ${JSON.stringify(frame.meta)}` : ""}
                </div>
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", alignItems: "center", padding: "72px 20px", gap: 8, color: "#64748b" }}>
                <MonitorPlay size={28} aria-hidden />
                <div style={{ fontSize: 13 }}>等待画面帧…</div>
                <div style={{ fontSize: 11 }}>agent 截图工具成功返回后自动推帧；也可外部脚本 POST /api/live/browser/frame 或点上方「发送测试帧」</div>
              </div>
            )}
          </div>
        </>
      ) : (
        <>
          <div style={{ ...CARD, padding: 14, marginBottom: 12, display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            {!sharing ? (
              <button type="button" onClick={() => void startShare()} style={BTN_PRIMARY}>
                <MonitorUp size={14} aria-hidden /> 开始共享屏幕
              </button>
            ) : (
              <button type="button" onClick={stopShare} style={BTN}>
                停止共享
              </button>
            )}
            <button type="button" onClick={() => void toggleLock()}
              style={lock.locked ? { ...BTN, color: "var(--color-danger, #c0392b)" } : BTN}>
              {lock.locked ? <Unlock size={14} aria-hidden /> : <Lock size={14} aria-hidden />}
              {lock.locked ? "解除锁定" : "锁定人类输入"}
            </button>
            <Badge tone={lock.locked ? "warn" : "default"}>
              {lock.locked ? "已锁定（agent 操控被拒）" : "未锁定"}
            </Badge>
          </div>
          {/* 桌面(Space)切换：macOS 不暴露 Space 编号，只能相对切；配合「整个屏幕」共享用 */}
          <div style={{ ...CARD, padding: 12, marginBottom: 12, display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <span style={{ fontSize: 12, color: "var(--color-ink-secondary)" }}>切换桌面</span>
            <button type="button" onClick={() => void switchDesktop("prev")} style={BTN}>← 上一个</button>
            <button type="button" onClick={() => void switchDesktop("next")} style={BTN}>下一个 →</button>
            <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>
              macOS 不暴露当前桌面编号，只能相对切换；共享画面会显示切到的桌面
            </span>
          </div>
          {/* 操作目标：把选定窗口绑成 agent 的 a11y 静默操作目标（解决观察/操作错位） */}
          <div style={{ ...CARD, padding: 14, marginBottom: 12 }}>
            <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginBottom: 8 }}>
              操作目标 · 选定后 agent 的 computer_a11y_snapshot/act 默认作用于该窗口（不传 app）
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <select value={picked} onChange={(e) => setPicked(e.target.value)}
                style={FIELD} aria-label="选择操作目标窗口">
                <option value="">— 选窗口 —</option>
                {candidates.map((w) => (
                  <option key={w.window_id} value={w.window_id}>
                    {w.app}{w.title ? ` · ${w.title.slice(0, 24)}` : ""}{w.accessible ? " [a11y]" : " [仅截图]"}
                  </option>
                ))}
              </select>
              <button type="button" onClick={() => void applyTarget()} disabled={!picked} style={BTN_PRIMARY}>
                设为操作目标
              </button>
              {target?.window_id ? (
                <button type="button" onClick={() => void clearTarget()} style={BTN}>清除</button>
              ) : null}
            </div>
            {target?.window_id ? (
              <div style={{ fontSize: 11, color: "var(--color-success, #3f9d6b)", marginTop: 8 }}>
                ✅ 当前目标：{target.app || "?"} · {target.title || target.window_id} · 来源 {target.source || "manual"}
              </div>
            ) : (
              <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 8 }}>
                未绑定：agent 需显式传 app；[仅截图] 的窗口 macOS 不给 a11y，只能观察。
              </div>
            )}
          </div>
          {lock.locked ? (
            <div style={{ fontSize: 12, color: "var(--color-warning, #c78a2c)", marginBottom: 12 }}>
              锁定中：agent 的 browser_* / computer_* / gui_* 工具在权限层被拒绝，避免人机抢鼠标键盘。原因：{lock.reason || "—"}
            </div>
          ) : null}
          <div style={{ ...CARD, padding: 12, background: "#0b0e14" }}>
            <video ref={videoRef} autoPlay muted playsInline
              style={{ maxWidth: "100%", maxHeight: 520, borderRadius: 8, display: sharing ? "block" : "none" }} />
            {!sharing ? (
              <div style={{ display: "flex", flexDirection: "column", alignItems: "center", padding: "72px 20px", gap: 8, color: "#64748b" }}>
                <MonitorUp size={28} aria-hidden />
                <div style={{ fontSize: 13 }}>尚未共享屏幕</div>
                <div style={{ fontSize: 11, lineHeight: 1.6, textAlign: "center", maxWidth: 420 }}>
                  要显示某个桌面（1/2/3/4）：点「开始共享屏幕」→ 选「<b>整个屏幕</b>」→ 再用上方「切换桌面」按钮切到你想要的桌面。<br />
                  <span style={{ color: "var(--color-warning, #c78a2c)" }}>不要选「窗口」标签页里的「桌面 N」缩略图</span>——那个 Space 没窗口时共享不出来。
                </div>
              </div>
            ) : null}
          </div>
        </>
      )}
    </div>
  );
}
