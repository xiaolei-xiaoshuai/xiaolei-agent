/** Sentry error tracking for the renderer process (web + Electron preload).
 *  Captures: JS errors, Promise rejections, React error boundaries, performance.
 *  DSN comes from VITE_SENTRY_DSN env var (build-time) or runtime config. */

import * as Sentry from "@sentry/react";
import { browserTracingIntegration, replayIntegration } from "@sentry/react";

export function initSentryRenderer(): void {
  const dsn = import.meta.env.VITE_SENTRY_DSN;
  const env = import.meta.env.MODE || "development";

  if (!dsn) {
    console.warn("[Sentry] VITE_SENTRY_DSN not set — error tracking disabled");
    return;
  }

  Sentry.init({
    dsn,
    environment: env,
    release: import.meta.env.VITE_APP_VERSION ?? "unknown",

    // Performance monitoring
    tracesSampleRate: env === "production" ? 0.1 : 1.0,
    profilesSampleRate: env === "production" ? 0.1 : 1.0,

    // React error boundary support
    integrations: [
      browserTracingIntegration({ router: undefined }), // SPA, no router needed
      replayIntegration({
        maskAllText: true,
        blockAllMedia: true,
      }),
    ],

    // Filter sensitive data before sending
    beforeSend(event, hint) {
      // Don't send DevTools console noise
      if (event.exception?.values?.[0]?.stacktrace?.frames) {
        const frames = event.exception.values[0].stacktrace.frames;
        const isDevTools = frames.some(
          (f) => f.filename?.includes("devtools") || f.function?.includes("console")
        );
        if (isDevTools) return null;
      }
      return event;
    },

    // Ignore common noise
    ignoreErrors: [
      "ResizeObserver loop limit exceeded",
      "Non-Error promise rejection captured",
      "Script error.", // Cross-origin script error (no details available)
      /^Network Error$/, // Generic network error
    ],
  });

  console.log(`[Sentry] Initialized (env: ${env})`);
}

/** Manually capture an exception with extra context */
export function captureException(error: unknown, context?: Record<string, unknown>): string {
  return Sentry.captureException(error, { extra: context });
}

/** Add breadcrumb for user actions / async flows */
export function addBreadcrumb(
  category: string,
  message: string,
  data?: Record<string, unknown>,
  level: Sentry.SeverityLevel = "info"
): void {
  Sentry.addBreadcrumb({ category, message, data, level });
}

/** Set user context (id, email, etc.) */
export function setSentryUser(user: { id: string; email?: string; username?: string } | null): void {
  Sentry.setUser(user);
}

/** Set custom tags */
export function setSentryTag(key: string, value: string): void {
  Sentry.setTag(key, value);
}

/** Performance: start a transaction/span */
export function startTransaction(name: string, op: string): Sentry.Span | undefined {
  return Sentry.startInactiveSpan({ name, op });
}