import assert from "node:assert/strict";
import { createReadStream, existsSync, mkdtempSync, readFileSync, renameSync, rmSync } from "node:fs";
import { once } from "node:events";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join, win32 } from "node:path";
import test from "node:test";
import { cli, formatBootstrapError, installRuntime, prepareBoundRuntime, stopHost, validateWindowsReleasePathBudget } from "./bootstrap.mjs";

const windowsArtifact = process.env.ALGOROVER_TEST_WINDOWS_RUNTIME_ARTIFACT;
const legacyArtifact = process.env.ALGOROVER_TEST_LEGACY_RUNTIME_ARTIFACT;
const currentArtifact = process.env.ALGOROVER_TEST_RUNTIME_ARTIFACT;

test("real Windows inventory fits the reported default root with short release names", { skip: !windowsArtifact }, () => {
  const manifest = JSON.parse(readFileSync(join(windowsArtifact, "RUNTIME.json"), "utf8"));
  assert.equal(manifest.payload.target.os, "windows");
  const parent = String.raw`C:\Users\runtime_user\.algorover-runtime-live-production\runtime\prepared\releases`;
  const legacy = win32.join(parent, manifest.runtime_id.slice(7));
  const current = win32.join(parent, manifest.runtime_id.slice(7, 23));
  assert.equal(legacy.length - current.length, 48);
  assert.throws(() => validateWindowsReleasePathBudget(legacy, manifest, "win32"), error => {
    assert.equal(error.code, "runtime_path_too_long");
    const output = formatBootstrapError(error);
    assert.match(output, /^AlgoRover bootstrap: runtime_path_too_long\n/u);
    assert.ok(output.includes(`"length":${error.details.length}`));
    assert.ok(output.includes(`"limit":${error.details.limit}`));
    assert.ok(output.includes(`"required_reduction":${error.details.required_reduction}`));
    assert.ok(output.includes(legacy));
    assert.ok(output.includes(error.details.path));
    assert.ok(output.includes(manifest.runtime_id));
    return true;
  });
  validateWindowsReleasePathBudget(current, manifest, "win32");
});

test("real legacy installation remains manageable before migration", { skip: !legacyArtifact, timeout: 300000 }, async () => {
  process.env.ALGOROVER_SERVICE_MODE = "detached";
  process.env.ALGOROVER_LIVE_DASHBOARD_PORT = "19797";
  const root = mkdtempSync(join(tmpdir(), "legacy-runtime-"));
  const home = join(root, "home"), stateRoot = join(home, "runtime"), plugins = join(home, "plugins");
  const manifestPath = join(legacyArtifact, "RUNTIME.json");
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  assert.deepEqual(manifest.payload.profiles, ["live"]);
  const common = ["--product", "live", "--runtime-home", home, "--environment", "local",
    "--live-state-root", join(root, "live")];
  const releasePath = `/live/releases/${manifest.payload.release_version}/${manifest.payload.target.os}-${manifest.payload.target.arch}/`;
  const server = createServer((request, response) => {
    if (request.url === `${releasePath}RUNTIME.json`) response.end(readFileSync(manifestPath));
    else if (request.url === `${releasePath}runtime.zip`) createReadStream(join(legacyArtifact, "runtime.zip")).pipe(response);
    else { response.writeHead(404); response.end(); }
  });
  try {
    const installed = await installRuntime({ archivePath: join(legacyArtifact, "runtime.zip"), manifestPath, stateRoot });
    const legacy = join(stateRoot, "releases", manifest.runtime_id.slice(7));
    renameSync(installed.runtimeRoot, legacy);
    const diagnosis = await cli(["doctor", ...common]);
    assert.equal(diagnosis.runtime.runtime_id, manifest.runtime_id);
    assert.equal(diagnosis.runtime.tree_verified, true);
    assert.equal((await cli(["start", ...common])).running, true);
    assert.equal((await cli(["service", "status", "--service", "host", ...common])).service.host, true);
    assert.equal((await cli(["restart", ...common])).running, true);
    assert.equal((await cli(["service", "stop", "--service", "host", ...common])).service.host, false);
    assert.equal((await cli(["service", "start", "--service", "host", ...common])).service.host, true);
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const channelUrl = `http://127.0.0.1:${server.address().port}/live/channels/local.json`;
    const repaired = await cli(["repair", ...common,
      "--channel-url", channelUrl,
      "--expected-product-version", manifest.payload.release_version, "--expected-runtime-id", manifest.runtime_id]);
    assert.equal(repaired.lifecycle.phase, "ready");
    assert.equal((await cli(["service", "status", "--service", "host", ...common])).service.host, true);
    assert.equal(existsSync(legacy), true);
    assert.equal(existsSync(installed.runtimeRoot), false);
    server.closeAllConnections();
    await new Promise(accept => server.close(accept));
    const resumed = await prepareBoundRuntime({ home, stateRoot, channelUrl, product: "live",
      version: manifest.payload.release_version, runtimeIds: [manifest.runtime_id], repair: true, resumeRuntimeId: manifest.runtime_id });
    assert.equal(resumed.reused, true);
    assert.equal(resumed.runtimeRoot, legacy);
  } finally {
    server.closeAllConnections();
    server.close();
    await stopHost(plugins, manifest.runtime_id, "live");
    // startHost also starts the detached trading service; do not leave it behind.
    await cli(["service", "stop", "--service", "tradingd", ...common]).catch(() => {});
    rmSync(root, { recursive: true, force: true });
  }
});

test("current Runtime starts and repairs from the short release directory", { skip: !currentArtifact, timeout: 300000 }, async () => {
  process.env.ALGOROVER_SERVICE_MODE = "detached";
  process.env.ALGOROVER_LIVE_DASHBOARD_PORT = "19797";
  const root = mkdtempSync(join(tmpdir(), "current-runtime-"));
  const home = join(root, "home"), stateRoot = join(home, "runtime"), plugins = join(home, "plugins");
  const manifestPath = join(currentArtifact, "RUNTIME.json");
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  assert.deepEqual(manifest.payload.profiles, ["live"]);
  const common = ["--product", "live", "--runtime-home", home, "--environment", "local",
    "--live-state-root", join(root, "live")];
  const options = { archivePath: join(currentArtifact, "runtime.zip"), manifestPath, stateRoot };
  try {
    const installed = await installRuntime(options);
    assert.equal(installed.runtimeRoot, join(stateRoot, "releases", manifest.runtime_id.slice(7, 23)));
    assert.equal((await cli(["start", ...common])).running, true);
    assert.equal((await cli(["restart", ...common])).running, true);
    await cli(["stop", ...common]);
    await installRuntime({ ...options, repair: true });
    assert.equal((await cli(["start", ...common])).running, true);
    assert.equal((await cli(["doctor", ...common])).runtime.tree_verified, true);
  } finally {
    await stopHost(plugins, manifest.runtime_id, "live");
    // startHost also starts the detached trading service; do not leave it behind.
    await cli(["service", "stop", "--service", "tradingd", ...common]).catch(() => {});
    rmSync(root, { recursive: true, force: true });
  }
});
