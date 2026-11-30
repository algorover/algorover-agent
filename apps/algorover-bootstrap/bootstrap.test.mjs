import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { spawn } from "node:child_process";
import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { basename, join } from "node:path";
import test from "node:test";
import { deflateRawSync } from "node:zlib";
import { createServer } from "node:http";
import { once } from "node:events";

import { BootstrapError, HOST_START_TIMEOUT_MS, RUNTIME_PROBE_TIMEOUT_MS, canonicalBytes, cleanHostEnvironment, doctor, ensureWindowsLongPaths, formatBootstrapError, garbageCollect, hostArguments, installFromFunctionalChannel, installRuntime, previousRuntime, probeConnection, uninstallRuntime, validateEnvironmentIsolation, validateFunctionalChannel, validateManifest, validateWindowsReleasePathBudget, WINDOWS_EXTENSION_MODULE_CHARS } from "./bootstrap.mjs";

// Never register real user services from tests (D41).
process.env.ALGOROVER_SERVICE_MODE = "detached";

test("Windows release path budget is measured from the real inventory and only blocks installation", () => {
  const releaseRoot = `C:\\Users\\developer\\.algorover-live\\runtime\\releases\\${"a".repeat(64)}`;
  const nativePath = "runtime/python/Lib/site-packages/nautilus_trader/model/tick_scheme/implementations/tiered.cp312-win_amd64.pyd";
  const manifest = { payload: { files: [{ path: "RUNTIME.json" }, { path: nativePath }] } };
  assert.doesNotThrow(() => validateWindowsReleasePathBudget(releaseRoot, manifest, "win32"));
  const budget = 259 - releaseRoot.length - 1;
  assert.doesNotThrow(() => validateWindowsReleasePathBudget(releaseRoot, { payload: { files: [{ path: "x".repeat(budget) }] } }, "win32"));
  assert.throws(() => validateWindowsReleasePathBudget(releaseRoot, { payload: { files: [{ path: "x".repeat(budget + 1) }] } }, "win32"),
    (error) => error instanceof BootstrapError && error.code === "runtime_path_too_long" && error.message.includes("1 characters shorter"));
  const deepHome = `C:\\Users\\${"u".repeat(40)}\\src\\checkout\\.local\\algorover-delivery\\live\\.installed-runtime\\runtime\\releases\\${"a".repeat(64)}`;
  assert.throws(() => validateWindowsReleasePathBudget(deepHome, manifest, "win32"), (error) => error.code === "runtime_path_too_long");
  assert.doesNotThrow(() => validateWindowsReleasePathBudget(deepHome, manifest, "darwin"));
  // An extension module also needs "<module>.2.Config" within MAX_PATH; the build uses the same limit.
  assert.equal(WINDOWS_EXTENSION_MODULE_CHARS, 250);
  assert.match(readFileSync(new URL("../../packaging/platform_build_home.py", import.meta.url), "utf8"), /^WINDOWS_MAX_PATH_CHARS = 250$/mu);
  const moduleBudget = 250 - releaseRoot.length - 1;
  for (const suffix of [".pyd", ".DLL"]) {
    const fits = "m".repeat(moduleBudget - suffix.length) + suffix;
    assert.doesNotThrow(() => validateWindowsReleasePathBudget(releaseRoot, { payload: { files: [{ path: fits }] } }, "win32"));
    assert.throws(() => validateWindowsReleasePathBudget(releaseRoot, { payload: { files: [{ path: `m${fits}` }] } }, "win32"),
      (error) => error.code === "runtime_path_too_long" && error.message.includes("(limit 250)") && error.message.includes("1 characters shorter"));
  }
  // A 12-character user name under the default production root, while a fixed release is prepared.
  const reported = `C:\\Users\\${"u".repeat(12)}\\.algorover-runtime-live-production\\runtime\\prepared\\releases\\${"a".repeat(64)}`;
  assert.throws(() => validateWindowsReleasePathBudget(reported, manifest, "win32"),
    (error) => error.code === "runtime_path_too_long" && error.message.includes(nativePath) && error.message.includes("7 characters shorter"));
  assert.doesNotThrow(() => validateEnvironmentIsolation({
    environmentName: "local", marketplaceOrigin: "http://127.0.0.1:18080",
    runtimeHome: join(tmpdir(), "algorover-long", "x".repeat(200)), liveStateRoot: join(tmpdir(), "algorover-long", "live"),
    liveDashboardPort: 19797,
  }));
});

test("Windows install and upgrade enable LongPathsEnabled once", () => {
  assert.doesNotThrow(() => ensureWindowsLongPaths({ platform: "linux", run: () => { throw new Error("must not run"); } }));
  const enabled = "    LongPathsEnabled    REG_DWORD    0x1\r\n";
  const disabled = "    LongPathsEnabled    REG_DWORD    0x0\r\n";
  const already = [];
  ensureWindowsLongPaths({ platform: "win32", run: (executable, args) => { already.push([executable, args]); return { status: 0, stdout: enabled }; } });
  assert.equal(already.length, 1);
  assert.equal(already[0][1][0], "query");
  const writes = [];
  ensureWindowsLongPaths({
    platform: "win32",
    run: (executable, args) => {
      writes.push(args);
      if (args[0] === "query") return { status: 0, stdout: disabled };
      assert.deepEqual(args.slice(0, 2), ["add", "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem"]);
      assert.ok(args.includes("LongPathsEnabled") && args.includes("REG_DWORD") && args.includes("1"));
      return { status: 0, stdout: "" };
    },
  });
  assert.deepEqual(writes.map((args) => args[0]), ["query", "add"]);
  const elevated = [];
  ensureWindowsLongPaths({
    platform: "win32",
    run: (executable, args) => {
      elevated.push([executable, args]);
      const queries = elevated.filter((call) => call[1][0] === "query").length;
      if (args[0] === "query") return queries === 1 ? { status: 1, stdout: "" } : { status: 0, stdout: enabled };
      if (args[0] === "add") return { status: 1, stdout: "Access is denied" };
      const script = args.at(-1);
      assert.match(script, /MessageBox/);
      assert.match(script, /超过 260 个字符/);
      assert.match(script, /安装或升级会停止/);
      assert.match(script, /longer than 260 characters/);
      assert.match(script, /install or upgrade stops/);
      assert.ok(script.indexOf("MessageBox") < script.indexOf("Start-Process"));
      assert.match(script, /RunAs/);
      assert.match(script, /LongPathsEnabled/);
      return { status: 0, stdout: "" };
    },
  });
  assert.equal(elevated.at(-1)[1][0], "query");
  assert.match(elevated.at(-1)[0], /reg\.exe$/);
  assert.throws(
    () => ensureWindowsLongPaths({
      platform: "win32",
      run: (executable, args) => args[0] === "query" ? { status: 0, stdout: disabled } : { status: 1, stdout: "" },
    }),
    (error) => error instanceof BootstrapError && error.code === "windows_long_paths_denied",
  );
});

test("a machine that refuses to start reg.exe is not stopped by the long path check", () => {
  const refused = { error: Object.assign(new Error("spawnSync reg.exe EPERM"), { code: "EPERM" }), status: null, stdout: "" };
  const isRead = (args) => args.at(-1).includes("Get-ItemProperty");
  // reg.exe refused, PowerShell reads 1: already enabled, nothing else runs.
  const enabled = [];
  ensureWindowsLongPaths({ platform: "win32", run: (executable, args) => {
    enabled.push(executable);
    return /reg\.exe$/.test(executable) ? refused : { status: 0, stdout: "1\r\n" };
  } });
  assert.equal(enabled.length, 2);
  assert.match(enabled[0], /reg\.exe$/);
  assert.match(enabled[1], /powershell\.exe$/);
  // Neither program starts: the setting is unknown, and the install goes on without changing it.
  const unknown = [];
  ensureWindowsLongPaths({ platform: "win32", run: (executable) => { unknown.push(executable); return refused; } });
  assert.equal(unknown.length, 2);
  // A killed or timed-out reg.exe (no exit status) counts as refused too.
  ensureWindowsLongPaths({ platform: "win32", run: (executable) => /reg\.exe$/.test(executable)
    ? { status: null, signal: "SIGTERM", stdout: "" } : { status: 0, stdout: "1" } });
  // reg.exe refused, PowerShell reads 0, the administrator prompt then turns it on.
  const prompted = [];
  ensureWindowsLongPaths({ platform: "win32", run: (executable, args) => {
    if (/reg\.exe$/.test(executable)) return refused;
    prompted.push(isRead(args) ? "read" : "prompt");
    if (!isRead(args)) return { status: 0, stdout: "" };
    return { status: 0, stdout: prompted.filter((step) => step === "read").length === 1 ? "0" : "1" };
  } });
  assert.deepEqual(prompted, ["read", "prompt", "read"]);
  // Still off afterwards: a separate code that tells the user the one command to run.
  let blocked = null;
  try {
    ensureWindowsLongPaths({ platform: "win32", run: (executable, args) => {
      if (/reg\.exe$/.test(executable)) return refused;
      return isRead(args) ? { status: 0, stdout: "0" } : { status: 2, stdout: "" };
    } });
  } catch (error) { blocked = error; }
  assert.ok(blocked instanceof BootstrapError);
  assert.equal(blocked.code, "windows_long_paths_blocked");
  const text = formatBootstrapError(blocked);
  assert.match(text, /^AlgoRover bootstrap: windows_long_paths_blocked$/m);
  assert.match(text, /reg add "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem" \/v LongPathsEnabled \/t REG_DWORD \/d 1 \/f/);
  assert.match(text, /do not retry/);
  // A missing value reads as off, not as unknown.
  assert.throws(() => ensureWindowsLongPaths({ platform: "win32", run: (executable, args) => {
    if (/reg\.exe$/.test(executable)) return refused;
    if (isRead(args)) { assert.match(args.at(-1), /\$null -eq \$v/); return { status: 0, stdout: "0" }; }
    return { status: 1, stdout: "" };
  } }), (error) => error.code === "windows_long_paths_blocked");
});

test("Host start and install probe budgets", () => {
  assert.equal(HOST_START_TIMEOUT_MS, 90_000);
  assert.equal(RUNTIME_PROBE_TIMEOUT_MS, 300_000);
});

test("clean Host environment preserves account home resolution without Python or credential leakage", () => {
  const keys = ["HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "PYTHONPATH", "ALGOROVER_ACCOUNT_KEY",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE"];
  const saved = Object.fromEntries(keys.map((key) => [key, process.env[key]]));
  try {
    process.env.HOME = "/tmp/algorover-home";
    process.env.USERPROFILE = "C:\\\\Users\\\\algorover";
    process.env.HOMEDRIVE = "C:";
    process.env.HOMEPATH = "\\\\Users\\\\algorover";
    process.env.PYTHONPATH = "should-not-inherit";
    process.env.ALGOROVER_ACCOUNT_KEY = "secret";
    process.env.HTTPS_PROXY = "http://127.0.0.1:7890";
    process.env.HTTP_PROXY = "http://127.0.0.1:7890";
    process.env.NO_PROXY = "127.0.0.1,localhost";
    process.env.ALGOROVER_PROXY_URL = "http://127.0.0.1:7890";
    process.env.ALGOROVER_PROXY_MODE = "manual";
    const environment = cleanHostEnvironment();
    for (const key of ["HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"]) assert.equal(environment[key], process.env[key]);
    assert.equal(environment.HTTPS_PROXY, "http://127.0.0.1:7890");
    assert.equal(environment.HTTP_PROXY, "http://127.0.0.1:7890");
    assert.equal(environment.NO_PROXY, "127.0.0.1,localhost");
    assert.equal(environment.ALGOROVER_PROXY_URL, "http://127.0.0.1:7890");
    assert.equal(environment.ALGOROVER_PROXY_MODE, "manual");
    assert.equal(environment.PYTHONPATH, undefined);
    assert.equal(environment.ALGOROVER_ACCOUNT_KEY, undefined);
  } finally {
    for (const key of keys) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  }
});

function withProcessEnv(values, run) {
  const keys = [...new Set(["no_proxy", "NO_PROXY", ...Object.keys(values)])];
  const saved = Object.fromEntries(keys.map((key) => [key, process.env[key]]));
  try {
    for (const key of keys) delete process.env[key];
    Object.assign(process.env, values);
    return run();
  } finally {
    for (const key of keys) {
      if (saved[key] === undefined) delete process.env[key];
      else process.env[key] = saved[key];
    }
  }
}

function noProxyHosts(value) {
  return String(value ?? "").split(",").map((item) => item.trim().toLowerCase()).filter(Boolean);
}

test("clean Host environment leaves NO_PROXY unset when no proxy variable is inherited", () => {
  withProcessEnv({ HTTPS_PROXY: "", HTTP_PROXY: "", ALL_PROXY: "", ALGOROVER_PROXY_URL: "" }, () => {
    const environment = cleanHostEnvironment();
    assert.equal(environment.NO_PROXY, undefined);
    assert.equal(environment.no_proxy, undefined);
  });
});

test("clean Host environment adds 127.0.0.1 to NO_PROXY when proxy is inherited without it", () => {
  withProcessEnv({ HTTPS_PROXY: "http://127.0.0.1:7890", HTTP_PROXY: "http://127.0.0.1:7890" }, () => {
    const environment = cleanHostEnvironment();
    assert.equal(environment.HTTPS_PROXY, "http://127.0.0.1:7890");
    assert.deepEqual(noProxyHosts(environment.NO_PROXY), ["127.0.0.1"]);
    assert.equal(environment.no_proxy, undefined);
  });
});

test("clean Host environment prepends 127.0.0.1 when NO_PROXY only lists other hosts", () => {
  withProcessEnv({ HTTPS_PROXY: "http://127.0.0.1:7890", NO_PROXY: "localhost,example.com" }, () => {
    const environment = cleanHostEnvironment();
    assert.equal(environment.NO_PROXY, "127.0.0.1,localhost,example.com");
  });
});

test("clean Host environment prepends 127.0.0.1 to lowercase no_proxy", () => {
  withProcessEnv({ HTTPS_PROXY: "http://127.0.0.1:7890", no_proxy: "localhost" }, () => {
    const environment = cleanHostEnvironment();
    assert.equal(environment.no_proxy, "127.0.0.1,localhost");
    assert.equal(environment.NO_PROXY, undefined);
  });
});

test("clean Host environment keeps an existing 127.0.0.1 NO_PROXY token unchanged", () => {
  withProcessEnv({ HTTPS_PROXY: "http://127.0.0.1:7890", NO_PROXY: "localhost, 127.0.0.1" }, () => {
    const environment = cleanHostEnvironment();
    assert.equal(environment.NO_PROXY, "localhost, 127.0.0.1");
  });
});

test("Local cannot reach production state through a parent-directory alias", { skip: process.platform === "win32" }, () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-state-alias-"));
  try {
    symlinkSync(homedir(), join(root, "alias"), "dir");
    assert.throws(() => validateEnvironmentIsolation({ environmentName: "local",
      marketplaceOrigin: "http://127.0.0.1:18080", runtimeHome: join(root, "runtime"),
      liveStateRoot: join(root, "alias", ".algorover"), liveDashboardPort: 19797 }), { code: "environment_state_mismatch" });
  } finally { rmSync(root, { recursive: true, force: true }); }
});


const digest = (value) => `sha256:${createHash("sha256").update(value).digest("hex")}`;

test("keeps local and production Runtime environments in disjoint origins, ports, and state roots", () => {
  const isolated = join(tmpdir(), "algorover-local-isolated");
  assert.doesNotThrow(() => validateEnvironmentIsolation({
    environmentName: "local", marketplaceOrigin: "http://127.0.0.1:18080",
    runtimeHome: join(isolated, "runtime-live"), liveStateRoot: join(isolated, "live"),
    liveDashboardPort: 19797,
  }));
  assert.doesNotThrow(() => validateEnvironmentIsolation({
    environmentName: "production", marketplaceOrigin: "https://api.algorover.ai",
    runtimeHome: join(homedir(), ".algorover-runtime-live-production"), liveStateRoot: join(homedir(), ".algorover"),
    liveDashboardPort: 9797,
  }));
  const localBase = {
    environmentName: "local", marketplaceOrigin: "http://127.0.0.1:18080",
    runtimeHome: join(isolated, "runtime-live"), liveStateRoot: join(isolated, "live"),
    liveDashboardPort: 19797,
  };
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, liveDashboardPort: 9797 }), (error) => error instanceof BootstrapError && error.code === "environment_port_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, marketplaceOrigin: "https://api.algorover.ai" }), (error) => error instanceof BootstrapError && error.code === "environment_origin_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, runtimeHome: join(homedir(), ".algorover-runtime-live") }), (error) => error instanceof BootstrapError && error.code === "environment_state_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, runtimeHome: join(homedir(), ".algorover-runtime-live-production") }), (error) => error instanceof BootstrapError && error.code === "environment_state_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, liveStateRoot: join(homedir(), ".algorover") }), (error) => error instanceof BootstrapError && error.code === "environment_state_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, liveStateRoot: join(homedir(), ".algorover", "local-test") }), (error) => error instanceof BootstrapError && error.code === "environment_state_mismatch");
  assert.throws(() => validateEnvironmentIsolation({ ...localBase, environmentName: "production" }), (error) => error instanceof BootstrapError && error.code === "environment_port_mismatch");
});

test("selects a plain HTTP functional Runtime channel", () => {
  const runtimeId = `sha256:${"a".repeat(64)}`;
  const channel = {
    schema: "algorover-channel-v1",
    product: "live",
    channel: "local",
    bootstrap: { version: "1.0.0", url: "http://127.0.0.1:8765/bootstrap/bootstrap.mjs", size: 10, sha256: `sha256:${"b".repeat(64)}` },
    targets: [{ os: "macos", arch: "arm64", runtime_id: runtimeId, release_version: "0.14.0", manifest_url: "http://127.0.0.1:8765/releases/0.14.0/macos-arm64/RUNTIME.json", archive_url: "http://127.0.0.1:8765/releases/0.14.0/macos-arm64/runtime.zip", archive_size: 100, archive_sha256: `sha256:${"c".repeat(64)}` }],
  };
  const selected = validateFunctionalChannel(channel, "http://127.0.0.1:8765/live/channels/local.json", { enforcePlatform: false, expectedProduct: "live" });
  assert.equal(selected.target.runtime_id, runtimeId);
  assert.throws(
    () => validateFunctionalChannel(channel, "http://127.0.0.1:8765/live/channels/local.json", { enforcePlatform: false, expectedProduct: "live", expectedProductVersion: "1.1.0" }),
    (error) => error instanceof BootstrapError && error.code === "runtime_version_incompatible",
  );
  assert.throws(
    () => validateFunctionalChannel({ ...channel, product: "research" }, "http://127.0.0.1:8765/live/channels/local.json", { enforcePlatform: false, expectedProduct: "live" }),
    (error) => error instanceof BootstrapError && error.code === "channel_invalid",
  );
});

{
  for (const elapsedMs of [121_000, 899_000, 901_000]) {
    test(`Runtime download handles ${elapsedMs / 1000}s with the archive budget`, async (t) => {
      t.mock.timers.enable({ apis: ["setTimeout"] });
      const budgets = [];
      t.mock.method(AbortSignal, "timeout", (milliseconds) => {
        budgets.push(milliseconds);
        const controller = new AbortController();
        setTimeout(() => controller.abort(new DOMException("timed out", "TimeoutError")), milliseconds);
        return controller.signal;
      });
      const root = mkdtempSync(join(tmpdir(), "algorover-channel-e2e-"));
      const originalFetch = globalThis.fetch;
      try {
        const files = new Map([["runtime/python/bin/python3", Buffer.from("python")]]);
        const archive = zip(files);
        const payload = {
          schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: "1.2.3", symlink_policy: "dereference_and_forbid",
          archive_size: archive.length, archive_sha256: digest(archive), target: { os: "linux", arch: "amd64", minimum_os_version: null, libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
          python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "runtime/python/bin/python3", isolated: true, user_site_enabled: false }, profiles: ["live"], operation_registry_digest: `sha256:${"3".repeat(64)}`,
          components: [{ name: "python-runtime", version: "3.12.14", tree_digest: `sha256:${"4".repeat(64)}` }], capabilities: {}, files: [{ path: "runtime/python/bin/python3", kind: "file", size: 6, sha256: digest(Buffer.from("python")), executable: true }], sbom: { format: "spdx_json", path: "runtime/python/bin/python3", sha256: digest(Buffer.from("python")) },
        };
        const manifest = { runtime_id: digest(canonicalBytes(payload)), payload };
        const target = { manifest_url: "https://runtime.example/releases/RUNTIME.json", archive_url: "https://runtime.example/releases/runtime.zip" };
        const functionalChannel = {
          schema: "algorover-channel-v1", product: "live", channel: "local",
          bootstrap: { version: "1.0.0", url: "https://runtime.example/bootstrap.mjs", size: 1, sha256: digest(Buffer.from("b")) },
          targets: [{ os: "linux", arch: "amd64", runtime_id: manifest.runtime_id, release_version: "1.2.3", manifest_url: target.manifest_url, archive_url: target.archive_url, archive_size: archive.length, archive_sha256: digest(archive) }],
        };
        const bodies = new Map([["https://runtime.example/channels/local.json", JSON.stringify(functionalChannel)], [target.manifest_url, JSON.stringify(manifest)]]);
        let archiveAttempts = 0;
        globalThis.fetch = async (url, { signal }) => {
          if (String(url) !== target.archive_url) return new Response(bodies.get(String(url)), { status: 200 });
          const attempt = ++archiveAttempts;
          if (attempt > 1) return new Response(archive, { status: 200 });
          let firstChunk = true;
          return new Response(new ReadableStream({ pull(controller) {
            if (firstChunk) {
              firstChunk = false;
              controller.enqueue(archive.subarray(0, 8));
              return;
            }
            // Advance virtual time while the body is streaming, after headers arrived.
            t.mock.timers.tick(elapsedMs);
            signal.throwIfAborted();
            controller.enqueue(archive.subarray(8));
            controller.close();
          } }), { status: 200 });
        };
        const options = { home: root, stateRoot: join(root, "runtime"), enforcePlatform: false, probe: async () => {} };
        const installing = installFromFunctionalChannel({ ...options, channelUrl: "https://runtime.example/channels/local.json", expectedProduct: "live" });
        if (elapsedMs > 900_000) {
          await assert.rejects(installing, (error) => error instanceof BootstrapError && error.code === "download_interrupted");
          assert.equal(archiveAttempts, 1);
          assert.equal(existsSync(join(root, "runtime", "current.json")), false);
          const partials = readdirSync(join(root, "downloads"));
          assert.equal(partials.length, 1);
          assert.match(partials[0], /^runtime-[0-9a-f]{32}\.partial$/);
        } else {
          assert.equal((await installing).manifest.runtime_id, manifest.runtime_id);
          assert.equal(archiveAttempts, 2);
          assert.deepEqual(readdirSync(join(root, "downloads")), []);
        }
        assert.deepEqual(budgets, [120_000, 120_000, 900_000]);
      } finally {
        globalThis.fetch = originalFetch;
        rmSync(root, { recursive: true, force: true });
      }
    });
  }
}

test("a release that still carries the placeholder signature field installs and starts its Host with the old flag", () => {
  const current = structuredClone(JSON.parse(readFileSync(new URL("../../contracts/runtime/v1/examples/linux-example.json", import.meta.url), "utf8")));
  current.payload.target.archive_format = "zip";
  current.runtime_id = digest(canonicalBytes(current.payload));
  const legacy = { ...current, signatures: [{ algorithm: "ed25519", key_id: "functional-delivery", signature_base64: Buffer.alloc(64).toString("base64") }] };
  const options = { root: "/runtime", stateRoot: "/state", pluginStateRoot: "/plugins", liveStateRoot: "/live", marketplaceOrigin: "https://api.algorover.ai", environmentName: "production", hostPort: 1, liveDashboardPort: 2 };
  assert.equal(validateManifest(legacy, { enforcePlatform: false }), legacy);
  assert.equal(hostArguments({ ...options, manifest: legacy }).includes("--functional-unsigned"), true);
  assert.equal(validateManifest(current, { enforcePlatform: false }), current);
  assert.equal(hostArguments({ ...options, manifest: current }).includes("--functional-unsigned"), false);
  assert.throws(() => validateManifest({ ...current, unexpected: true }, { enforcePlatform: false }), { code: "manifest_invalid" });
});

test("channel download interruption is stable and removes partial bytes", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-channel-interrupted-"));
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response(new ReadableStream({ start(controller) { controller.enqueue(Buffer.from("partial")); controller.error(Object.assign(new Error("disk full"), { code: "ENOSPC" })); } }), { status: 200 });
    await assert.rejects(
      installFromFunctionalChannel({ home: root, stateRoot: join(root, "runtime"), channelUrl: "https://runtime.example/channels/local.json", expectedProduct: "live", enforcePlatform: false }),
      (error) => error instanceof BootstrapError && error.code === "disk_full",
    );
    assert.deepEqual(readdirSync(join(root, "downloads")), []);
  } finally {
    globalThis.fetch = originalFetch;
    rmSync(root, { recursive: true, force: true });
  }
});

test("runtime archive resumes after a dropped connection", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-archive-resume-"));
  const originalFetch = globalThis.fetch;
  try {
    const files = new Map([["runtime/python/bin/python3", Buffer.from("python")]]);
    const archive = zip(files);
    const payload = {
      schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: "1.2.3", symlink_policy: "dereference_and_forbid",
      archive_size: archive.length, archive_sha256: digest(archive), target: { os: "linux", arch: "amd64", minimum_os_version: null, libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
      python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "runtime/python/bin/python3", isolated: true, user_site_enabled: false }, profiles: ["live"], operation_registry_digest: `sha256:${"3".repeat(64)}`,
      components: [{ name: "python-runtime", version: "3.12.14", tree_digest: `sha256:${"4".repeat(64)}` }], capabilities: {}, files: [{ path: "runtime/python/bin/python3", kind: "file", size: 6, sha256: digest(Buffer.from("python")), executable: true }], sbom: { format: "spdx_json", path: "runtime/python/bin/python3", sha256: digest(Buffer.from("python")) },
    };
    const manifest = { runtime_id: digest(canonicalBytes(payload)), payload };
    const target = { os: "linux", arch: "amd64", runtime_id: manifest.runtime_id, release_version: "1.2.3", manifest_url: "https://runtime.example/releases/RUNTIME.json", archive_url: "https://runtime.example/releases/runtime.zip", archive_size: archive.length, archive_sha256: digest(archive) };
    const channel = { schema: "algorover-channel-v1", product: "live", channel: "local", bootstrap: { version: "1.0.0", url: "https://runtime.example/bootstrap.mjs", size: 1, sha256: digest(Buffer.from("b")) }, targets: [target] };
    const bodies = new Map([["https://runtime.example/channels/local.json", JSON.stringify(channel)], [target.manifest_url, JSON.stringify(manifest)]]);
    let archiveAttempts = 0;
    globalThis.fetch = async (url, init) => {
      if (String(url) !== target.archive_url) return new Response(bodies.get(String(url)), { status: 200 });
      archiveAttempts += 1;
      if (archiveAttempts === 1) {
        let sent = false;
        return new Response(new ReadableStream({ pull(controller) {
          if (!sent) {
            sent = true;
            controller.enqueue(archive.subarray(0, 8));
            setTimeout(() => controller.error(new Error("reset")), 0);
            return;
          }
        } }), { status: 200, headers: { "content-length": String(archive.length) } });
      }
      assert.equal(init.headers.Range, "bytes=8-");
      return new Response(archive.subarray(8), { status: 206, headers: { "content-range": `bytes 8-${archive.length - 1}/${archive.length}`, "content-length": String(archive.length - 8) } });
    };
    const installed = await installFromFunctionalChannel({
      home: root, stateRoot: join(root, "runtime"), enforcePlatform: false, probe: async () => {},
      channelUrl: "https://runtime.example/channels/local.json", expectedProduct: "live",
    });
    assert.equal(installed.manifest.runtime_id, manifest.runtime_id);
    assert.equal(archiveAttempts, 2);
    assert.deepEqual(readdirSync(join(root, "downloads")), []);
  } finally {
    globalThis.fetch = originalFetch;
    rmSync(root, { recursive: true, force: true });
  }
});

test("garbage collection keeps the current release and a release whose interpreter still runs", { skip: process.platform === "win32" }, async (t) => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-gc-"));
  try {
    const stateRoot = join(root, "runtime");
    const pluginRoot = join(root, "plugins");
    const manifests = [1, 2, 3, 4].map(value => {
      const payload = {
        schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: `1.0.${value}`,
        symlink_policy: "dereference_and_forbid", archive_size: 1, archive_sha256: digest(Buffer.from("archive")),
        target: { os: "linux", arch: "amd64", minimum_os_version: null, libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
        python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "payload", isolated: true, user_site_enabled: false },
        profiles: ["live"], operation_registry_digest: digest(Buffer.from("registry")), components: [], capabilities: {},
        files: [{ path: "payload", kind: "file", size: 7, sha256: digest(Buffer.from("fixture")), executable: true }],
        sbom: { format: "spdx_json", path: "payload", sha256: digest(Buffer.from("fixture")) },
      };
      return { runtime_id: digest(canonicalBytes(payload)), payload };
    });
    const ids = manifests.map(manifest => manifest.runtime_id);
    for (const manifest of manifests) {
      const release = join(stateRoot, "releases", manifest.runtime_id.slice(7, 23));
      mkdirSync(release, { recursive: true });
      writeFileSync(join(release, "payload"), "fixture");
      writeFileSync(join(release, "RUNTIME.json"), JSON.stringify(manifest));
    }
    // A task still finishing on an older Runtime keeps that release (D44).
    const interpreter = join(stateRoot, "releases", ids[2].slice(7, 23), "payload");
    copyFileSync("/bin/sleep", interpreter);
    chmodSync(interpreter, 0o755);
    const task = spawn(interpreter, ["30"], { stdio: "ignore" });
    t.after(() => task.kill("SIGKILL"));
    writeFileSync(join(stateRoot, "current.json"), JSON.stringify({ schema: "algorover-runtime-pointer-v1", current_runtime_id: ids[0], previous_runtime_id: ids[1] }));
    const stageIds = ["a".repeat(64), "b".repeat(64), "c".repeat(64)];
    for (const id of stageIds) mkdirSync(join(pluginRoot, "stages", id), { recursive: true });
    writeFileSync(join(pluginRoot, "current-live.json"), JSON.stringify({ current_stage_id: `sha256:${stageIds[0]}`, previous_stage_id: `sha256:${stageIds[1]}` }));
    const result = await garbageCollect({ stateRoot, pluginStateRoot: pluginRoot, maximumReleases: 2, maximumBytes: 1 });
    assert.deepEqual(result.removed, [ids[1], ids[3]].sort());
    assert.deepEqual(result.plugin_stages_removed, [stageIds[2]]);
    for (const id of [ids[0], ids[2]]) assert.equal(existsSync(join(stateRoot, "releases", id.slice(7, 23))), true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("a rewritten previous Runtime manifest does not block replacement", () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-previous-"));
  try {
    const stateRoot = join(root, "runtime");
    const manifest = gcManifest("1.0.0");
    manifest.payload.components = [{ name: "rewritten" }];
    writeRelease(stateRoot, manifest.runtime_id.slice(7, 23), manifest);
    assert.equal(previousRuntime(stateRoot, { value: {} }, manifest.runtime_id, "live"), null);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

function gcManifest(version) {
  const payload = {
    schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: version,
    symlink_policy: "dereference_and_forbid", archive_size: 1, archive_sha256: digest(Buffer.from("archive")),
    target: { os: "linux", arch: "amd64", minimum_os_version: null, libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
    python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "payload", isolated: true, user_site_enabled: false },
    profiles: ["live"], operation_registry_digest: digest(Buffer.from("registry")), components: [], capabilities: {},
    files: [{ path: "payload", kind: "file", size: 7, sha256: digest(Buffer.from("fixture")), executable: true }],
    sbom: { format: "spdx_json", path: "payload", sha256: digest(Buffer.from("fixture")) },
  };
  return { runtime_id: digest(canonicalBytes(payload)), payload };
}

function writeRelease(stateRoot, directory, manifest) {
  const release = join(stateRoot, "releases", directory);
  mkdirSync(release, { recursive: true });
  writeFileSync(join(release, "payload"), "fixture");
  writeFileSync(join(release, "RUNTIME.json"), JSON.stringify(manifest));
  return release;
}

test("garbage collection retires releases from before 16-digit names unless current or running", { skip: process.platform === "win32" }, async (t) => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-gc-legacy-"));
  try {
    const stateRoot = join(root, "runtime");
    const [current, idle, running, duplicate] = ["1.0.1", "1.0.2", "1.0.3", "1.0.4"].map(gcManifest);
    const pointTo = (manifest) => writeFileSync(join(stateRoot, "current.json"), JSON.stringify({ schema: "algorover-runtime-pointer-v1", current_runtime_id: manifest.runtime_id, previous_runtime_id: null }));
    // Before the first switch the pointer still names a legacy directory: it is never removed.
    const legacyCurrent = writeRelease(stateRoot, current.runtime_id.slice(7), current);
    writeRelease(stateRoot, idle.runtime_id.slice(7), idle);
    const interpreter = join(writeRelease(stateRoot, running.runtime_id.slice(7), running), "payload");
    copyFileSync("/bin/sleep", interpreter);
    chmodSync(interpreter, 0o755);
    const task = spawn(interpreter, ["30"], { stdio: "ignore" });
    t.after(() => task.kill("SIGKILL"));
    pointTo(current);
    // A generous policy still never keeps an idle legacy release as a rollback candidate.
    const first = await garbageCollect({ stateRoot, maximumReleases: 5 });
    assert.deepEqual(first.removed, [idle.runtime_id]);
    assert.deepEqual(first.retained, [current.runtime_id, running.runtime_id].sort());
    assert.equal(existsSync(legacyCurrent), true);
    // After the switch the current release has its 16-digit directory; a legacy copy of the
    // same Runtime (left by an interrupted earlier switch) is not protected by the pointer.
    renameSync(legacyCurrent, join(stateRoot, "releases", current.runtime_id.slice(7, 23)));
    writeRelease(stateRoot, current.runtime_id.slice(7), current);
    writeRelease(stateRoot, duplicate.runtime_id.slice(7, 23), duplicate);
    const second = await garbageCollect({ stateRoot, maximumReleases: 5 });
    assert.deepEqual(second.removed, [current.runtime_id]);
    assert.deepEqual(readdirSync(join(stateRoot, "releases")).sort(),
      [current.runtime_id.slice(7, 23), duplicate.runtime_id.slice(7, 23), running.runtime_id.slice(7)].sort());
    // A 16-digit directory must hold the Runtime its name abbreviates.
    const mismatched = writeRelease(stateRoot, "0".repeat(16), duplicate);
    await assert.rejects(garbageCollect({ stateRoot, maximumReleases: 5 }), (error) => {
      assert.equal(error.code, "runtime_identity_invalid");
      assert.deepEqual(error.details.paths, [mismatched]);
      const output = formatBootstrapError(error);
      assert.ok(output.includes(mismatched));
      assert.match(output, /--force yes/u);
      return true;
    });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("garbage collection deletes a rewritten release only when force is set", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-gc-force-"));
  try {
    const stateRoot = join(root, "runtime");
    const current = gcManifest("1.0.1");
    const damaged = gcManifest("1.0.2");
    damaged.payload.components = [{ name: "rewritten" }];
    const currentDir = writeRelease(stateRoot, current.runtime_id.slice(7, 23), current);
    const damagedDir = writeRelease(stateRoot, damaged.runtime_id.slice(7, 23), damaged);
    writeFileSync(join(stateRoot, "current.json"), JSON.stringify({ schema: "algorover-runtime-pointer-v1", current_runtime_id: current.runtime_id, previous_runtime_id: null }));
    await assert.rejects(garbageCollect({ stateRoot, maximumReleases: 1 }), (error) => {
      assert.equal(error.code, "runtime_identity_invalid");
      assert.deepEqual(error.details.paths, [damagedDir]);
      assert.equal(existsSync(damagedDir), true);
      return true;
    });
    const result = await garbageCollect({ stateRoot, maximumReleases: 1, force: true });
    assert.equal(existsSync(damagedDir), false);
    assert.equal(existsSync(currentDir), true);
    assert.deepEqual(result.forced, [damagedDir]);
    assert.deepEqual(result.retained, [current.runtime_id]);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("garbage collection removes known filesystem metadata without accepting unknown entries", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-metadata-"));
  try {
    const stateRoot = join(root, "runtime");
    const pluginRoot = join(root, "plugins");
    const runtimeId = `sha256:${"1".repeat(64)}`;
    mkdirSync(join(stateRoot, "releases", runtimeId.slice(7, 23)), { recursive: true });
    writeFileSync(join(stateRoot, "releases", ".DS_Store"), "finder metadata");
    mkdirSync(join(stateRoot, "releases", `.c-${"f".repeat(61)}`, "runtime"), { recursive: true });
    writeFileSync(join(stateRoot, "current.json"), JSON.stringify({ schema: "algorover-runtime-pointer-v1", current_runtime_id: runtimeId, previous_runtime_id: null }));
    mkdirSync(join(pluginRoot, "stages"), { recursive: true });
    writeFileSync(join(pluginRoot, "stages", "Thumbs.db"), "explorer metadata");

    await garbageCollect({ stateRoot, pluginStateRoot: pluginRoot });

    assert.equal(existsSync(join(stateRoot, "releases", ".DS_Store")), false);
    assert.equal(existsSync(join(stateRoot, "releases", `.c-${"f".repeat(61)}`)), false);
    assert.equal(existsSync(join(pluginRoot, "stages", "Thumbs.db")), false);
    writeFileSync(join(stateRoot, "releases", "unexpected.txt"), "must fail closed");
    await assert.rejects(
      garbageCollect({ stateRoot, pluginStateRoot: pluginRoot }),
      (error) => error instanceof BootstrapError && error.code === "runtime_release_root_invalid",
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("uninstall preserves product state, removes the services and waits for the v1 handover", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-uninstall-"));
  try {
    const stateRoot = join(root, "runtime");
    const pluginStateRoot = join(root, "plugins");
    const liveRoot = join(root, "live");
    mkdirSync(join(stateRoot, "releases"), { recursive: true });
    mkdirSync(pluginStateRoot, { recursive: true });
    mkdirSync(join(liveRoot, "runtime-live-process-jobs"), { recursive: true });
    writeFileSync(join(liveRoot, "account-data"), "preserve");
    const trading = (status) => writeFileSync(join(root, "bin", "algorover-launch"),
      `#!/bin/sh\ncase "$2" in --status) echo '${JSON.stringify(status)}' ;; *) echo '{"result":"not_running"}' ;; esac\n`);
    mkdirSync(join(root, "bin"), { recursive: true });
    trading({ running: true, work_open: true, engines: [] });
    writeFileSync(join(stateRoot, "services.json"), JSON.stringify({ schema: "algorover-services-v1", mode: "detached" }));
    const job = join(liveRoot, "runtime-live-process-jobs", `job_${"b".repeat(20)}.json`);
    writeFileSync(job, JSON.stringify({ state: "running", runtime_id: `sha256:${"1".repeat(64)}` }));
    const options = { stateRoot, pluginStateRoot, liveStateRoot: liveRoot, product: "live" };
    await assert.rejects(uninstallRuntime(options), (error) => error instanceof BootstrapError && error.code === "legacy_trading_state_present");
    writeFileSync(job, JSON.stringify({ state: "completed", runtime_id: `sha256:${"1".repeat(64)}` }));
    await assert.rejects(uninstallRuntime(options), (error) => error instanceof BootstrapError && error.code === "trading_work_open");
    trading({ running: false, work_open: false, engines: [] });
    const result = await uninstallRuntime(options);
    assert.equal(result.uninstalled, true);
    assert.equal(existsSync(pluginStateRoot), false);
    assert.equal(existsSync(join(root, "bin", "algorover-launch")), false);
    assert.equal(existsSync(join(stateRoot, "services.json")), false);
    assert.equal(readFileSync(join(liveRoot, "account-data"), "utf8"), "preserve");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("doctor is secret-free when Runtime state is incomplete", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-doctor-"));
  try {
    mkdirSync(join(root, "runtime"), { recursive: true });
    writeFileSync(join(root, "runtime", "channel.json"), JSON.stringify({ schema: "algorover-installed-channel-v1", channel: "local", runtime_id: `sha256:${"1".repeat(64)}` }));
    const value = await doctor({ stateRoot: join(root, "runtime"), pluginStateRoot: join(root, "plugins"), liveStateRoot: join(root, "live"), product: "live" });
    assert.equal(value.schema, "algorover-runtime-doctor-v1");
    assert.equal(value.runtime.runtime_id, null);
    assert.equal(value.channel.channel_id, null);
    const serialized = JSON.stringify(value);
    assert.equal(serialized.includes("bearer_token"), false);
    assert.equal(serialized.includes("live_app"), false);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("installs and reuses a signed Runtime without invoking system Python", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-"));
  try {
    const files = new Map([
      ["runtime/python/bin/python3", Buffer.from("bundled-python\n")],
      ["SBOM.spdx.json", Buffer.from("{}\n")],
    ]);
    const archive = join(root, "runtime.zip");
    writeFileSync(archive, zip(files));
    const payload = {
      schema: "algorover-runtime-manifest-v1",
      contract_version: { major: 1, minor: 0 },
      release_version: "1.0.0",
      symlink_policy: "dereference_and_forbid",
      archive_size: readFileSync(archive).length,
      archive_sha256: digest(readFileSync(archive)),
      target: { os: "linux", arch: "amd64", minimum_os_version: "ubuntu-22.04", libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
      python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "runtime/python/bin/python3", isolated: true, user_site_enabled: false },
      profiles: ["live"],
      operation_registry_digest: `sha256:${"1".repeat(64)}`,
      components: [{ name: "python-runtime", version: "3.12.14", tree_digest: `sha256:${"2".repeat(64)}` }],
      capabilities: { nautilus: { available: true, reason: null } },
      files: [...files].map(([path, value]) => ({ path, kind: "file", size: value.length, sha256: digest(value), executable: path.endsWith("python3") })).sort((left, right) => left.path.localeCompare(right.path)),
      sbom: { format: "spdx_json", path: "SBOM.spdx.json", sha256: digest(files.get("SBOM.spdx.json")) },
    };
    const manifest = { runtime_id: digest(canonicalBytes(payload)), payload };
    const manifestPath = join(root, "RUNTIME.json");
    writeFileSync(manifestPath, JSON.stringify(manifest));
    const stateRoot = join(root, "state");
    const probes = [];
    const options = { archivePath: archive, manifestPath, stateRoot, enforcePlatform: false, probe: async (runtimeRoot) => probes.push(runtimeRoot) };
    const installed = await installRuntime(options);
    assert.equal(installed.reused, false);
    assert.equal(readFileSync(join(installed.runtimeRoot, "runtime/python/bin/python3"), "utf8"), "bundled-python\n");
    assert.equal(JSON.parse(readFileSync(join(stateRoot, "current.json"), "utf8")).current_runtime_id, manifest.runtime_id);
    const reused = await installRuntime(options);
    assert.equal(reused.reused, true);
    assert.equal(probes.length, 2);
    // The probe loads the candidate at the depth the release directory will have.
    assert.match(basename(probes[0]), /^\.c-[0-9a-f]+$/u);
    assert.equal(basename(probes[0]).length, basename(installed.runtimeRoot).length);
    assert.equal(probes[1], installed.runtimeRoot);
    const secondPayload = { ...payload, release_version: "1.0.1" };
    const secondManifest = { runtime_id: digest(canonicalBytes(secondPayload)), payload: secondPayload };
    writeFileSync(manifestPath, JSON.stringify(secondManifest));
    const liveStateRoot = join(root, "live");
    await installRuntime({ ...options, liveStateRoot });
    writeFileSync(manifestPath, JSON.stringify(manifest));
    const downgraded = await installRuntime({ ...options, liveStateRoot });
    assert.equal(downgraded.reused, true);
    assert.equal(JSON.parse(readFileSync(join(stateRoot, "current.json"), "utf8")).current_runtime_id, manifest.runtime_id);
    writeFileSync(manifestPath, JSON.stringify(secondManifest));
    // Another Runtime whose ID shares the 16-digit prefix is neither reused nor replaced.
    const conflictRoot = join(root, "conflict");
    const occupied = join(conflictRoot, "releases", secondManifest.runtime_id.slice(7, 23));
    mkdirSync(occupied, { recursive: true });
    writeFileSync(join(occupied, "RUNTIME.json"), JSON.stringify({ runtime_id: `${secondManifest.runtime_id.slice(0, 23)}${"0".repeat(48)}` }));
    for (const repair of [false, true]) {
      await assert.rejects(installRuntime({ ...options, stateRoot: conflictRoot, repair }),
        (error) => error instanceof BootstrapError && error.code === "runtime_directory_conflict");
    }
    assert.deepEqual(readdirSync(join(conflictRoot, "releases")), [secondManifest.runtime_id.slice(7, 23)]);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("rejects an archive that differs from its manifest without changing the active pointer", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-tamper-"));
  try {
    const archive = join(root, "runtime.zip");
    const content = Buffer.from("python\n");
    writeFileSync(archive, zip(new Map([["runtime/python/bin/python3", content]])));
    const payload = {
      schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: "1.0.0", symlink_policy: "dereference_and_forbid",
      archive_size: readFileSync(archive).length, archive_sha256: digest(readFileSync(archive)),
      target: { os: "linux", arch: "amd64", minimum_os_version: null, libc_family: "glibc", minimum_libc_version: "2.35", archive_format: "zip" },
      python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: "runtime/python/bin/python3", isolated: true, user_site_enabled: false },
      profiles: ["live"], operation_registry_digest: `sha256:${"1".repeat(64)}`,
      components: [{ name: "python-runtime", version: "3.12.14", tree_digest: `sha256:${"2".repeat(64)}` }], capabilities: { nautilus: { available: true, reason: null } },
      files: [{ path: "runtime/python/bin/python3", kind: "file", size: content.length, sha256: digest(content), executable: true }],
      sbom: { format: "spdx_json", path: "runtime/python/bin/python3", sha256: digest(content) },
    };
    const manifestPath = join(root, "manifest.json");
    writeFileSync(manifestPath, JSON.stringify({ runtime_id: digest(canonicalBytes(payload)), payload }));
    writeFileSync(archive, Buffer.concat([readFileSync(archive), Buffer.from("tampered")]));
    await assert.rejects(
      installRuntime({ archivePath: archive, manifestPath, stateRoot: join(root, "state"), enforcePlatform: false, probe: async () => {} }),
      (error) => error instanceof BootstrapError && error.code === "archive_digest_mismatch",
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("rejects a healthy old Host after a new Runtime pointer is active", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-host-identity-"));
  const oldRuntime = `sha256:${"1".repeat(64)}`;
  const newRuntime = `sha256:${"2".repeat(64)}`;
  const server = createServer((_request, response) => {
    const body = JSON.stringify({
      jsonrpc: "2.0",
      id: "bootstrap-probe",
      result: {
        protocolVersion: "2025-06-18",
        serverInfo: { name: "algorover-runtime-live", version: "0.1.0", runtimeId: oldRuntime },
      },
    });
    response.writeHead(200, { "content-type": "application/json", "content-length": Buffer.byteLength(body) });
    response.end(body);
  });
  try {
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const address = server.address();
    const connection = join(root, "live.json");
    writeFileSync(connection, JSON.stringify({
      schema: "algorover-loopback-connection-v1",
      profile: "live",
      endpoint: `http://127.0.0.1:${address.port}/mcp/live`,
      bearer_token: "l".repeat(64),
      runtime_id: newRuntime,
    }));
    assert.equal(await probeConnection(connection, newRuntime), false);
    assert.equal(await probeConnection(connection, oldRuntime), false);
  } finally {
    server.close();
    rmSync(root, { recursive: true, force: true });
  }
});

function zip(files) {
  const local = [];
  const central = [];
  let offset = 0;
  for (const [name, value] of files) {
    const nameBytes = Buffer.from(name);
    const compressed = deflateRawSync(value, { level: 9 });
    const checksum = crc32(value);
    const header = Buffer.alloc(30);
    header.writeUInt32LE(0x04034b50, 0);
    header.writeUInt16LE(20, 4);
    header.writeUInt16LE(0x800, 6);
    header.writeUInt16LE(8, 8);
    header.writeUInt32LE(checksum, 14);
    header.writeUInt32LE(compressed.length, 18);
    header.writeUInt32LE(value.length, 22);
    header.writeUInt16LE(nameBytes.length, 26);
    local.push(header, nameBytes, compressed);
    const directory = Buffer.alloc(46);
    directory.writeUInt32LE(0x02014b50, 0);
    directory.writeUInt16LE(0x0314, 4);
    directory.writeUInt16LE(20, 6);
    directory.writeUInt16LE(0x800, 8);
    directory.writeUInt16LE(8, 10);
    directory.writeUInt32LE(checksum, 16);
    directory.writeUInt32LE(compressed.length, 20);
    directory.writeUInt32LE(value.length, 24);
    directory.writeUInt16LE(nameBytes.length, 28);
    directory.writeUInt32LE((0o100755 << 16) >>> 0, 38);
    directory.writeUInt32LE(offset, 42);
    central.push(directory, nameBytes);
    offset += header.length + nameBytes.length + compressed.length;
  }
  const centralBytes = Buffer.concat(central);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50, 0);
  end.writeUInt16LE(files.size, 8);
  end.writeUInt16LE(files.size, 10);
  end.writeUInt32LE(centralBytes.length, 12);
  end.writeUInt32LE(offset, 16);
  return Buffer.concat([...local, centralBytes, end]);
}

function crc32(value) {
  let crc = 0xffffffff;
  for (const byte of value) {
    crc ^= byte;
    for (let bit = 0; bit < 8; bit += 1) crc = (crc >>> 1) ^ (0xedb88320 & -(crc & 1));
  }
  return (crc ^ 0xffffffff) >>> 0;
}

test("a failed download keeps the fetch cause, step and proxy state in the error output", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bootstrap-download-cause-"));
  const server = createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const port = server.address().port;
  server.close();
  await once(server, "close");
  try {
    const options = { home: root, stateRoot: join(root, "runtime"), enforcePlatform: false, probe: async () => {}, expectedProduct: "live" };
    await assert.rejects(installFromFunctionalChannel({ ...options, channelUrl: `http://127.0.0.1:${port}/live/channels/local.json` }), (error) => {
      assert.equal(error.code, "channel_unavailable");
      assert.equal(error.details.cause, "ECONNREFUSED");
      assert.equal(error.details.step, "channel");
      assert.equal(error.details.system_proxy, process.platform === "win32" ? error.details.system_proxy : null);
      assert.match(formatBootstrapError(error), /^AlgoRover bootstrap: channel_unavailable\nAlgoRover bootstrap detail: cause=ECONNREFUSED step=channel system_proxy=(?:unknown|enabled|disabled)$/mu);
      return true;
    });
    const timeout = new BootstrapError("download_timeout", "Runtime source is unavailable", { cause: "UND_ERR_CONNECT_TIMEOUT", step: "archive", system_proxy: "enabled" });
    assert.match(formatBootstrapError(timeout), /^AlgoRover bootstrap detail: cause=UND_ERR_CONNECT_TIMEOUT step=archive system_proxy=enabled$/mu);
    // Codes without download details keep their single-line output.
    assert.equal(formatBootstrapError(new BootstrapError("channel_unavailable", "x")), "AlgoRover bootstrap: channel_unavailable\n");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
