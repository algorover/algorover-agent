import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { installRuntime } from "./bootstrap.mjs";

// Opt-in native acceptance; consumes an already built local functional artifact.
// Never points the installer at a user's installed state.
const artifact = process.env.ALGOROVER_TEST_RUNTIME_ARTIFACT;
test("real bundled probe tolerates post-extraction metadata and rejects unexpected code", { skip: !artifact, timeout: 180000 }, async () => {
  const manifestPath = join(artifact, "RUNTIME.json");
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  assert.equal(manifest.payload.files.some((entry) => [".DS_Store", "Thumbs.db", "desktop.ini"].includes(entry.path.split("/").at(-1))), false);
  const temporary = mkdtempSync(join(tmpdir(), "algorover-native-metadata-"));
  const options = { archivePath: join(artifact, "runtime.zip"), manifestPath, stateRoot: join(temporary, "state") };
  try {
    const first = await installRuntime(options);
    const root = join(options.stateRoot, "releases", manifest.runtime_id.slice(7, 23));
    for (const name of [".DS_Store", "Thumbs.db", "desktop.ini"]) {
      writeFileSync(join(root, name), "folder settings");
      writeFileSync(join(root, "runtime/python/lib", name), "nested folder settings");
    }
    const reused = await installRuntime(options);
    assert.equal(reused.reused, true);
    assert.equal(first.manifest.runtime_id, reused.manifest.runtime_id);
    writeFileSync(join(root, "runtime/python/lib/.DS_Store"), "regenerated");
    assert.equal((await installRuntime(options)).reused, true);
    writeFileSync(join(root, "runtime/python/lib/unexpected.py"), "raise RuntimeError('must not import')");
    await assert.rejects(installRuntime(options), { code: "runtime_probe_failed" });
    const failure = JSON.parse(readFileSync(join(options.stateRoot, "probe-failure.json"), "utf8"));
    assert.match(failure.diagnostic, /Runtime inventory preflight/);
    assert.match(failure.diagnostic, /unexpected.py/);
    assert.equal(JSON.parse(readFileSync(join(options.stateRoot, "current.json"), "utf8")).current_runtime_id, manifest.runtime_id);
  } finally { rmSync(temporary, { recursive: true, force: true }); }
});
