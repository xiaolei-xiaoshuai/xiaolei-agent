import { defineConfig, devices } from "@playwright/test";

/**
 * Playwright E2E test configuration for the OMB web frontend.
 * Run with: pnpm exec playwright test
 * Run with UI: pnpm exec playwright test --ui
 * Debug: pnpm exec playwright test --debug
 */
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,

  // HTML reporter for CI, list reporter locally
  reporter: process.env.CI ? "html" : "list",

  // Use webServer to start dev server for tests
  webServer: {
    command: "pnpm run dev",
    url: "http://localhost:5173",
    reuseExistingServer: !process.env.CI,
    timeout: 120000,
  },

  // Global setup/teardown
  globalSetup: "./e2e/global-setup.ts",
  globalTeardown: "./e2e/global-teardown.ts",

  // Shared test configuration
  use: {
    baseURL: "http://localhost:5173",
    trace: "on-first-retry",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },

  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
    // Electron app testing - requires @playwright/experimental-electron
    {
      name: "electron",
      use: { ...devices["Desktop Chrome"] },
    },
    // Mobile viewport tests
    {
      name: "mobile-chrome",
      use: { ...devices["Pixel 5"] },
    },
    {
      name: "mobile-safari",
      use: { ...devices["iPhone 12"] },
    },
  ],

  // Output directories
  outputDir: "test-results/",
  snapshotDir: "e2e/snapshots/",
});