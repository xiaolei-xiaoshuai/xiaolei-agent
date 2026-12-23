/**
 * McpView — MCP 服务器管理（2026-12-06 P0：只读 → 可添加/删除/启停/连接）。
 *
 * 数据源：
 * - 已配置列表 = GET /api/extensions/mcp（历史 yml ∪ 插件 ∪ 网页端用户态配置）
 * - 网页端用户态 = GET/POST/DELETE /api/mcp-admin/servers（~/.xiaolei/mcp_web_servers.json）
 * - 连接/断开 = POST /api/mcp-admin/servers/{name}/connect|disconnect（真生效）
 */
import { useCallback, useState } from "react";
import { Plus, RefreshCw, Server, Trash2, Unplug, Plug, Ban, CheckCircle2 } from "lucide-react";
import type { XlbMcpServerRow, XlbSessionApi } from "../xlb-api";
import { CARD, Badge, EmptyState, LoadingCards, SectionTitle } from "./ViewKit";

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

export function McpView({
  servers, loading, note, api, onChanged,
}: {
  servers: XlbMcpServerRow[];
  loading: boolean;
  note?: string;
  api: XlbSessionApi;
  onChanged?: () => void;
}) {
  const [localNote, setLocalNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  const [name, setName] = useState("");
  const [transport, setTransport] = useState<"stdio" | "http">("stdio");
  const [command, setCommand] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");

  const refresh = useCallback(() => onChanged?.(), [onChanged]);

  const add = async () => {
    if (!name.trim()) return;
    if (transport === "stdio" && !command.trim()) return;
    if (transport === "http" && !url.trim()) return;
    setBusy(true); setLocalNote(null);
    try {
      await api.addMcpServer({
        name: name.trim(), transport,
        command: transport === "stdio" ? command.trim() : undefined,
        url: transport === "http" ? url.trim() : undefined,
        description: description.trim(),
      });
      setName(""); setCommand(""); setUrl(""); setDescription(""); setFormOpen(false);
      setLocalNote(`已添加 MCP 服务器 ${name.trim()}，重开会话后工具生效`);
      refresh();
    } catch (e) { setLocalNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const remove = async (s: XlbMcpServerRow) => {
    if (!s.source?.startsWith("web")) {
      setLocalNote(`「${s.name}」来自 ${s.source ?? "历史配置"}，网页端不能删除（请用 /mcp register 或改对应插件）`);
      return;
    }
    setBusy(true); setLocalNote(null);
    try {
      await api.removeMcpServer(s.name);
      setLocalNote(`已删除 ${s.name}`);
      refresh();
    } catch (e) { setLocalNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const toggleEnable = async (s: XlbMcpServerRow) => {
    if (!s.source?.startsWith("web")) { setLocalNote("仅网页端添加的 MCP 可启停"); return; }
    setBusy(true);
    try {
      await api.patchMcpServer(s.name, { enabled: !(s.enabled ?? true) });
      refresh();
    } catch (e) { setLocalNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const connect = async (s: XlbMcpServerRow) => {
    setBusy(true); setLocalNote(null);
    try {
      await api.connectMcpServer(s.name);
      setLocalNote(`已连接 ${s.name}`);
      refresh();
    } catch (e) { setLocalNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const disconnect = async (s: XlbMcpServerRow) => {
    setBusy(true);
    try { await api.disconnectMcpServer(s.name); refresh(); }
    catch (e) { setLocalNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const isManaged = (s: XlbMcpServerRow) => s.source?.startsWith("web");

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <SectionTitle icon={<Server size={16} />} title="MCP 服务"
        meta={`${servers.length} 个 · 配置 ∪ 插件 ∪ 网页端添加`} />

      <div style={{ display: "flex", gap: 8 }}>
        <button type="button" onClick={() => setFormOpen((v) => !v)} style={BTN_PRIMARY}>
          <Plus size={13} style={{ verticalAlign: -2, marginRight: 4 }} />添加 MCP 服务器
        </button>
        <button type="button" onClick={refresh} disabled={busy} style={BTN}>
          <RefreshCw size={13} style={{ verticalAlign: -2, marginRight: 4 }} />刷新
        </button>
      </div>

      {localNote ?? note ? (
        <div style={{ fontSize: 12, color: "var(--color-accent)", padding: "6px 10px", border: "1px solid var(--color-hairline)", borderRadius: 8 }}>
          {localNote ?? note}
        </div>
      ) : null}

      {formOpen ? (
        <section style={{ ...CARD, padding: "12px 14px" }}>
          <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}>添加 MCP 服务器（stdio / http）</div>
          <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8 }}>
            <label style={{ fontSize: 11, color: "var(--color-ink-secondary)" }}>名字<input value={name} onChange={(e) => setName(e.target.value)} placeholder="例如：my-mcp" style={INPUT} /></label>
            <label style={{ fontSize: 11, color: "var(--color-ink-secondary)" }}>协议
              <select value={transport} onChange={(e) => setTransport(e.target.value as "stdio" | "http")} style={INPUT}>
                <option value="stdio">stdio（本地命令）</option>
                <option value="http">http（远程服务）</option>
              </select>
            </label>
            {transport === "stdio" ? (
              <label style={{ fontSize: 11, color: "var(--color-ink-secondary)", gridColumn: "1 / -1" }}>启动命令<input value={command} onChange={(e) => setCommand(e.target.value)} placeholder="python3 mcp/my_mcp_server.py" style={INPUT} /></label>
            ) : (
              <label style={{ fontSize: 11, color: "var(--color-ink-secondary)", gridColumn: "1 / -1" }}>地址<input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="http://127.0.0.1:9000/mcp" style={INPUT} /></label>
            )}
            <label style={{ fontSize: 11, color: "var(--color-ink-secondary)", gridColumn: "1 / -1" }}>描述（可选）<input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="这个 MCP 干什么" style={INPUT} /></label>
          </div>
          <button type="button" onClick={() => void add()} disabled={busy || !name.trim()} style={{ ...BTN_PRIMARY, marginTop: 10 }}>添加</button>
        </section>
      ) : null}

      {loading ? (
        <LoadingCards count={4} />
      ) : servers.length === 0 ? (
        <EmptyState text="暂无 MCP 配置" sub="可以在上面添加一个 stdio 或 http MCP 服务器" />
      ) : (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(320px, 1fr))", gap: 10 }}>
          {servers.map((s) => (
            <div key={s.name} className="xlb-card-hover" style={{ ...CARD, padding: "12px 14px" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                <div style={{ fontSize: 14, fontWeight: 600, color: "var(--color-ink)", flex: 1, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {s.name}
                </div>
                <Badge tone={s.connected === null ? "default" : s.connected ? "ok" : "default"}>
                  {s.connected === null ? "未知" : s.connected ? "已连接" : "未连接"}
                </Badge>
              </div>
              <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginTop: 6 }}>
                {s.command ? <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 11.5 }}>{s.command}</code> : <code style={{ fontFamily: "ui-monospace, monospace", fontSize: 11.5 }}>{s.url ?? ""}</code>}
              </div>
              {s.description ? <div style={{ fontSize: 11.5, color: "var(--color-ink-tertiary)", marginTop: 4 }}>{s.description}</div> : null}
              <div style={{ display: "flex", gap: 6, marginTop: 8, alignItems: "center", flexWrap: "wrap" }}>
                <Badge>{s.transport}</Badge>
                <Badge tone={isManaged(s) ? "ok" : "default"}>{s.source ?? "config"}</Badge>
                {isManaged(s) ? <Badge tone={s.enabled === false ? "default" : "ok"}>{s.enabled === false ? "已停用" : "已启用"}</Badge> : null}
                {typeof s.tool_count === "number" ? <Badge>{s.tool_count} 工具</Badge> : null}
              </div>
              <div style={{ display: "flex", gap: 6, marginTop: 10 }}>
                <button type="button" onClick={() => void connect(s)} disabled={busy} style={BTN} title="连接使工具生效"><Plug size={12} style={{ verticalAlign: -2, marginRight: 3 }} />连接</button>
                <button type="button" onClick={() => void disconnect(s)} disabled={busy} style={BTN} title="断开"><Unplug size={12} style={{ verticalAlign: -2, marginRight: 3 }} />断开</button>
                {isManaged(s) ? (
                  <>
                    <button type="button" onClick={() => void toggleEnable(s)} disabled={busy} style={BTN} title="启用/停用">
                      {s.enabled === false ? <CheckCircle2 size={12} style={{ verticalAlign: -2, marginRight: 3 }} /> : <Ban size={12} style={{ verticalAlign: -2, marginRight: 3 }} />}
                      {s.enabled === false ? "启用" : "停用"}
                    </button>
                    <button type="button" onClick={() => void remove(s)} disabled={busy} style={{ ...BTN, marginLeft: "auto", color: "var(--color-danger)" }} title="删除"><Trash2 size={12} /></button>
                  </>
                ) : null}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
