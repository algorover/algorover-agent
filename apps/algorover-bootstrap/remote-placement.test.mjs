// Remote placement (ADR 0031): disabling a product keeps its install, and host-check reports
// what a VPS needs before the plugin installs a Runtime there.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// Never touch the developer's real service manager.
process.env.ALGOROVER_SERVICE_MODE = "detached";
const { BootstrapError, disableRuntime, exposedDashboardPorts, hostCheck, refreshServices } = await import("./bootstrap.mjs");
const BOOTSTRAP = fileURLToPath(new URL("./bootstrap.mjs", import.meta.url));

function fixture(prefix) {
  const root = mkdtempSync(join(tmpdir(), prefix));
  const stateRoot = join(root, "runtime");
  const pluginStateRoot = join(root, "plugins");
  const liveRoot = join(root, "live");
  for (const path of [join(stateRoot, "releases", "0123456789abcdef"), pluginStateRoot, liveRoot, join(root, "bin")]) mkdirSync(path, { recursive: true });
  writeFileSync(join(stateRoot, "releases", "0123456789abcdef", "marker"), "keep");
  writeFileSync(join(liveRoot, "account-data"), "preserve");
  writeFileSync(join(stateRoot, "services.json"), JSON.stringify({ schema: "algorover-services-v1", mode: "detached" }));
  const trading = (status) => writeFileSync(join(root, "bin", "algorover-launch"),
    `#!/bin/sh\ncase "$2" in --status) echo '${JSON.stringify(status)}' ;; --drain) echo '{"result":"drained"}' ;; *) echo '{"result":"not_running"}' ;; esac\n`);
  return { root, trading, options: { stateRoot, pluginStateRoot, liveStateRoot: liveRoot, product: "live" } };
}

test("disable refuses open trading work and keeps the release, state and launcher", { skip: process.platform === "win32" }, async () => {
  const { root, trading, options } = fixture("algorover-bootstrap-disable-");
  try {
    trading({ running: true, work_open: true, engines: [] });
    await assert.rejects(disableRuntime(options), (error) => error instanceof BootstrapError && error.code === "trading_work_open");
    trading({ running: true, work_open: false, engines: [] });
    const result = await disableRuntime(options);
    assert.equal(result.disabled, true);
    assert.deepEqual(result.preserved, [options.stateRoot, options.liveStateRoot]);
    // Unlike uninstall, nothing installed or recorded is deleted: ensure-start can start it again.
    assert.equal(readFileSync(join(options.stateRoot, "releases", "0123456789abcdef", "marker"), "utf8"), "keep");
    assert.equal(readFileSync(join(options.liveStateRoot, "account-data"), "utf8"), "preserve");
    assert.equal(existsSync(join(root, "bin", "algorover-launch")), true);
    assert.equal(existsSync(join(options.stateRoot, "services.json")), true);
    assert.equal(existsSync(options.pluginStateRoot), true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("the record says why the services run detached until a service manager runs them", { skip: process.platform === "win32" }, () => {
  const { root, options } = fixture("algorover-bootstrap-fallback-");
  const refresh = (mode, fallback) => {
    refreshServices({ home: root, runtime: { root: join(options.stateRoot, "releases", "0123456789abcdef"),
      manifest: { runtime_id: `sha256:${"1".repeat(64)}`, payload: { python: { executable: "python/bin/python3" } } } },
      product: "live", environmentName: "production", marketplaceOrigin: "https://api.algorover.ai", liveStateRoot: options.liveStateRoot,
      hostArgs: ["--environment", "production"], mode, fallback });
    const record = JSON.parse(readFileSync(join(options.stateRoot, "services.json"), "utf8"));
    return [record.mode, record.fallback];
  };
  const noBus = { reason: "manager_unavailable", service: "tradingd", command: "systemctl --user daemon-reload", status: 1, detail: "Failed to connect to bus" };
  try {
    assert.deepEqual(refresh("detached", noBus), ["detached", noBus]);
    // A start that only rewrites the launcher (nothing was started yet) keeps the reason.
    assert.deepEqual(refresh("detached", undefined), ["detached", noBus]);
    assert.deepEqual(refresh("detached", { reason: "forced", service: "host" }), ["detached", { reason: "forced", service: "host" }]);
    assert.deepEqual(refresh("systemd", null), ["systemd", undefined]);
    assert.deepEqual(refresh("systemd", undefined), ["systemd", undefined], "a managed service has no fallback left over");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("the placement is recorded for the Host and survives starts that do not state it", { skip: process.platform === "win32" }, () => {
  const { root, options } = fixture("algorover-bootstrap-placement-");
  const saved = process.env.ALGOROVER_RUNTIME_PLACEMENT;
  const start = (stated) => {
    if (stated === undefined) delete process.env.ALGOROVER_RUNTIME_PLACEMENT; else process.env.ALGOROVER_RUNTIME_PLACEMENT = stated;
    refreshServices({ home: root, runtime: { root: join(options.stateRoot, "releases", "0123456789abcdef"),
      manifest: { runtime_id: `sha256:${"1".repeat(64)}`, payload: { python: { executable: "python/bin/python3" } } } },
      product: "live", environmentName: "production", marketplaceOrigin: "https://api.algorover.ai", liveStateRoot: options.liveStateRoot,
      hostArgs: ["--environment", "production"], mode: "detached" });
    const record = JSON.parse(readFileSync(join(options.stateRoot, "services.json"), "utf8"));
    const launcher = readFileSync(join(root, "bin", "algorover-launch"), "utf8");
    return { placement: record.placement, pinned: /^export ALGOROVER_RUNTIME_PLACEMENT='remote'$/mu.test(launcher),
      trading: record.tradingd_environment.ALGOROVER_RUNTIME_PLACEMENT };
  };
  try {
    // An install from before the record had the field, started by a session that says nothing: this computer.
    assert.deepEqual(start(undefined), { placement: "local", pinned: false, trading: undefined });
    // The VPS copy of the plugin's bridge says "remote".
    assert.deepEqual(start("remote"), { placement: "remote", pinned: true, trading: "remote" });
    // A command typed on the VPS, or the Host starting the trading service, says nothing: still the VPS.
    assert.deepEqual(start(undefined), { placement: "remote", pinned: true, trading: "remote" });
    assert.deepEqual(start("anything else"), { placement: "remote", pinned: true, trading: "remote" });
    // A plugin installed on that machine itself says "local".
    assert.deepEqual(start("local"), { placement: "local", pinned: false, trading: undefined });
    assert.deepEqual(start(undefined), { placement: "local", pinned: false, trading: undefined });
  } finally {
    if (saved === undefined) delete process.env.ALGOROVER_RUNTIME_PLACEMENT; else process.env.ALGOROVER_RUNTIME_PLACEMENT = saved;
    rmSync(root, { recursive: true, force: true });
  }
});

test("disable waits for the v1 handover like uninstall", { skip: process.platform === "win32" }, async () => {
  const { root, trading, options } = fixture("algorover-bootstrap-disable-legacy-");
  try {
    trading({ running: false, work_open: false, engines: [] });
    mkdirSync(join(options.liveStateRoot, "runtime-live-process-jobs"), { recursive: true });
    writeFileSync(join(options.liveStateRoot, "runtime-live-process-jobs", `job_${"b".repeat(20)}.json`),
      JSON.stringify({ state: "running", runtime_id: `sha256:${"1".repeat(64)}` }));
    await assert.rejects(disableRuntime(options), (error) => error instanceof BootstrapError && error.code === "legacy_trading_state_present");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("Dashboard ports are exposed only when a listener is not on loopback", () => {
  const header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode";
  const row = (address, port, state = "0A") => `   0: ${address}:${port.toString(16).toUpperCase().padStart(4, "0")} 00000000:0000 ${state} 00000000:00000000 00:00000000 00000000  1000        0 1`;
  const tcp = [header, row("0100007F", 9797), row("00000000", 19797), row("0100007F", 22), row("6400A8C0", 9797), row("00000000", 9797, "01")].join("\n");
  const tcp6 = [header, row("00000000000000000000000001000000", 9797), row("00000000000000000000000000000000", 19797)].join("\n");
  assert.deepEqual(exposedDashboardPorts([["tcp", tcp], ["tcp6", tcp6]]), [
    { port: 19797, family: "tcp", address: "any" },
    { port: 9797, family: "tcp", address: "public" },
    { port: 19797, family: "tcp6", address: "any" },
  ]);
});

test("host-check reports the platform without the network and needs no lock", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-host-check-"));
  try {
    const value = await hostCheck({ home: root, product: "live", network: false });
    assert.equal(value.schema, "algorover-host-check-v1");
    assert.equal(value.venues, null);
    assert.equal(value.node.version, process.versions.node);
    assert.equal(typeof value.memory.total_bytes, "number");
    assert.ok(["linux", "macos", "windows"].includes(value.platform.os));
    assert.deepEqual(Object.keys(value.linger), ["enabled"]);
    const printed = JSON.parse(execFileSync(process.execPath, [BOOTSTRAP, "host-check", "--product", "live", "--runtime-home", join(root, "home"),
      "--live-state-root", join(root, "live"), "--network", "no"], { encoding: "utf8" }));
    assert.equal(printed.product, "live");
    assert.equal(printed.venues, null);
    // Read-only: no lifecycle lock or Runtime directory is created.
    assert.equal(existsSync(join(root, "home")), false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
