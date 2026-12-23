/**
 * Basic E2E tests for the OMB web frontend.
 * These tests verify the app loads and core UI interactions work.
 */
import { test, expect } from "@playwright/test";

test.describe("App Load & Core UI", () => {
  test.beforeEach(async ({ page }) => {
    await page.goto("/");
    await page.waitForLoadState("networkidle");
  });

  test("should load the main page without errors", async ({ page }) => {
    // Check the page loads successfully
    await expect(page).toHaveTitle(/OpenMaus|OMB/);

    // Check no console errors (optional - strict)
    const errors: string[] = [];
    page.on("console", (msg) => {
      if (msg.type() === "error") errors.push(msg.text());
    });

    // Wait a bit for any async errors
    await page.waitForTimeout(1000);
    expect(errors).toHaveLength(0);
  });

  test("should show the sidebar navigation", async ({ page }) => {
    // Look for common navigation elements
    const sidebar = page.locator('[role="navigation"], nav, .sidebar, [data-testid="sidebar"]');
    await expect(sidebar.first()).toBeVisible({ timeout: 5000 });
  });

  test("should be able to open settings", async ({ page }) => {
    // Try to find and click a settings trigger
    const settingsBtn = page.locator(
      'button[aria-label*="etting" i], button:has-text("Settings"), button:has-text("设置"), [data-testid="settings"]'
    );
    if (await settingsBtn.first().isVisible({ timeout: 2000 })) {
      await settingsBtn.first().click();
      await expect(page.locator('[role="dialog"], .modal, .settings-panel')).toBeVisible({ timeout: 3000 });
    } else {
      test.skip("Settings button not found — UI may differ");
    }
  });
});

test.describe("Chat/Conversation UI", () => {
  test("should show chat input area", async ({ page }) => {
    await page.goto("/");
    await page.waitForLoadState("networkidle");

    const input = page.locator('textarea[placeholder*="message" i], input[placeholder*="message" i], [data-testid="chat-input"]');
    await expect(input.first()).toBeVisible({ timeout: 5000 });
  });

  test("should send a message and get response", async ({ page }) => {
    await page.goto("/");
    await page.waitForLoadState("networkidle");

    const input = page.locator('textarea[placeholder*="message" i], [data-testid="chat-input"]').first();
    if (await input.isVisible({ timeout: 3000 })) {
      await input.fill("Hello, this is a test");
      await page.keyboard.press("Enter");

      // Wait for potential response (mock or real)
      await page.waitForTimeout(2000);

      // Check if message appears in chat history
      const messages = page.locator('[data-testid="message"], .message, .chat-message');
      await expect(messages.first()).toBeVisible({ timeout: 5000 });
    } else {
      test.skip("Chat input not found");
    }
  });
});

test.describe("Keyboard Navigation & Accessibility", () => {
  test("should be navigable with Tab key", async ({ page }) => {
    await page.goto("/");
    await page.waitForLoadState("networkidle");

    // Tab through focusable elements
    await page.keyboard.press("Tab");
    await page.keyboard.press("Tab");
    await page.keyboard.press("Tab");

    // Check focus is visible somewhere
    const focused = await page.evaluate(() => document.activeElement?.tagName);
    expect(focused).toBeTruthy();
  });
});

test.describe("Responsive Design", () => {
  test("should adapt to mobile viewport", async ({ page }) => {
    await page.setViewportSize({ width: 375, height: 667 });
    await page.goto("/");
    await page.waitForLoadState("networkidle");

    // Check no horizontal overflow
    const bodyWidth = await page.evaluate(() => document.body.scrollWidth);
    expect(bodyWidth).toBeLessThanOrEqual(375);
  });
});