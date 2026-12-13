import assert from "node:assert/strict";
import test from "node:test";
import { expect } from "@playwright/test";
import { browserView, fixturePage, seconds } from "./harness.ts";

test("lease cards label the Debian image, a custom image and its console in current and history", { timeout: 120_000 }, async () => {
  await browserView(async (browser, origin) => {
    for (const width of [390, 1280]) {
      const page = await fixturePage(browser, width, 900);
      const errors: string[] = [];
      page.on("pageerror", error => errors.push(error.message));
      const stamp = seconds();
      const image = { name: "cachyos-desktop", digest: "sha256:e693668b6568" };
      const lease = (task: string, phase: string, extra: Record<string, unknown>) => ({
        id: task, task, owner: "fixture", phase, deadline: stamp + 600, checkpoint_count: 0, ...extra,
      });
      await page.route("**/api/inventory", route => route.fulfill({ json: {
        fetched_at: stamp, server_time: stamp, machines: [], backups: [], services: [], lease_review_enabled: true,
      } }));
      await page.route("**/api/leases?*", route => {
        const current = new URL(route.request().url()).searchParams.get("scope") !== "released";
        const leases = current
          ? [lease("Debian task", "ready", { recipe: "debian13-amd64", image: null, console: null }),
             lease("Desktop task", "ready", { recipe: "custom-image", image, console: "granted" })]
          : [lease("Finished desktop", "released", { recipe: "custom-image", image, console: "revoked", released_at: stamp })];
        return route.fulfill({ json: { as_of: stamp, counts: { current: 2, released: 1 }, leases, next_before: null } });
      });
      await page.goto(origin + "/");
      await page.locator("#leases-tab").click();
      const debian = page.locator("#leases article").filter({ hasText: "Debian task" });
      const desktop = page.locator("#leases article").filter({ hasText: "Desktop task" });
      await expect(debian).toContainText("ImageDebian lease image");
      await expect(debian.locator(".badge")).toHaveCount(0);
      await expect(desktop).toContainText("Imagecachyos-desktop · sha256:e693668b6568");
      await expect(desktop.locator("header .badge")).toHaveText("Console");
      await page.locator('#lease-views [data-scope="released"]').click();
      const finished = page.locator("#leases article").filter({ hasText: "Finished desktop" });
      await expect(finished).toContainText("Imagecachyos-desktop · sha256:e693668b6568");
      await expect(finished.locator("header .badge")).toHaveText("Console revoked");
      assert.deepEqual(errors, []);
      await page.close();
    }
  });
});
