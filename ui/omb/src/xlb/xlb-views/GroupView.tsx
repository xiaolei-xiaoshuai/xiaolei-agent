/**
 * GroupView — BOT 大圈（群）视图（P0 T2）：群列表（左）+ 群消息流（右）。
 *
 * 数据源 = GET/POST /api/groups*（xlb-api.listGroups / getGroup / postGroupMessage）；
 * bot 结果由 T1 投递层写回群流 → 本视图 5s 轮询当前群刷新。
 * @ 高亮 / 补全走 group-mentions.ts（与后端路由同一规则集：高亮谁 = 派给谁）。
 * 皮肤红线：颜色只走 var(--color-*)，图标 lucide，无硬编码色值。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AtSign, Flag, Plus, RefreshCw, Send, Trash2, Users } from "lucide-react";
import { type XlbGroup, type XlbGroupDetail, type XlbGroupMessage, type XlbSession, type XlbSessionApi } from "../xlb-api";
import { type XlbBotProfile, XlbBotAvatar, loadSessionBotMap, saveSessionBotMap, sessionsForBot, tagSessionForBot } from "../xlb-bot-profiles";
import { atCompletionOptions, mentionSpans, ALL_SENTINEL, type GroupMemberRef } from "../group-mentions";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle } from "./ViewKit";

/** 图标按钮统一壳（顶栏 新建/删除/刷新 共用） */
const ICON_BTN: React.CSSProperties = {
  border: "1px solid var(--color-hairline)",
  borderRadius: 8,
  background: "var(--color-inset)",
  color: "var(--color-ink-secondary)",
  cursor: "pointer",
  display: "inline-flex",
  padding: 4,
};

/** 表单输入统一壳（新建群 群名/显示名 共用） */
const inputStyle: React.CSSProperties = {
  border: "1px solid var(--color-hairline)",
  borderRadius: 9,
  background: "var(--color-inset)",
  color: "var(--color-ink)",
  fontSize: 13,
  padding: "8px 10px",
  outline: "none",
  fontFamily: "inherit",
};

/** 纯函数：消息行说话人标签（user → 你；bot → 成员名（sid 兜底）） */
export function speakerLabel(msg: XlbGroupMessage, members: GroupMemberRef[]): string {
  if (msg.role === "user") return "你";
  const sid = msg.from_sid || "";
  return members.find((m) => m.id === sid)?.name || sid || "bot";
}

/** 纯函数：消息文本切段（mention span 高亮；非 span 区间原样） */
export function messageSegments(text: string, members: GroupMemberRef[]): Array<{ text: string; mention: boolean; target?: string }> {
  const spans = mentionSpans(text, members);
  const out: Array<{ text: string; mention: boolean; target?: string }> = [];
  let cursor = 0;
  for (const s of spans) {
    if (s.start > cursor) out.push({ text: text.slice(cursor, s.start), mention: false });
    out.push({ text: text.slice(s.start, s.end), mention: true, target: s.target });
    cursor = s.end;
  }
  if (cursor < text.length) out.push({ text: text.slice(cursor), mention: false });
  return out;
}

/** 纯函数：bot 名下会话里「最近动过的那个」—— 运行时 `updated` 优先，缺省回落 `created`。
 *  建群成员 sid 取它（一个 bot 只占一个位，取它最活跃的主会话）。 */
export function mostRecentSession(owned: XlbSession[]): XlbSession | null {
  if (owned.length === 0) return null;
  const ts = (s: XlbSession) => (s as { updated?: number }).updated ?? s.created;
  let best = owned[0]!;
  for (const s of owned) if (ts(s) > ts(best)) best = s;
  return best;
}

function timeLabel(ts: number): string {
  const d = new Date(ts * 1000);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

const POLL_MS = 5000;

export function GroupView({ groups, loading, note, api, onGroupsChanged, bots, sessionBotMap, selectedGid, onSelectGid, createNonce }: {
  groups: XlbGroup[];
  loading: boolean;
  note?: string;
  api: XlbSessionApi;
  onGroupsChanged?: (g: XlbGroup[]) => void;
  /** 侧栏机器人档案（内置小雷 + userBots）—— 建群勾选器成员就是它们 */
  bots: XlbBotProfile[];
  /** 会话→bot 归属 map（壳侧栏 sessionsForBot 同源, picker 行计数/取 sid 与侧栏口径一致） */
  sessionBotMap: Record<string, string>;
  /** 壳侧栏选中的群（2026-10-31 群搬侧栏：点侧栏群行 → 打开群视图并跳到该群；"" = 回落第一个群） */
  selectedGid?: string;
  /** 视图内 gid 变化回同步壳侧栏（侧栏行高亮 / ⚑ 跟随，与内部群列表点选同一口径） */
  onSelectGid?: (gid: string) => void;
  /** 侧栏「＋ 新建群」nonce：增大时（含挂载即 >0）自动打开建群表单 */
  createNonce?: number;
}) {
  const [gid, setGid] = useState<string>(selectedGid ?? "");
  const [detail, setDetail] = useState<XlbGroupDetail | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [echo, setEcho] = useState<string | null>(null);
  const [hi, setHi] = useState(0);
  const listRef = useRef<HTMLDivElement>(null);

  // ── 新建群（成员 = 旁边的机器人档案, 勾选式；每个 bot 解析到它名下最活跃会话当成员 sid）──
  const [creating, setCreating] = useState(false);
  const [sessions, setSessions] = useState<XlbSession[]>([]);
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [gname, setGname] = useState("");
  const [picked, setPicked] = useState<string[]>([]); // 勾中的 bot id
  const [names, setNames] = useState<Record<string, string>>({}); // bot id → 显示名（默认 bot 名）
  const [pickLead, setPickLead] = useState(""); // bot id
  const [busy, setBusy] = useState(false);
  const [createEcho, setCreateEcho] = useState<string | null>(null);
  // 删群两段式：第一次点 arm 3s，再点才真删
  const [armDel, setArmDel] = useState(false);

  // 选中群：受控回落到 groups 第一个（列表刷新后防悬空 gid）；回落/跳转都同步壳侧栏高亮
  useEffect(() => {
    if (groups.length === 0) setGid("");
    else if (!groups.some((g) => g.gid === gid)) {
      setGid(groups[0].gid);
      onSelectGid?.(groups[0].gid);
    }
  }, [groups, gid]);

  // 外部选择（壳侧栏群行点击 → 壳 setGroupSel）：与当前 gid 不同则跳过去
  useEffect(() => {
    if (selectedGid && selectedGid !== gid) setGid(selectedGid);
  }, [selectedGid, gid]);

  const members = useMemo<GroupMemberRef[]>(() => {
    if (detail?.members?.length) return detail.members as GroupMemberRef[];
    const g = groups.find((x) => x.gid === gid);
    const sids = detail?.member_sids ?? g?.member_sids ?? [];
    // 显示名随群定义落库（member_names）；查不到才 sid 兜底（与路由侧「name 为空才拿 sid」同源）
    const names = detail?.member_names ?? g?.member_names;
    return sids.map((id) => ({ id, name: names?.[id] || id }));
  }, [detail, groups, gid]);

  const loadDetail = useCallback(() => {
    if (!gid) return;
    api.getGroup(gid).then(setDetail).catch(() => setDetail(null));
  }, [api, gid]);

  useEffect(() => {
    loadDetail();
  }, [loadDetail]);

  // T1 写回轮询（仅当前群；reduced-motion 不涉动画, 轮询保留 —— 数据刷新不是视觉动效）
  useEffect(() => {
    if (!gid) return;
    const t = window.setInterval(loadDetail, POLL_MS);
    return () => window.clearInterval(t);
  }, [gid, loadDetail]);

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
  }, [detail?.messages.length]);

  const completions = useMemo(() => (detail ? atCompletionOptions(input, members) : null), [input, members, detail]);

  const pickCompletion = (m: GroupMemberRef) => {
    if (!completions) return;
    setInput(input.slice(0, completions.atPos) + `@${m.name} ` + input.slice(completions.atPos + 1 + completions.query.length));
    setHi(0);
  };

  const onInputKey = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (!completions || completions.options.length === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setHi((h) => (h + 1) % completions.options.length);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setHi((h) => (h - 1 + completions.options.length) % completions.options.length);
    } else if (e.key === "Enter" || e.key === "Tab") {
      e.preventDefault();
      pickCompletion(completions.options[hi % completions.options.length]);
    } else if (e.key === "Escape") {
      setHi(0);
    }
  };

  const send = async () => {
    const text = input.trim();
    if (!text || !gid || sending) return;
    setSending(true);
    try {
      const r = await api.postGroupMessage(gid, text);
      setEcho(`已派给 ${r.targets.map((t) => members.find((m) => m.id === t)?.name ?? t ?? "全员").join("、")} · ${r.mode}`);
      setInput("");
      loadDetail();
    } catch (e) {
      setEcho(`发送失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setSending(false);
    }
  };

  const nameOf = (sid?: string | null) => members.find((m) => m.id === sid)?.name ?? sid ?? "全员";

  // ── 新建群：开表单（会话列表懒加载一次）/ 勾选 bot / 提交（bot → 最近会话, 无则自动开一个）/ 删群 ──
  const aliveBotIds = useMemo(() => bots.map((b) => b.id), [bots]);
  /** bot 名下会话（与壳侧栏 sessionsForBot 同口径）→ 建群成员取最活跃那个 */
  const ownedFor = (b: XlbBotProfile) => sessionsForBot(sessions, sessionBotMap, b.id, aliveBotIds);

  const openCreate = () => {
    setCreating(true);
    setCreateEcho(null);
    setGname("");
    // 默认勾上第一个 bot 并设为 lead —— 开表单即可「填群名 → 创建」，少一步不会卡死
    const first = bots[0];
    setPicked(first ? [first.id] : []);
    setNames(first ? { [first.id]: first.name } : {});
    setPickLead(first?.id ?? "");
    setArmDel(false);
    if (sessions.length === 0) {
      setSessionsLoading(true);
      api
        .listSessions()
        .then((r) => setSessions(r))
        .catch(() => setSessions([]))
        .finally(() => setSessionsLoading(false));
    }
  };

  /** 侧栏「＋ 新建群」nonce（挂载即 >0 也生效）：每次增大自动打开建群表单 */
  const nonceSeenRef = useRef(0);
  useEffect(() => {
    const n = createNonce ?? 0;
    if (n > nonceSeenRef.current) {
      nonceSeenRef.current = n;
      openCreate();
    }
  }, [createNonce]);

  const togglePick = (b: XlbBotProfile) => {
    const on = picked.includes(b.id);
    const next = on ? picked.filter((x) => x !== b.id) : [...picked, b.id];
    setPicked(next);
    if (!on) {
      // 勾上时预填显示名 = bot 名（说话人标签数据源），用户可改
      setNames((n) => ({ ...n, [b.id]: n[b.id] || b.name }));
      if (pickLead === "") setPickLead(b.id);
    } else if (pickLead === b.id) {
      setPickLead(next[0] ?? "");
    }
  };

  const submitCreate = async () => {
    const nm = gname.trim();
    if (!nm || picked.length === 0 || busy) return;
    setBusy(true);
    setCreateEcho(null);
    try {
      const pickedBots = picked
        .map((id) => bots.find((b) => b.id === id))
        .filter((b): b is XlbBotProfile => !!b);
      // 每个 bot → 成员 sid：名下最活跃会话；一个会话都没有就自动开一个（带它的 model），
      // user bot 顺手写回归属（localStorage map + 后端 bot 字段, 与壳建会话打标同动作）
      const pairs: Array<{ sid: string; name: string }> = [];
      for (const b of pickedBots) {
        let sid = mostRecentSession(ownedFor(b))?.id ?? "";
        if (!sid) {
          const ns = await api.createSession({ model: b.model });
          sid = ns.id;
          if (!b.builtin) {
            saveSessionBotMap(tagSessionForBot(loadSessionBotMap(), sid, b.id));
            void api.patch(sid, { bot: b.id }).catch(() => {});
          }
        }
        const name = (names[b.id] ?? b.name).trim() || b.name;
        pairs.push({ sid, name });
      }
      const leadIdx = Math.max(0, pairs.findIndex((_, i) => pickedBots[i]?.id === pickLead));
      const g = await api.createGroup({
        name: nm,
        member_sids: pairs.map((p) => p.sid),
        lead_sid: pairs[leadIdx]?.sid ?? pairs[0]?.sid,
        member_names: Object.fromEntries(pairs.map((p) => [p.sid, p.name])),
      });
      const gs = await api.listGroups();
      onGroupsChanged?.(gs);
      setGid(g.gid);
      onSelectGid?.(g.gid);
      setCreating(false);
      setEcho(`已建群「${g.name}」（${pairs.length} 个成员）`);
    } catch (e) {
      setCreateEcho(`建群失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };

  const delGroup = async () => {
    if (!gid) return;
    if (!armDel) {
      setArmDel(true);
      window.setTimeout(() => setArmDel(false), 3000);
      return;
    }
    await api.deleteGroup(gid).catch(() => {});
    setArmDel(false);
    const gs = await api.listGroups().catch(() => [] as XlbGroup[]);
    onGroupsChanged?.(gs);
    setDetail(null);
    setEcho("已删除该群");
    // gid 悬空由上面 [groups, gid] 回落 effect 重置到第一个群
  };

  if (loading) return <LoadingCards count={3} />;

  // 新建群表单（右半区被表单顶替：群名 + 机器人勾选器 + 显示名/lead 选择）
  if (creating) {
    return (
      <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
        <SectionTitle icon={<Users size={16} />} title="群" meta="新建群 —— 从你旁边的机器人里勾选成员" />
        <div style={{ ...CARD, display: "flex", flexDirection: "column", gap: 10, maxWidth: 640 }}>
          <input
            value={gname}
            onChange={(e) => setGname(e.target.value)}
            placeholder="群名（必填）"
            style={{ ...inputStyle }}
          />
          <div style={{ fontSize: 12.5, color: "var(--color-ink-tertiary)" }}>
            成员 · 你的机器人{bots.length > 0 ? `（${bots.length} 个）` : ""} —— 勾选进群的 bot；勾上后显示名可改，⚑ 选 lead
          </div>
          {bots.length === 0 ? (
            <div style={{ fontSize: 12.5, color: "var(--color-ink-tertiary)", padding: "12px 0" }}>
              还没有机器人 —— 先在侧栏「＋」里建一个 bot 再拉进群
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 6, maxHeight: 260, overflowY: "auto", paddingRight: 4 }}>
              {bots.map((b) => {
                const on = picked.includes(b.id);
                const owned = sessionsLoading ? null : ownedFor(b);
                const newest = owned ? mostRecentSession(owned) : null;
                const running = newest?.status === "running";
                return (
                  <div
                    key={b.id}
                    style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 8px", borderRadius: 8, background: on ? "var(--color-inset)" : "transparent", cursor: "pointer" }}
                    onClick={() => togglePick(b)}
                  >
                    <input type="checkbox" checked={on} readOnly aria-label={`选择机器人 ${b.name}`} />
                    <XlbBotAvatar profile={b} size={22} />
                    <span style={{ fontSize: 13, color: "var(--color-ink)", fontWeight: 600, minWidth: 88 }}>{b.name}</span>
                    {b.builtin ? <Badge tone="default">内置</Badge> : null}
                    {owned
                      ? owned.length > 1
                        ? <Badge tone="default">{owned.length} 个会话</Badge>
                        : running
                          ? <Badge tone="accent">运行中</Badge>
                          : <Badge tone="default">空闲</Badge>
                      : sessionsLoading
                        ? <Badge tone="default">加载中</Badge>
                        : <Badge tone="default">尚无会话 · 建群时自动开一个</Badge>}
                    {on ? (
                      <input
                        value={names[b.id] ?? b.name}
                        placeholder="显示名"
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => setNames((n) => ({ ...n, [b.id]: e.target.value }))}
                        style={{ ...inputStyle, width: 110, padding: "4px 8px", fontSize: 12.5 }}
                      />
                    ) : null}
                    {on ? (
                      <button
                        onClick={(e) => {
                          e.stopPropagation();
                          setPickLead(b.id);
                        }}
                        title="选为本群 lead"
                        aria-label="选为本群 lead"
                        style={{ ...ICON_BTN, color: pickLead === b.id ? "var(--color-accent)" : "var(--color-ink-tertiary)", border: pickLead === b.id ? "1px solid var(--color-accent)" : "1px solid var(--color-hairline)" }}
                      >
                        <Flag size={12} />
                      </button>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <button
              onClick={() => void submitCreate()}
              disabled={!gname.trim() || picked.length === 0 || busy}
              style={{ ...ICON_BTN, color: "var(--color-accent)", borderColor: "var(--color-accent)", padding: "6px 14px", opacity: !gname.trim() || picked.length === 0 || busy ? 0.45 : 1 }}
            >
              {busy ? "建群中…" : `创建（${picked.length} 个成员）`}
            </button>
            <button onClick={() => setCreating(false)} style={{ ...ICON_BTN, padding: "6px 14px" }}>
              取消
            </button>
            {createEcho ? <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{createEcho}</span> : null}
            {!createEcho && !busy && (!gname.trim() || picked.length === 0) ? (
              <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>
                {!gname.trim() ? "先填群名" : ""}{!gname.trim() && picked.length === 0 ? " · " : ""}{picked.length === 0 ? "并至少勾选一个机器人" : ""}
              </span>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  if (groups.length === 0) {
    return (
      <div style={{ height: "100%", minHeight: 0, display: "flex", flexDirection: "column", gap: 12 }}>
        <SectionTitle icon={<Users size={16} />} title="群" meta="BOT 大圈 P0 T2" />
        <EmptyState text="暂无群" sub={note ?? "还没有群 —— 勾选你旁边的机器人拉进来建一个群"} />
        <button onClick={openCreate} style={{ ...ICON_BTN, color: "var(--color-accent)", borderColor: "var(--color-accent)", padding: "6px 14px" }}>
          <Plus size={13} style={{ marginRight: 4 }} />
          新建群
        </button>
      </div>
    );
  }

  const msgs = detail?.messages ?? [];
  const lead = detail?.lead_sid ?? groups.find((g) => g.gid === gid)?.lead_sid;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12, height: "100%", minHeight: 0 }}>
      <SectionTitle icon={<Users size={16} />} title="群" meta="选群看侧栏「群」区 · 说话人标签 + @ 定向（高亮与路由同源）" />
      {/* 2026-10-31 用户拍板「这旁边这个就不要了。直接显示对话就可以了」:
          视图内并排群卡片列撤除（群选择统一走壳侧栏「群」区 selectedGid/onSelectGid），
          视图只直显当前群的对话（消息流 + 输入行），头行保留群名/成员数/建群/删群/刷新 */}
      <div style={{ ...CARD, flex: 1, minWidth: 0, display: "flex", flexDirection: "column", padding: 0, overflow: "hidden" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "10px 14px", borderBottom: "1px solid var(--color-hairline)" }}>
            <div style={{ fontSize: 14, fontWeight: 600, color: "var(--color-ink)", flex: 1 }}>{detail?.name ?? groups.find((g) => g.gid === gid)?.name ?? gid}</div>
            {detail ? <Badge>{detail.member_sids.length} 成员</Badge> : null}
            <button onClick={openCreate} aria-label="新建群" style={{ ...ICON_BTN, color: "var(--color-accent)", borderColor: "var(--color-accent)", padding: "4px 10px", gap: 4 }}>
              <Plus size={13} />
              新建群
            </button>
            <button
              onClick={() => void delGroup()}
              title={armDel ? "再点一次确认删除该群" : "删除该群"}
              aria-label="删除该群"
              style={armDel ? { ...ICON_BTN, borderColor: "var(--color-danger)", color: "var(--color-danger)" } : ICON_BTN}
            >
              <Trash2 size={13} />
            </button>
            {armDel ? <span style={{ fontSize: 11, color: "var(--color-danger)" }}>再点一次确认删除</span> : null}
            <button
              onClick={loadDetail}
              title="刷新群消息"
              aria-label="刷新群消息"
              style={ICON_BTN}
            >
              <RefreshCw size={13} />
            </button>
          </div>

          <div ref={listRef} style={{ flex: 1, overflowY: "auto", padding: "12px 14px", display: "flex", flexDirection: "column", gap: 10, minHeight: 120 }}>
            {detail && msgs.length === 0 ? (
              <div style={{ fontSize: 12.5, color: "var(--color-ink-tertiary)", padding: "24px 0", textAlign: "center" }}>群消息流为空 —— 发第一条试试（@ 成员名可直接定向）</div>
            ) : null}
            {msgs.map((m, i) => (
              <div key={m.seq ?? i} style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                  <span style={{ fontSize: 12, fontWeight: 600, color: m.role === "user" ? "var(--color-ink)" : "var(--color-accent)" }}>
                    {speakerLabel(m, members)}
                  </span>
                  {m.from_sid === lead ? <Flag size={11} aria-label="lead" /> : null}
                  {m.role === "user" && m.routed_to && m.routed_to.length > 0 ? (
                    <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>→ {m.routed_to.map((t) => (t === ALL_SENTINEL ? "全员" : nameOf(t))).join("、")}</span>
                  ) : null}
                  <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginLeft: "auto" }}>{timeLabel(m.ts)}</span>
                </div>
                <div style={{ fontSize: 13.5, lineHeight: 1.55, color: "var(--color-ink)", wordBreak: "break-word" }}>
                  {messageSegments(m.text, members).map((seg, j) =>
                    seg.mention ? (
                      <span key={j} style={{ color: "var(--color-accent)", background: "var(--color-inset)", borderRadius: 4, padding: "0 3px", fontWeight: 600 }}>
                        {seg.text}
                      </span>
                    ) : (
                      <span key={j}>{seg.text}</span>
                    ),
                  )}
                </div>
              </div>
            ))}
          </div>

          {/* 输入行：@ 成员补全（规则同源）+ 发送 */}
          <div style={{ padding: "10px 14px", borderTop: "1px solid var(--color-hairline)", position: "relative" }}>
            {completions && completions.options.length > 0 ? (
              <div
                style={{
                  ...CARD,
                  position: "absolute",
                  left: 14,
                  bottom: "100%",
                  marginBottom: 4,
                  zIndex: 10,
                  padding: 4,
                  display: "flex",
                  flexDirection: "column",
                  minWidth: 180,
                  maxHeight: 180,
                  overflowY: "auto",
                }}
              >
                {completions.options.map((m, i) => (
                  <div
                    key={m.id}
                    onMouseEnter={() => setHi(i)}
                    onClick={() => pickCompletion(m)}
                    style={{
                      display: "flex",
                      alignItems: "center",
                      gap: 6,
                      padding: "5px 8px",
                      borderRadius: 7,
                      cursor: "pointer",
                      background: i === hi ? "var(--color-inset)" : "transparent",
                      color: "var(--color-ink)",
                      fontSize: 13,
                    }}
                  >
                    <AtSign size={12} aria-hidden />
                    <span style={{ fontWeight: 600 }}>{m.name}</span>
                    <span style={{ fontSize: 11, color: "var(--color-ink-tertiary)" }}>{m.id}</span>
                  </div>
                ))}
              </div>
            ) : null}
            <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
              <input
                value={input}
                onChange={(e) => {
                  setInput(e.target.value);
                  setHi(0);
                }}
                onKeyDown={onInputKey}
                placeholder={`发到群 · 打 @ 定向到成员（空格关闭补全）`}
                disabled={sending}
                style={{
                  flex: 1,
                  border: "1px solid var(--color-hairline)",
                  borderRadius: 9,
                  background: "var(--color-inset)",
                  color: "var(--color-ink)",
                  fontSize: 13,
                  padding: "8px 10px",
                  outline: "none",
                  fontFamily: "inherit",
                }}
              />
              <button
                onClick={() => void send()}
                disabled={!input.trim() || sending}
                aria-label="发送群消息"
                title="发送（后端自动 @ 路由）"
                style={{
                  border: "1px solid var(--color-accent)",
                  borderRadius: 9,
                  background: "transparent",
                  color: "var(--color-accent)",
                  cursor: "pointer",
                  display: "inline-flex",
                  padding: 8,
                  opacity: !input.trim() || sending ? 0.45 : 1,
                }}
              >
                <Send size={14} />
              </button>
            </div>
            {echo ? <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", marginTop: 6 }}>{echo}</div> : null}
          </div>
      </div>
    </div>
  );
}
