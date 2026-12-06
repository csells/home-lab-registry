import { chmod, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { execFileSync, spawnSync } from "node:child_process";
import assert from "node:assert/strict";
import test from "node:test";

const pack = new URL("../package-task-clients.ts", import.meta.url);
const platforms = ["linux-x86_64", "macos-arm64", "windows-x86_64"];
const name = (program: string, platform: string) => platform.startsWith("windows") ? program + ".exe" : program;

test("the native task bundle holds exactly the lease and registry clients for every platform", async () => {
  const root = await mkdtemp(join(tmpdir(), "lease-bundle-"));
  try {
    const dest = join(root, "out");
    for (const platform of platforms) {
      const path = join(root, platform);
      await mkdir(path);
      const client = join(path, name("lab-lease", platform));
      await writeFile(client, platform);
      await chmod(client, 0o700);
    }
    const args = [pack.pathname, root, dest];
    const withoutRegistry = spawnSync(process.execPath, args, { encoding: "utf8" });
    assert.notEqual(withoutRegistry.status, 0);
    assert.match(withoutRegistry.stderr, /linux-x86_64\/lab-registry-client/);

    for (const platform of platforms) {
      await writeFile(join(root, platform, name("lab-registry-client", platform)), "registry", { mode: 0o700 });
    }
    execFileSync(process.execPath, args);
    for (const platform of platforms) {
      const base = join(dest, platform);
      const files = [name("lab-lease", platform), name("lab-registry-client", platform)];
      assert.deepEqual((await readdir(base)).sort(), ["SHA256SUMS", ...files].sort());
      assert.equal(await readFile(join(base, files[0]), "utf8"), platform);
      const sums = await readFile(join(base, "SHA256SUMS"), "utf8");
      for (const file of files) {
        assert.match(sums, new RegExp(`[0-9a-f]{64}  ${file.replace(".", "\\.")}\\n`));
      }
    }
  } finally {
    await rm(root, { force: true, recursive: true });
  }
});
