/**
 * ProviderHealthChip — M1.7 provider 健康灯（设计稿 §5 AnalyticsRow 的轻量等价物）。
 *
 * 数据 = GET /api/providers/health（session_adapter 薄路由）→ log_llm_call 落账的
 * llm_latency.jsonl 按 model 分桶（本 build 无 per-provider 闸/队列：inflight =
 * 本进程在飞 agent 回合数近似，queue_depth 如实为 0）。
 * 灯色：窗口内有成功 = 绿；窗口内有调用但零成功 = 黄；无数据 = 灰。
 * 样式只用 OMB 设计 token（styles.css 皮肤体系）。
 */
import type { XlbProviderHealth } from "./xlb-api";

export function ProviderHealthChip({ data }: { data: XlbProviderHealth | null }) {
  if (!data || data.providers.length === 0) {
    return (
      <span
        title="LLM 健康：近 3 分钟无调用记录"
        style={{
          display: "inline-flex",
          alignItems: "center",
          gap: 4,
          fontSize: 11,
          color: "var(--color-ink-tertiary)",
          border: "1px solid var(--color-hairline)",
          borderRadius: 999,
          padding: "2px 8px",
        }}
      >
        <span style={{ width: 7, height: 7, borderRadius: 999, background: "var(--color-ink-tertiary)", display: "inline-block" }} />
        无数据
      </span>
    );
  }

  const anyOk = data.providers.some((p) => p.success_3min > 0);
  const tone = anyOk ? "var(--color-success)" : "var(--color-warning)";
  const detail = data.providers
    .map(
      (p) =>
        `${p.provider}：近 3 分钟成功 ${p.success_3min}，近 60s 请求 ${p.rpm_eff}，在飞 ${p.inflight}，队列 ${p.queue_depth}`,
    )
    .join("\n");

  return (
    <span
      title={detail}
      aria-label={`LLM 健康：${data.providers.length} 个 provider`}
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 4,
        fontSize: 11,
        color: "var(--color-ink-secondary)",
        border: "1px solid var(--color-hairline)",
        borderRadius: 999,
        padding: "2px 8px",
      }}
    >
      <span style={{ width: 7, height: 7, borderRadius: 999, background: tone, display: "inline-block" }} />
      LLM ×{data.providers.length}
    </span>
  );
}
