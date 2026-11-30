import assert from "node:assert/strict";
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { runtimeInventoryPreflightScript } from "./bootstrap.mjs";

const python = process.env.ALGOROVER_TEST_PYTHON ?? (process.platform === "win32" ? "python" : "python3");

function fixture(run) {
  const root = mkdtempSync(join(tmpdir(), "algorover-metadata-preflight-"));
  mkdirSync(join(root, "runtime/python/lib"), { recursive: true });
  writeFileSync(join(root, "app.py"), "pass\n");
  const manifest = { payload: { files: [{ path: "app.py" }] } };
  writeFileSync(join(root, "RUNTIME.json"), JSON.stringify(manifest));
  const probe = (suffix = "") => {
    const result = spawnSync(python, ["-I", "-B", "-c", runtimeInventoryPreflightScript() + suffix, root], { encoding: "utf8", timeout: 5000 });
    assert.ifError(result.error);
    return result;
  };
  try { run(root, manifest, probe); } finally { rmSync(root, { recursive: true, force: true }); }
}

test("real Python preflight accepts nested and newly generated ordinary OS metadata", () => {
  fixture((root, manifest, probe) => {
    for (const name of [".DS_Store", "Thumbs.db", "desktop.ini"]) {
      writeFileSync(join(root, name), "folder settings");
      writeFileSync(join(root, "runtime/python/lib", name), "folder settings");
    }
    const result = probe("\n(root/'runtime/python/lib/.DS_Store').write_text('regenerated')\nassert runtime_inventory()==expected\n");
    assert.equal(result.status, 0, result.stderr);
    writeFileSync(join(root, "runtime/python/lib/unknown.py"), "pass");
    assert.notEqual(probe().status, 0);
  });
});

test("real Python preflight does not exempt declared legacy metadata or nested manifests", () => {
  fixture((root, manifest, probe) => {
    manifest.payload.files.push({ path: "runtime/python/lib/.DS_Store" });
    writeFileSync(join(root, "RUNTIME.json"), JSON.stringify(manifest));
    assert.notEqual(probe().status, 0, "declared missing metadata must fail");
    writeFileSync(join(root, "runtime/python/lib/.DS_Store"), "declared bytes");
    assert.equal(probe().status, 0);
    writeFileSync(join(root, "runtime/python/lib/RUNTIME.json"), "{}");
    assert.notEqual(probe().status, 0, "only root manifest is exempt");
  });
});

test("real Python preflight rejects metadata directories and links", (t) => {
  fixture((root, manifest, probe) => {
    const path = join(root, "runtime/python/lib/.DS_Store");
    mkdirSync(path);
    assert.notEqual(probe().status, 0);
    rmSync(path, { recursive: true });
    try { symlinkSync(join(root, "app.py"), path); } catch (error) {
      if (process.platform === "win32" && ["EPERM", "EACCES"].includes(error.code)) { t.diagnostic("native symlink privilege unavailable"); return; }
      throw error;
    }
    assert.notEqual(probe().status, 0);
  });
});

test("real Python preflight rejects special files without reading them", { skip: process.platform === "win32" }, () => {
  fixture((root, manifest, probe) => {
    for (const name of [".DS_Store", "unexpected.pipe"]) {
      const path = join(root, "runtime/python/lib", name);
      const created = spawnSync(python, ["-I", "-B", "-c", "import os,sys;os.mkfifo(sys.argv[1])", path], { encoding: "utf8", timeout: 5000 });
      assert.equal(created.status, 0, created.stderr);
      assert.notEqual(probe().status, 0);
      rmSync(path);
    }
  });
});
