/** Sentry error tracking for the Electron main process.
 *  Captures: uncaught exceptions, unhandled rejections, IPC errors, process crashes.
 *  DSN comes from process.env.SENTRY_DSN or VITE_SENTRY_DSN.
 *
 *  Usage (in main.mjs):
 *    import { initSentryMain } from "./sentry-integration.mjs";
 *    initSentryMain({ app, electronVersion: process.versions.electron });
 */

import * as Sentry from "@sentry/electron/main";

let _sentryInitialized = false;

export function initSentryMain({ app, electronVersion, isProduction } = {}) {
  const dsn =
    process.env.SENTRY_DSN ??
    process.env.VITE_SENTRY_DSN ??
    null;

  if (!dsn) {
    console.log("[Sentry] No DSN configured — error tracking disabled");
    return;
  }

  const env = process.env.NODE_ENV ?? "development";
  const release = process.env.VITE_APP_VERSION ?? `electron-${electronVersion}`;

  Sentry.init({
    dsn,
    environment: env,
    release,

    // Performance monitoring
    tracesSampleRate: isProduction ? 0.1 : 1.0,

    // Integrations for Electron main process
    integrations: [
      Sentry.electronIntegration(),
      // Catch crashes before they bring down the app
      Sentry.onUnhandledRejectionIntegration(),
      Sentry.onUncaughtExceptionIntegration(),
    ],

    beforeSend(event, hint) {
      // Redact paths that may contain sensitive info
      if (event.exception?.values?.[0]?.stacktrace?.frames) {
        for (const frame of event.exception.values[0].stacktrace.frames) {
          if (frame.filename) {
            frame.filename = frame.filename.replace(/\/Users\/[^/]+/, "/Users/[REDACTED]");
          }
        }
      }
      return event;
    },

    ignoreErrors: [
      "ResizeObserver loop limit exceeded",
      "Non-Error promise rejection captured",
      "Script error.",
      /^Network Error$/,
      // Common Electron lifecycle noise
      "Object has been destroyed",
      "BrowserWindow is destroyed",
      "Render frame was disposed",
    ],
  });

  _sentryInitialized = true;

  // Capture app lifecycle events as breadcrumbs
  if (app) {
    app.on("will-quit", () => {
      Sentry.captureMessage(`App quitting (version: ${app.getVersion()})`, "info");
      // Flush events before exit
      Sentry.flush(2000);
    });
  }

  console.log(`[Sentry] Main process initialized (env: ${env}, release: ${release})`);
}

/** Capture an exception in main process */
export function captureExceptionMain(error, context) {
  if (!_sentryInitialized) return null;
  return Sentry.captureException(error, { extra: context });
}

/** Add a breadcrumb in main process */
export function addBreadcrumbMain(category, message, data, level = "info") {
  if (!_sentryInitialized) return;
  Sentry.addBreadcrumb({ category, message, data, level });
}

/** Set user context in main process */
export function setUserMain(user) {
  if (!_sentryInitialized) return;
  Sentry.setUser(user);
}