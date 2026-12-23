// The renderer's JSON request helper. A Cloud home that went to sleep is never woken by a background poll
// (src/lib/cloud-power.ts).
import { asleepAnswer, BACKGROUND_HEADER, cloudAsleep, markCloudAsleep, markCloudAwake } from "../lib/cloud-power";

export class ApiError extends Error {
  readonly status: number;
  readonly body?: Record<string, unknown>;
  constructor(message: string, status: number, body?: Record<string, unknown>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

/** `background`: a poll nobody asked for just now. It never wakes a Cloud home that went to sleep (it is refused here
 * instead, src/lib/cloud-power.ts) and the home doesn't count it as someone using it. Anything else wakes it. */
export async function api<T = any>(path: string, init?: RequestInit & { timeoutMs?: number; background?: boolean }): Promise<T> {
  const { timeoutMs, signal, background, headers, ...rest } = init ?? {};
  if (cloudAsleep()) {
    if (background) throw new ApiError("My Cloud is asleep", 503, { error: "asleep" });
    markCloudAwake();
  }
  const sent = new Headers(headers ?? { "content-type": "application/json" });
  if (background) sent.set(BACKGROUND_HEADER, "1");
  const res = await fetch(path, {
    ...rest,
    headers: sent,
    signal: (() => {
      // 当未显式配置 timeoutMs 时，直接使用传入的 signal，避免不必要的 AbortSignal.timeout 调用
      if (timeoutMs === undefined) {
        return signal;
      }
      // 确保 timeout signal 在 any([]) 创建之前就准备好
      // 这样可以避免 timeout 和原始 signal 之间的竞态条件
      const ourTimeout = AbortSignal.timeout(timeoutMs);
      if (signal) {
        return AbortSignal.any([signal, ourTimeout]);
      }
      return ourTimeout;
    })(),
  });
  if (asleepAnswer(res)) markCloudAsleep();
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const error = body?.error;
    const message = typeof error === "string" ? error : typeof error?.message === "string" ? error.message : `${res.status} ${res.statusText}`;
    throw new ApiError(message, res.status, body);
  }
  return body;
}
