/**
 * DevicesView — 跨设备/多服务器面板（2026-12-06 P0）。
 *
 * 把已落地的 S1/S2/S3 service（mDNS 宣告 / 配对码 / bot 包）接到网页端：
 * - 本机 LAN 地址（手机同 WiFi 靠 mDNS 发现，手填地址也可）
 * - 添加服务器：输入对端 URL + 对端下发的 8 位配对码 + device_id → 换 token 登记
 * - 下发配对码：本端作为被添加方，给对端一个 30s 有效码
 * - 已配对设备（脱敏）
 * - bot 包导出/导入（跨机搬带，token 脱敏）
 */
import { useCallback, useEffect, useState } from "react";
import { Link2, Monitor, Package, Plus, RefreshCw, Server, Trash2 } from "lucide-react";
import type { XlbDeviceRow, XlbDeviceStatus, XlbServerRow, XlbSessionApi } from "../xlb-api";
import { CARD, SectionTitle } from "./ViewKit";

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

export function DevicesView({ api }: { api: XlbSessionApi }) {
  const [status, setStatus] = useState<XlbDeviceStatus | null>(null);
  const [servers, setServers] = useState<XlbServerRow[]>([]);
  const [devices, setDevices] = useState<XlbDeviceRow[]>([]);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // 添加服务器表单
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [code, setCode] = useState("");
  const [deviceId, setDeviceId] = useState("");
  // 下发配对码
  const [issuedCode, setIssuedCode] = useState<string | null>(null);
  const [issueDeviceId, setIssueDeviceId] = useState("");

  const load = useCallback(async () => {
    setBusy(true);
    try {
      const [s, v, d] = await Promise.all([api.deviceStatus(), api.listServers(), api.listDevices()]);
      setStatus(s); setServers(v); setDevices(d.devices); setNote(null);
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }, [api]);

  useEffect(() => { void load(); }, [load]);

  const addServer = async () => {
    if (!name.trim() || !url.trim() || !code.trim() || !deviceId.trim()) return;
    setBusy(true); setNote(null);
    try {
      const row = await api.addServer({ name: name.trim(), url: url.trim(), code: code.trim(), device_id: deviceId.trim() });
      setServers((cur) => [...cur.filter((x) => x.id !== row.id), row]);
      setName(""); setUrl(""); setCode(""); setDeviceId("");
      setNote(`已添加 ${row.name}（本次 token: ${row.token_redacted}，仅本次会话可见）`);
    } catch (e) {
      setNote(e instanceof Error ? e.message : String(e));
    } finally { setBusy(false); }
  };

  const remove = async (id: string) => {
    try { await api.removeServer(id); setServers((cur) => cur.filter((x) => x.id !== id)); }
    catch (e) { setNote(e instanceof Error ? e.message : String(e)); }
  };

  const issue = async () => {
    if (!issueDeviceId.trim()) return;
    setBusy(true); setNote(null);
    try {
      const r = await api.issuePairingCode(issueDeviceId.trim());
      setIssuedCode(r.code);
      setNote(`配对码已下发（30 秒有效），把它和你的 device_id 给对端`);
    } catch (e) { setNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  const exportPkg = async () => {
    setBusy(true); setNote(null);
    try {
      const r = await api.exportBotPackage();
      setNote(`bot 包已导出: ${r.path}（${r.size} 字节，token 已脱敏）`);
    } catch (e) { setNote(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14, padding: 4 }}>
      <SectionTitle icon={<Server size={16} />} title="设备 / 服务器"
        meta={`${servers.length} 个服务器 · ${devices.length} 个已配对设备`} />

      {note ? <div style={{ fontSize: 12, color: "var(--color-accent)", padding: "6px 10px", border: "1px solid var(--color-hairline)", borderRadius: 8 }}>{note}</div> : null}
      <button type="button" onClick={() => void load()} disabled={busy} style={{ ...BTN, alignSelf: "flex-start" }}>
        <RefreshCw size={13} style={{ verticalAlign: -2, marginRight: 4 }} />刷新
      </button>

      {/* 本机 / 局域网 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><Monitor size={14} style={{ verticalAlign: -2, marginRight: 5 }} />本机（手机同 WiFi 可发现）</div>
        <div style={{ fontSize: 12, color: "var(--color-ink-secondary)" }}>
          服务名: <code>{status?.service_name ?? "—"}</code> · 类型: <code>{status?.service_type ?? "_xiaolei._tcp"}</code>
        </div>
        <div style={{ fontSize: 12, color: "var(--color-ink-secondary)", marginTop: 4 }}>
          LAN 地址: {status?.lan_addresses?.length ? status.lan_addresses.map((a) => <code key={a} style={{ marginRight: 6 }}>{a}</code>) : "（当前无 LAN 地址，可手填服务器地址）"}
        </div>
        {status?.lan_url ? <div style={{ fontSize: 12, marginTop: 6 }}>局域网访问: <code>{status.lan_url}</code></div> : null}
      </section>

      {/* 已添加服务器 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><Link2 size={14} style={{ verticalAlign: -2, marginRight: 5 }} />已添加的服务器</div>
        {servers.length === 0 ? <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>还没有添加服务器</div> : (
          <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            {servers.map((s) => (
              <div key={s.id} style={{ display: "flex", alignItems: "center", gap: 8, padding: "6px 8px", border: "1px solid var(--color-hairline)", borderRadius: 8 }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 12.5, fontWeight: 600 }}>{s.name}</div>
                  <div style={{ fontSize: 11, color: "var(--color-ink-tertiary)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {s.url} · {s.device_id} · {s.token_redacted}
                  </div>
                </div>
                <button type="button" aria-label={`删除 ${s.name}`} onClick={() => void remove(s.id)} style={{ ...BTN, padding: "4px 8px", color: "var(--color-danger)" }}><Trash2 size={13} /></button>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* 添加服务器 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><Plus size={14} style={{ verticalAlign: -2, marginRight: 5 }} />添加服务器（用对端下发的配对码）</div>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 8 }}>
          <label style={{ fontSize: 11, color: "var(--color-ink-secondary)" }}>名字<input value={name} onChange={(e) => setName(e.target.value)} placeholder="例如：家里的小雷" style={INPUT} /></label>
          <label style={{ fontSize: 11, color: "var(--color-ink-secondary)" }}>device_id<input value={deviceId} onChange={(e) => setDeviceId(e.target.value)} placeholder="对端的设备 ID" style={INPUT} /></label>
          <label style={{ fontSize: 11, color: "var(--color-ink-secondary)", gridColumn: "1 / -1" }}>地址<input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="http://192.168.1.10:8801" style={INPUT} /></label>
          <label style={{ fontSize: 11, color: "var(--color-ink-secondary)", gridColumn: "1 / -1" }}>配对码（8 位，30 秒内）<input value={code} onChange={(e) => setCode(e.target.value)} placeholder="对端网页点「下发配对码」得到" style={INPUT} /></label>
        </div>
        <button type="button" onClick={() => void addServer()} disabled={busy || !name.trim() || !url.trim() || !code.trim() || !deviceId.trim()} style={{ ...BTN_PRIMARY, marginTop: 10 }}>添加</button>
      </section>

      {/* 下发配对码 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}>下发配对码（让别的设备添加本机）</div>
        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <input value={issueDeviceId} onChange={(e) => setIssueDeviceId(e.target.value)} placeholder="对端 device_id" style={{ ...INPUT, flex: 1 }} />
          <button type="button" onClick={() => void issue()} disabled={busy || !issueDeviceId.trim()} style={BTN_PRIMARY}>下发</button>
        </div>
        {issuedCode ? <div style={{ marginTop: 10, fontSize: 20, fontWeight: 700, letterSpacing: 4, color: "var(--color-accent)" }}>{issuedCode}</div> : null}
      </section>

      {/* 设备列表 + bot 包 */}
      <section style={{ ...CARD, padding: "12px 14px" }}>
        <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 8 }}><Package size={14} style={{ verticalAlign: -2, marginRight: 5 }} />已配对设备 / bot 包</div>
        {devices.length === 0 ? <div style={{ fontSize: 12, color: "var(--color-ink-tertiary)" }}>暂无已配对设备</div> : (
          <div style={{ fontSize: 12, display: "flex", flexWrap: "wrap", gap: 6, marginBottom: 10 }}>
            {devices.map((d) => <span key={d.device_id + d.token_hash} style={{ border: "1px solid var(--color-hairline)", borderRadius: 12, padding: "2px 8px" }}>{d.device_id} · {d.redacted_token}</span>)}
          </div>
        )}
        <button type="button" onClick={() => void exportPkg()} disabled={busy} style={BTN}>导出 bot 包（token 脱敏）</button>
      </section>
    </div>
  );
}
