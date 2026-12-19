import assert from "node:assert/strict";
import test from "node:test";
import { expect } from "@playwright/test";
import { browserView, fixturePage, seconds } from "./harness.ts";

test("Held capacity shows overdue leases, guests outside the pools and oversized leases with owner and age", { timeout: 120_000 }, async () => {
  await browserView(async (browser, origin) => {
    for (const width of [390, 1280]) {
      const page = await fixturePage(browser, width, 900);
      const errors: string[] = [];
      page.on("pageerror", error => errors.push(error.message));
      const stamp = seconds();
      await page.route("**/api/inventory", route => route.fulfill({ json: {
        fetched_at: stamp, server_time: stamp, machines: [], backups: [], services: [], lease_review_enabled: true,
      } }));
      const held = {
        as_of: stamp,
        hosts: [{ node: "node-a", pools: ["debian", "images"], storage_total_mib: 835584, storage_free_mib: 364544 },
          { node: "node-b", pools: ["small"], error: "Host capacity could not be verified" }],
        overdue: [{ lease: "l1", task: "review task", owner: "agent-1", pool: "debian", node: "node-a", overdue_seconds: 2 * 86400 + 5,
          hold: "running", hold_reason: "awaiting owner review", vcpus: 4, memory_mib: 16384, disk_mib: 65536 }],
        outside: [{ node: "node-a", id: "4130", name: "hand-made-test", type: "qemu", status: "stopped", age_seconds: 3 * 3600,
          owner: null, record: null, vcpus: 2, memory_mib: 6144, disk_mib: 38916 },
          { node: "node-a", id: "3812", name: "store", type: "qemu", status: "running", age_seconds: 70 * 86400,
          owner: "Chris", record: "store-service", vcpus: 1, memory_mib: 1024, disk_mib: 8196 }],
        oversized: [{ lease: "l2", task: "idle task", owner: "agent-2", pool: "debian", node: "node-a", guest: "3502", age_seconds: 600,
          used_memory_mib: 2048, vcpus: 8, memory_mib: 32768, disk_mib: 65536 }],
        totals: { overdue: { vcpus: 4, memory_mib: 16384, disk_mib: 65536 }, outside: { vcpus: 2, memory_mib: 6144, disk_mib: 38916 },
          oversized: { unused_memory_mib: 30720 } },
      };
      await page.route("**/api/leases?*", route => {
        const scope = new URL(route.request().url()).searchParams.get("scope");
        if (scope === "held") return route.fulfill({ json: held });
        return route.fulfill({ json: { as_of: stamp, counts: { current: 0, released: 0 }, leases: [], next_before: null } });
      });
      await page.goto(origin + "/");
      await page.locator("#leases-tab").click();
      await page.locator('#lease-views [data-scope="held"]').click();
      await expect(page.locator('#lease-views [data-scope="held"]')).toHaveAttribute("aria-pressed", "true");
      const hosts = page.locator("#held section").nth(0);
      await expect(hosts.locator("article").filter({ hasText: "node-a" })).toContainText("Thin storage free356 GiB of 816 GiB");
      await expect(hosts.locator("article").filter({ hasText: "node-b" })).toContainText("Host capacity could not be verified");
      await expect(hosts).not.toContainText("Kept free");
      const overdue = page.locator("#held section").nth(1);
      await expect(overdue.locator("h3").first()).toContainText("Overdue leases 1");
      await expect(overdue).toContainText("4 vCPU · 16 GiB memory · 64 GiB disk held");
      await expect(overdue.locator("article")).toContainText("Owneragent-1");
      await expect(overdue.locator("article")).toContainText("Overdue for2 d");
      await expect(overdue.locator("article")).toContainText("Holdrunning · awaiting owner review");
      const outside = page.locator("#held section").nth(2);
      const handMade = outside.locator("article").filter({ hasText: "hand-made-test (4130)" });
      await expect(handMade).toContainText("OwnerNot recorded in the registry");
      await expect(handMade).toContainText("Age3 h");
      await expect(handMade).not.toContainText("Registry record");
      const recorded = outside.locator("article").filter({ hasText: "store (3812)" });
      await expect(recorded).toContainText("OwnerChrisRegistry recordstore-service");
      await expect(recorded).toContainText("Age70 d");
      const oversized = page.locator("#held section").nth(3);
      await expect(oversized).toContainText("30 GiB of memory unused");
      await expect(oversized.locator("article")).toContainText("Memory in use2 GiB of 32 GiB");
      await expect(page.locator("#leases")).toBeHidden();
      await expect(page.locator("#older")).toBeHidden();
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      assert.ok(overflow <= 0, "no horizontal overflow at " + width);
      if (process.env.HELD_SHOTS) await page.screenshot({ path: `${process.env.HELD_SHOTS}/held-${width}.png`, fullPage: true });
      await page.locator('#lease-views [data-scope="current"]').click();
      await expect(page.locator("#held")).toHaveCount(0);
      assert.deepEqual(errors, []);
      await page.close();
    }
  });
});
