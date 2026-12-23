/**
 * XiaoleiView — ~/.xiaolei 统一数据面板（2026-12-06 P0）。
 *
 * 网页端全面融入 CLI/桌面端共用的用户态数据目录：
 * - 模型选择（与 CLI /model 同入口：model_selection.json + app_config.json）
 * - 用户画像 facts/preferences（可写）
 * - 全部数据域浏览（skills/plugins/todos/plans/workflows/goals/notes/memory/sessions…）
 * - 文件内容预览（截断 20KB）
 * - env 只列键名（不回传密钥）
 * 所有数据走 /api/xiaolei/*，单一来源 = core.paths.state_dir()。
 */
import { useCallback, useEffect, useState } from "react";
import { Database, FileText, FolderOpen, KeyRound, RefreshCw, Save, User } from "lucide-react";
import type { XlbSessionApi } from "../xlb-api";
import { CARD, Badge, SectionTitle } from "./ViewKit";

const BTN: React.CSSProperties = {
  border: "1px solid var(--color-hairline)", borderRadius: 8, padding: "5px 10px",
  background: "transparent", color: "var(--color-ink-secondary)", fontSize: 12, cursor: "pointer",
};
const BTN_PRIMARY: React.CSSProperties = {
  ...BTN, background: "var(--color-accent)", color: "white", borderColor: "var(--color-accent)",
};
const INPUT: React.CSSProperties = {
  width: "100%", borderRadius: 8, border: "1px solid var(--color-hairline)",
  background: "var(--color-inset)", padding: "7px 10px", fontSize: 12.5, color: "var(--color-ink)",
};

type Overview = {
  root: string;
  dirs: Record<string, { count: number; mtime: number }>;
  files: Record<string, { exists: boolean; mtime: number }>;
  ts: number;
};

export function XiaoleiView({ api }: { api: XlbSessionApi }) {
  const [ov, setOv] = useState<Overview | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [sel, setSel] = useState({ model: "", provider: "", display: "default" });
  const [modelDraft, setModelDraft] = useState("");
  const [profiles, setProfiles] = useState<Array<{ user_id: string; name: string | null; facts: number; preferences: number; file: string }>>([]);
  const [envKeys, setEnvKeys] = useState<string[]>([]);
  const [activeDomain, setActiveDomain] = useState<string>("todos");
  const [domainItems, setDomainItems] = useState<Array<{ name: string; is_dir: boolean; size: number; mtime: number }>>([]);
  const [fileContent, setFileContent] = useState<{ name: string; content: string; truncated: boolean } | null>(null);
  const [factDraft, setFactDraft] = useState("");
  const [factUser, setFactUser] = useState("default_user");

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const [o, s, p, e] = await Promise.all([
        api.xlbOverview(), api.xlbModelSelection(), api.xlbProfiles(), api.xlbEnvKeys(),
      ]);
      setOv(o); setSel(s); setModelDraft(s.model); setProfiles(p.profiles); setEnvKeys(e.keys);
      setNote(null);
    } catch (err) { setNote(err instanceof Error ? err.message : String(err)); }
    finally { setBusy(false); }
  }, [api]);

  useEffect(() => { void load(); }, [load]);

  const loadDomain = useCallback(async (name: string) => {
    setActiveDomain(name); setFileContent(null);
    try {
      const r = await api.xlbDomain(name);
      setDomainItems(r.items);
    } catch (err) { setNote(err instanceof Error ? err.message : String(err)); }
  }, [api]);

  useEffect(() => { if (activeDomain) void loadDomain(activeDomain); }, [activeDomain, loadDomain]);

  const saveModel = async () => {
    if (!modelDraft.trim()) return;
    setBusy(true); setNote(null);
    try {
      const r = await api.setXlbModelSelection(modelDraft.trim());
      setSel(r); setModelDraft(r.model);
      setNote(`已切到 ${r.model}（provider=${r.provider}），CLI/桌面端下次调用即刻生效`);
    } catch (err) { setNote(err instanceof Error ? err.message : String(err)); }
    finally { setBusy(false); }
  };

  const addFact = async () => {
    if (!factDraft.trim()) return;
    setBusy(true); setNote(null);
    try {
      const r = await api.xlbAddFact(factUser, factDraft.trim());
      setNote(`已写入 ${factUser} 画像（现 ${r.facts} 条 facts）`);
      setFactDraft("");
      await load();
    } catch (err) { setNote(err instanceof Error ? err.message : String(err)); }
    finally { setBusy(false); }
  };

  const preview = async (filename: string) => {
    try { setFileContent(await api.xlbFile(activeDomain, filename)); }
    catch (err) { setNote(err instanceof Error ? err.message : String(err)); }
  };

  const domains = ov ? Object.entries(ov.dirs).filter(([, v]) => v.count > 0) : [];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <SectionTitle icon={<Database size={16} />} title="~/.xiaolei 数据中心"
        meta={ov ? `${ov.root} · ${domains.length} 个数据域` : "加载中"} />

      <div style={{ display: "flex", gap: 8 }}>
        <button type="button" onClick={() => void load()} disabled={busy} style={BTN}>
          <RefreshCw size={13} style={{ verticalAlign: -2, marginRight: 4 }} />刷新
        </button>
      </div>
      {note ? <div style={{ fontSize: 12, color: "var(--color-accent)", padding: "6px 10px", border: "1px solid var(--color-hairline)", borderRadius: 8 }}>{note}</div> : null}

      {/* 模型选择（统一入口） */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}>
          <Save size={14} style={{ verticalAlign: -2, marginRight: 5 }} />模型选择（与 CLI /model 同一入口）
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input value={modelDraft} onChange={(e) => setModelDraft(e.target.value)} placeholder="模型名，如 agnes-3.0-flash" style={{ ...INPUT, flex: 1 }} />
          <button type="button" onClick={() => void saveModel()} disabled={busy || !modelDraft.trim()} style={BTN_PRIMARY}>保存</button>
        </div>
        <div style={{ fontSize: 11.5, color: "var(--color-ink-tertiary)", marginTop: 6 }}>
          当前: <code>{sel.display}</code> · provider: <code>{sel.provider || "自动推断"}</code>
          （同时写 <code>model_selection.json</code> + <code>config/app_config.json</code>）
        </div>
      </section>

      {/* 画像 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><User size={14} style={{ verticalAlign: -2, marginRight: 5 }} />用户画像（facts / preferences）</div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 10 }}>
          {profiles.map((p) => (
            <span key={p.user_id} style={{ border: "1px solid var(--color-hairline)", borderRadius: 12, padding: "3px 9px", fontSize: 11.5 }}>
              {p.name || p.user_id} · {p.facts} facts · {p.preferences} prefs
            </span>
          ))}
        </div>
        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input value={factUser} onChange={(e) => setFactUser(e.target.value)} style={{ ...INPUT, width: 130 }} placeholder="user_id" />
          <input value={factDraft} onChange={(e) => setFactDraft(e.target.value)} style={{ ...INPUT, flex: 1 }} placeholder="新增一条 fact…" />
          <button type="button" onClick={() => void addFact()} disabled={busy || !factDraft.trim()} style={BTN}>写入</button>
        </div>
      </section>

      {/* 数据域浏览 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><FolderOpen size={14} style={{ verticalAlign: -2, marginRight: 5 }} />数据域浏览</div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 10 }}>
          {domains.map(([name, v]) => (
            <button key={name} type="button" onClick={() => void loadDomain(name)}
              style={{ ...BTN, padding: "3px 9px", borderRadius: 12, borderColor: name === activeDomain ? "var(--color-accent)" : undefined }}>
              {name} <Badge>{v.count}</Badge>
            </button>
          ))}
        </div>
        <div style={{ fontSize: 12, display: "flex", flexDirection: "column", gap: 4 }}>
          {domainItems.length === 0 ? <span style={{ color: "var(--color-ink-tertiary)" }}>（空）</span> : domainItems.map((it) => (
            <button key={it.name} type="button" onClick={() => void preview(it.name)}
              style={{ display: "flex", gap: 8, alignItems: "center", border: "1px solid var(--color-hairline)", borderRadius: 6, padding: "4px 8px", background: "transparent", color: "var(--color-ink-secondary)", cursor: "pointer", textAlign: "left" }}>
              <FileText size={12} /><span style={{ flex: 1 }}>{it.name}</span>
              <span style={{ fontSize: 10, opacity: 0.7 }}>{it.size}B</span>
            </button>
          ))}
        </div>
        {fileContent ? (
          <pre style={{ marginTop: 10, padding: 10, background: "var(--color-inset)", borderRadius: 8, fontSize: 11, maxHeight: 220, overflow: "auto", whiteSpace: "pre-wrap" }}>
            {fileContent.content}{fileContent.truncated ? "\n…（已截断）" : ""}
          </pre>
        ) : null}
      </section>

      {/* env 键名 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><KeyRound size={14} style={{ verticalAlign: -2, marginRight: 5 }} />环境变量（仅键名，不显示值）</div>
        <div style={{ display: "flex", flexWrap: "wrap", gap: 5 }}>
          {envKeys.length === 0 ? <span style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>（无）</span> : envKeys.map((k) => (
            <code key={k} style={{ fontSize: 11, border: "1px solid var(--color-hairline)", borderRadius: 8, padding: "2px 7px" }}>{k}</code>
          ))}
        </div>
      </section>
    </div>
  );
}
