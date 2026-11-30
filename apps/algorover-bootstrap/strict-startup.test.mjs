import assert from "node:assert/strict";
import { createHash, randomUUID } from "node:crypto";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { existsSync, mkdtempSync, mkdirSync, readFileSync, readdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { canonicalBytes, cli, doctor, installFromFunctionalChannel, installRuntime, probeConnection, stopHost, withLifecycleLock } from "./bootstrap.mjs";
import { LifecycleTransaction } from "./lifecycle.mjs";
import { launcherPath } from "./services.mjs";

// Never register real user services from tests (D41).
process.env.ALGOROVER_SERVICE_MODE = "detached";

const digest = (bytes) => `sha256:${createHash("sha256").update(bytes).digest("hex")}`;
const bootstrapPath = new URL("./bootstrap.mjs", import.meta.url).pathname;

function fixture(root, version, { stubborn = false, legacy = false } = {}) {
  const code = `#!${process.execPath}
const fs=require('node:fs'),path=require('node:path'),http=require('node:http');
const args=process.argv.slice(2), get=k=>args[args.indexOf(k)+1];
const readJson=(file,fallback)=>{try{return JSON.parse(fs.readFileSync(file,'utf8'))}catch{return fallback}};
if(args.includes('-c')) process.exit(0);
if(args.includes('-m') && get('-m')==='algorover.tradingd') {
 const home=process.env.ALGOROVER_HOME; fs.mkdirSync(home,{recursive:true}); const trading=readJson(path.join(home,'fixture-trading.json'),{running:false,work_open:false});
 const control=['--status','--drain','--resume-after-upgrade'].find(flag=>args.includes(flag));
 if(!control) process.exit(0);
 fs.appendFileSync(path.join(home,'fixture-trading-calls.jsonl'),JSON.stringify({control,hold:args.includes('--hold-upgrade'),runtime:process.env.ALGOROVER_RUNTIME_ID})+'\\n');
 const result=control==='--status'?{schema:'algorover-tradingd-status-v1',running:trading.running,state:trading.running?'running':null,work_open:trading.work_open,upgrade_pending:false,engines:trading.engines??[]}
  :{schema:'algorover-tradingd-control-v1',result:control==='--drain'?(trading.running?'drained':'not_running'):'resumed'};
 if(control==='--drain') fs.writeFileSync(path.join(home,'fixture-trading.json'),JSON.stringify({...trading,running:false}));
 process.stdout.write(JSON.stringify(result)+'\\n');
 process.exit(0);
}
if(args.includes('-m') && get('-m')==='algorover.runtime_maintenance') {
 const operation=args[args.indexOf('-m')+2], file=path.join(get('--state-root'),'legacy-fixture.json'), state=readJson(file,{jobs:[]});
 if(operation==='stop') {state.jobs=state.jobs.map(job=>job.job_ref===get('--job-ref')?{...job,state:'stopped'}:job);fs.writeFileSync(file,JSON.stringify(state));}
 const jobs=state.jobs.map(job=>({job_ref:job.job_ref,account_ref:job.account_ref,kind:job.kind,runtime_id:get('--runtime-id'),runtime_in_use:job.state==='running',process_evidence:job.state==='running'?'running':'exited'}));
 process.stdout.write(JSON.stringify({schema:'algorover-live-maintenance-v1',jobs,pinned_runtime_ids:jobs.some(job=>job.runtime_in_use)?[get('--runtime-id')]:[]}));
 process.exit(0);
}
const state=get('--runtime-state-root'), plugins=get('--plugin-state-root');
const id=args.includes('--runtime-id')?get('--runtime-id'):JSON.parse(fs.readFileSync(path.join(state,'current.json'))).current_runtime_id;
fs.mkdirSync(path.join(plugins,'connections'),{recursive:true});
const token='t'.repeat(64),app='a'.repeat(64);
if(${stubborn}) process.on('SIGTERM',()=>{});
const server=http.createServer((request,response)=>{
 response.setHeader('Content-Type','application/json');
 if(request.url==='/host/stop') {if(${stubborn}){response.writeHead(409);response.end('{}');return;}response.writeHead(202);response.end(JSON.stringify({stopping:true,runtime_id:id}));setTimeout(()=>server.close(()=>process.exit(0)),10);return;}
 if(request.url==='/host/status') {response.end(JSON.stringify({runtime_id:id,pid:process.pid}));return;}
 if(request.url==='/host/quiesce') {response.end(JSON.stringify({maintenance:true,blockers:[]}));return;}
 if(request.url==='/host/resume') {response.end(JSON.stringify({maintenance:false,blockers:[]}));return;}
 if(request.url==='/mcp/live') {response.end(JSON.stringify({result:{serverInfo:{runtimeId:id}}}));return;}
 response.writeHead(404);response.end('{}');
});
server.listen(0,'127.0.0.1',()=>{
 fs.writeFileSync(path.join(state,'host.lock'),JSON.stringify({pid:process.pid}));
 fs.writeFileSync(path.join(plugins,'connection-authority.json'),JSON.stringify({'live_app':app}),{mode:0o600});
 fs.writeFileSync(path.join(plugins,'connections','live.json'),JSON.stringify({schema:'algorover-loopback-connection-v1',profile:'live',endpoint:'http://127.0.0.1:'+server.address().port+'/mcp/live',bearer_token:token,runtime_id:id}),{mode:0o600});
});
`;
  const bytes = Buffer.from(code);
  const filename = "runtime/python/bin/python3";
  const entries = [[filename, bytes], ...(legacy ? [["runtime/lib/algorover/runtime_maintenance.py", Buffer.from("# v1 maintenance entry\n")]] : [])];
  const archive = zipFiles(entries);
  const payload = {
    schema: "algorover-runtime-manifest-v1", contract_version: { major: 1, minor: 0 }, release_version: version,
    symlink_policy: "dereference_and_forbid", archive_size: archive.length, archive_sha256: digest(archive),
    target: { os: process.platform === "darwin" ? "macos" : "linux", arch: process.arch === "arm64" ? "arm64" : "amd64", minimum_os_version: null, libc_family: process.platform === "linux" ? "glibc" : null, minimum_libc_version: process.platform === "linux" ? "2.35" : null, archive_format: "zip" },
    python: { implementation: "cpython", version: "3.12.14", abi: "cp312", executable: filename, isolated: true, user_site_enabled: false },
    profiles: ["live"], operation_registry_digest: `sha256:${"1".repeat(64)}`, components: [{ name: "fixture", version, tree_digest: digest(bytes) }], capabilities: {},
    files: entries.map(([path, content]) => ({ path, kind: "file", size: content.length, sha256: digest(content), executable: path === filename })),
    sbom: { format: "spdx_json", path: filename, sha256: digest(bytes) },
  };
  const manifest = { runtime_id: digest(canonicalBytes(payload)), payload };
  const manifestPath = join(root, `live-${version}.json`);
  const archivePath = join(root, `live-${version}.zip`);
  writeFileSync(manifestPath, JSON.stringify(manifest));
  writeFileSync(archivePath, archive);
  return { manifest, archive, manifestPath, archivePath, enforcePlatform: false, probe: async () => {} };
}

async function channelServer(selected) {
  let current = selected;
  const releases = new Map([[selected.manifest.payload.release_version, selected]]);
  const requests = [];
  const server = createServer((request, response) => {
    requests.push(request.url);
    const base = `http://127.0.0.1:${server.address().port}`;
    if (request.url === "/channel") {
      const m = current.manifest;
      response.end(JSON.stringify({ schema: "algorover-channel-v1", product: "live", channel: "production", bootstrap: { version: m.payload.release_version, url: `${base}/bootstrap`, size: 1, sha256: digest(Buffer.from("b")) }, targets: [{ os: m.payload.target.os, arch: m.payload.target.arch, runtime_id: m.runtime_id, release_version: m.payload.release_version, manifest_url: `${base}/manifest`, archive_url: `${base}/archive`, archive_sha256: m.payload.archive_sha256, archive_size: m.payload.archive_size }] }));
    } else if (request.url.startsWith("/releases/")) {
      const selectedRelease = releases.get(request.url.split("/")[2]);
      if (!selectedRelease) { response.writeHead(404); response.end(); }
      else response.end(request.url.endsWith("RUNTIME.json") ? JSON.stringify(selectedRelease.manifest) : selectedRelease.archive);
    } else if (request.url === "/manifest") response.end(JSON.stringify(current.manifest));
    else if (request.url === "/archive") response.end(current.archive);
    else { response.writeHead(404); response.end(); }
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return { server, url: `http://127.0.0.1:${server.address().port}/channel`, requests, select: (value) => { current = value; releases.set(value.manifest.payload.release_version, value); } };
}

function run(home, channel, selected, command = "ensure-start", extra = []) {
  const args = [bootstrapPath, command, "--runtime-home", home, "--product", "live", "--environment", "production", "--channel-url", channel, "--expected-product-version", selected.manifest.payload.release_version, "--expected-runtime-id", selected.manifest.runtime_id, "--live-state-root", join(home, "live-state"), "--marketplace-origin", "https://api.algorover.ai"];
  args.push(...extra);
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, args, { stdio: ["ignore", "pipe", "pipe"], env: { LANG: "en_US.UTF-8", ALGOROVER_SERVICE_MODE: "detached" } });
    let stdout = "", stderr = "";
    child.stdout.on("data", (value) => { stdout += value; });
    child.stderr.on("data", (value) => { stderr += value; });
    child.on("error", reject);
    const timer = setTimeout(() => { child.kill("SIGKILL"); reject(new Error("fixture lifecycle timed out")); }, 25000);
    child.on("close", (code) => { clearTimeout(timer); resolve({ code, stdout, stderr }); });
  });
}

function choiceArgs(result, action = "stop_and_continue") {
  assert.equal(result.code, 0, result.stderr);
  const outcome = JSON.parse(result.stdout);
  assert.equal(outcome.state, "awaiting_confirmation");
  assert.ok(outcome.switch.jobs.length > 0);
  return ["--switch-action", action, "--operation-id", outcome.switch.operation_id, "--snapshot-digest", outcome.switch.snapshot_digest];
}

const tradingCalls = (home) => { try { return readFileSync(join(home, "live-state", "fixture-trading-calls.jsonl"), "utf8").trim().split("\n").filter(Boolean).map((line) => JSON.parse(line)); } catch { return []; } };
const setTrading = (home, value) => { mkdirSync(join(home, "live-state"), { recursive: true }); writeFileSync(join(home, "live-state", "fixture-trading.json"), JSON.stringify(value)); };

test(`stopped exact Runtime starts offline without replacement or historical-job inspection`, { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-exact-start-"));
  const selected = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(selected);
  try {
    const first = await run(home, channel.url, selected);
    assert.equal(first.code, 0, first.stderr);
    assert.equal(await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live"), true);
    const jobs = join(home, "live-state", "runtime-live-process-jobs");
    mkdirSync(jobs, { recursive: true });
    // Opening the existing installation must not consult or mutate execution history.
    writeFileSync(join(jobs, "job_history.json"), JSON.stringify({ state: "running", note: "historical fixture" }));
    const transaction = new LifecycleTransaction(join(home, "runtime"), "1.2.10", [selected.manifest.runtime_id]);
    transaction.advance("prepare", { cutover_started: false });
    const requests = channel.requests.length;
    const result = await run(home, channel.url, selected);
    assert.equal(result.code, 0, result.stderr);
    assert.equal(JSON.parse(result.stdout).runtime_id, selected.manifest.runtime_id);
    assert.equal(JSON.parse(result.stdout).host.runtimeId, selected.manifest.runtime_id);
    assert.equal(channel.requests.length, requests);
    assert.equal(JSON.parse(readFileSync(join(jobs, "job_history.json"))).state, "running");
  } finally {
    await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});
test(`complete same-root upgrade, concurrent reuse and lower-version replacement`, { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-strict-e2e-"));
  const first = fixture(root, "1.2.7"), second = fixture(root, "1.2.8");
  const channel = await channelServer(first);
  const home = join(root, "home"), connection = join(home, "plugins/connections", "live.json");
  try {
    const installed = await run(home, channel.url, first);
    assert.equal(installed.code, 0, installed.stderr);
    assert.equal(await probeConnection(connection, first.manifest.runtime_id), true);
    channel.select(second);
    // Replacing an idle Host needs no confirmation (D47); concurrent sessions serialize on the lifecycle lock.
    const updates = await Promise.all([run(home, channel.url, second), run(home, channel.url, second)]);
    for (const result of updates) assert.equal(result.code, 0, result.stderr);
    assert.equal(await probeConnection(connection, second.manifest.runtime_id), true);
    assert.equal(await probeConnection(connection, first.manifest.runtime_id), false);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, second.manifest.runtime_id);
    const replaced = await run(home, channel.url, first, "update");
    assert.equal(replaced.code, 0, replaced.stderr);
    assert.equal(await probeConnection(connection, first.manifest.runtime_id), true);
    assert.equal(await probeConnection(connection, second.manifest.runtime_id), false);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, first.manifest.runtime_id);
  } finally {
    try { const c = JSON.parse(readFileSync(connection)); await stopHost(join(home, "plugins"), c.runtime_id, "live"); } catch { /* fixture may have failed before startup */ }
    channel.server.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("registered Host can be stopped after a historical installer lost current.json", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-pointer-recovery-"));
  const selected = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(selected);
  try {
    assert.equal((await run(home, channel.url, selected)).code, 0);
    rmSync(join(home, "runtime/current.json"));
    const stopped = await run(home, channel.url, selected, "stop");
    assert.equal(stopped.code, 0, stopped.stderr);
    assert.equal(JSON.parse(stopped.stdout).stopped, true);
    assert.equal(JSON.parse(stopped.stdout).running, false);
    assert.equal(await probeConnection(join(home, "plugins/connections/live.json"), selected.manifest.runtime_id), false);
  } finally {
    await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("open trading work asks first; defer keeps the old service; the switch drains, holds and resumes trading", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-deferred-switch-"));
  const old = fixture(root, "1.2.8"), target = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old), plugins = join(home, "plugins"), connection = join(plugins, "connections/live.json");
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    setTrading(home, { running: true, work_open: true });
    rmSync(join(home, "live-state", "fixture-trading-calls.jsonl"), { force: true });
    channel.select(target);
    const awaiting = await run(home, channel.url, target);
    const selection = JSON.parse(awaiting.stdout).switch;
    assert.deepEqual(selection.jobs, [{ job_ref: "trading_service", runtime_id: old.manifest.runtime_id, kind: "trading" }]);
    assert.ok(readdirSync(join(home, "runtime/prepared/releases")).includes(target.manifest.runtime_id.slice(7, 23)));
    const deferred = await run(home, channel.url, target, "ensure-start", choiceArgs(awaiting, "defer"));
    assert.equal(JSON.parse(deferred.stdout).state, "deferred");
    assert.equal(await probeConnection(connection, old.manifest.runtime_id), true);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, old.manifest.runtime_id);
    assert.equal(tradingCalls(home).some((call) => call.control === "--drain"), false, "deferring never drains");
    const forged = choiceArgs(awaiting).map((value) => value === selection.snapshot_digest ? `sha256:${"f".repeat(64)}` : value);
    assert.match((await run(home, channel.url, target, "ensure-start", forged)).stderr, /runtime_switch_selection_stale/);
    const completed = await run(home, channel.url, target, "ensure-start", choiceArgs(awaiting));
    assert.equal(completed.code, 0, completed.stderr);
    assert.equal(await probeConnection(connection, target.manifest.runtime_id), true);
    assert.equal(JSON.parse(completed.stdout).trading, "resumed");
    const controls = tradingCalls(home).filter((call) => call.control !== "--status");
    assert.deepEqual(controls.map(({ control, hold, runtime }) => [control, hold, runtime]),
      [["--drain", true, old.manifest.runtime_id], ["--resume-after-upgrade", false, target.manifest.runtime_id]]);
  } finally {
    try { const c = JSON.parse(readFileSync(connection)); await stopHost(plugins, c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("an engine that does not respond stops the upgrade before anything changes", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-stuck-engine-"));
  const old = fixture(root, "1.2.8"), target = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old), connection = join(home, "plugins/connections/live.json");
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    setTrading(home, { running: true, work_open: false, engines: [{ trading_account_key: "ta_x", process: "unresponsive", engine: null, reason: null }] });
    channel.select(target);
    const refused = await run(home, channel.url, target);
    assert.match(refused.stderr, /trading_engine_unresponsive/);
    assert.equal(await probeConnection(connection, old.manifest.runtime_id), true);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, old.manifest.runtime_id);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/lifecycle.json"))).cutover_started, false);
  } finally {
    try { const c = JSON.parse(readFileSync(connection)); await stopHost(join(home, "plugins"), c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("new target already running before commit is reused without another shutdown", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-switch-commit-"));
  const target = fixture(root, "1.2.10"), home = join(root, "home"), channel = await channelServer(target);
  try {
    assert.equal((await run(home, channel.url, target)).code, 0);
    const pid = JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid;
    const old = fixture(root, "1.2.8");
    const restored = await installRuntime({ ...old, stateRoot: join(root, "old-install"), activate: false });
    renameSync(restored.runtimeRoot, join(home, "runtime/releases", old.manifest.runtime_id.slice(7, 23)));
    writeFileSync(join(home, "runtime/current.json"), JSON.stringify({ schema: "algorover-runtime-pointer-v1", current_runtime_id: old.manifest.runtime_id, previous_runtime_id: null }));
    const journal = new LifecycleTransaction(join(home, "runtime"), "1.2.10", [target.manifest.runtime_id]);
    journal.advance("commit", { target_runtime_id: target.manifest.runtime_id, cutover_started: true });
    const resumed = await run(home, channel.url, target);
    assert.equal(resumed.code, 0, resumed.stderr);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid, pid);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/lifecycle.json"))).phase, "ready");
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, target.manifest.runtime_id);
  } finally {
    await stopHost(join(home, "plugins"), target.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("an unresponsive old Host is stopped by its identity; another Runtime is untouched", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-force-switch-"));
  const old = fixture(root, "1.2.8", { stubborn: true }), target = fixture(root, "1.2.10");
  const channel = await channelServer(old), home = join(root, "home"), other = join(root, "other");
  let oldPid;
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    oldPid = JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid;
    // A separate state root and interpreter must remain untouched.
    assert.equal((await run(other, channel.url, target)).code, 1); // target is not published yet
    channel.select(target);
    assert.equal((await run(other, channel.url, target)).code, 0);
    const result = await run(home, channel.url, target);
    assert.equal(result.code, 0, result.stderr);
    assert.equal(JSON.parse(result.stdout).runtime_id, target.manifest.runtime_id);
    assert.throws(() => process.kill(oldPid, 0), { code: "ESRCH" });
    assert.equal(await probeConnection(join(other, "plugins/connections/live.json"), target.manifest.runtime_id), true);
  } finally {
    if (oldPid) { try { process.kill(oldPid, "SIGKILL"); } catch {} }
    await stopHost(join(home, "plugins"), target.manifest.runtime_id, "live");
    await stopHost(join(other, "plugins"), target.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("failed preparation leaves the old Host and current pointer unchanged", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-prepare-preserve-"));
  const old = fixture(root, "1.2.8"), missing = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old);
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    const result = await run(home, channel.url, missing);
    assert.notEqual(result.code, 0);
    assert.equal(await probeConnection(join(home, "plugins/connections/live.json"), old.manifest.runtime_id), true);
    assert.equal(JSON.parse(readFileSync(join(home, "runtime/current.json"))).current_runtime_id, old.manifest.runtime_id);
    const journal = JSON.parse(readFileSync(join(home, "runtime/lifecycle.json")));
    assert.equal(journal.cutover_started, false);
    assert.equal(journal.selection ?? null, null);
  } finally {
    await stopHost(join(home, "plugins"), old.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("running tasks neither block nor stop the upgrade; cleanup failure does not undo success", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-switch-running-task-"));
  const old = fixture(root, "1.2.8"), target = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old), plugins = join(home, "plugins"), connection = join(plugins, "connections/live.json");
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    const jobs = join(home, "live-state/runtime-jobs");
    mkdirSync(jobs, { recursive: true });
    const jobRef = `job_${"n".repeat(24)}`;
    const record = JSON.stringify({ job_ref: jobRef, state: "running", kind: "backtest.start" });
    writeFileSync(join(jobs, `${jobRef}.json`), record);
    writeFileSync(join(home, "runtime/releases/unknown-file"), "must be retained");
    channel.select(target);
    const completed = await run(home, channel.url, target);
    assert.equal(completed.code, 0, completed.stderr);
    assert.equal(JSON.parse(completed.stdout).lifecycle.phase, "ready");
    assert.equal(JSON.parse(completed.stdout).lifecycle.cleanup_pending, true);
    assert.equal(await probeConnection(connection, target.manifest.runtime_id), true);
    // The task finishes on the old Runtime and the new Host reads its record (D44).
    assert.equal(readFileSync(join(jobs, `${jobRef}.json`), "utf8"), record);
    assert.equal(readFileSync(join(home, "runtime/releases/unknown-file"), "utf8"), "must be retained");
  } finally {
    try { const c = JSON.parse(readFileSync(connection)); await stopHost(plugins, c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("an installation from before 16-digit release names upgrades in place and leaves no legacy directory", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-legacy-release-"));
  const old = fixture(root, "1.2.8"), target = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old), plugins = join(home, "plugins"), connection = join(plugins, "connections/live.json");
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    // Rebuild what an earlier Bootstrap left: the release under its whole digest, the
    // launcher pointing into it, and the Host running from there.
    assert.equal(await stopHost(plugins, old.manifest.runtime_id, "live"), true);
    const short = join(home, "runtime/releases", old.manifest.runtime_id.slice(7, 23));
    const legacy = join(home, "runtime/releases", old.manifest.runtime_id.slice(7));
    renameSync(short, legacy);
    const launcher = launcherPath(home);
    writeFileSync(launcher, readFileSync(launcher, "utf8").replaceAll(short, legacy));
    spawn("/bin/sh", [launcher, "host"], { detached: true, stdio: "ignore", env: { LANG: "en_US.UTF-8" } }).unref();
    const deadline = Date.now() + 10000;
    while (!await probeConnection(connection, old.manifest.runtime_id) && Date.now() < deadline) await new Promise((accept) => setTimeout(accept, 50));
    assert.equal(await probeConnection(connection, old.manifest.runtime_id), true);
    const oldPid = JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid;
    channel.select(target);
    const completed = await run(home, channel.url, target);
    assert.equal(completed.code, 0, completed.stderr);
    assert.equal(JSON.parse(completed.stdout).lifecycle.phase, "ready");
    assert.equal(await probeConnection(connection, target.manifest.runtime_id), true);
    assert.throws(() => process.kill(oldPid, 0), { code: "ESRCH" });
    assert.deepEqual(readdirSync(join(home, "runtime/releases")), [target.manifest.runtime_id.slice(7, 23)]);
  } finally {
    try { const c = JSON.parse(readFileSync(connection)); await stopHost(plugins, c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("v1 handover: running old trading tasks are confirmed, stopped through the old Runtime and archived", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-v1-handover-"));
  const old = fixture(root, "1.2.8", { legacy: true }), next = fixture(root, "1.2.10");
  const channel = await channelServer(old), home = join(root, "home");
  const account = "a".repeat(64), liveRoot = join(home, "live-state"), jobRef = `job_${"l".repeat(24)}`;
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    const jobs = join(liveRoot, "runtime-live-process-jobs");
    mkdirSync(jobs, { recursive: true });
    writeFileSync(join(jobs, `${jobRef}.json`), JSON.stringify({ job_ref: jobRef, state: "running" }));
    writeFileSync(join(liveRoot, "legacy-fixture.json"), JSON.stringify({ jobs: [{ job_ref: jobRef, account_ref: account, kind: "live.start", state: "running" }] }));
    const strategy = join(liveRoot, "accounts", account, "strategies", "alpha");
    for (const [run_id, mode] of [["live-0001", "live"], ["backtest-0001", "backtest"]]) {
      mkdirSync(join(strategy, "runs", run_id), { recursive: true });
      writeFileSync(join(strategy, "runs", run_id, "run.json"), JSON.stringify({ run_id, mode }));
    }
    writeFileSync(join(strategy, "running.json"), "{}");
    mkdirSync(join(liveRoot, "accounts", account, "strategies", ".locks"), { recursive: true });
    writeFileSync(join(liveRoot, "accounts", account, "strategies", ".locks", "trading-start.lock"), "");
    channel.select(next);
    const blocked = await run(home, channel.url, next);
    assert.deepEqual(JSON.parse(blocked.stdout).switch.jobs.map((job) => job.job_ref), [jobRef]);
    assert.ok(existsSync(jobs), "nothing moves before the user confirms");
    const upgraded = await run(home, channel.url, next, "ensure-start", choiceArgs(blocked));
    assert.equal(upgraded.code, 0, upgraded.stderr);
    assert.equal(JSON.parse(upgraded.stdout).runtime_id, next.manifest.runtime_id);
    assert.equal(JSON.parse(readFileSync(join(liveRoot, "legacy-fixture.json"))).jobs[0].state, "stopped");
    const [stamp] = readdirSync(join(liveRoot, "tradingd", "legacy"));
    const archive = join(liveRoot, "tradingd", "legacy", stamp);
    assert.ok(existsSync(join(archive, "runtime-live-process-jobs", `${jobRef}.json`)));
    assert.ok(existsSync(join(archive, "accounts", account, "strategies", "alpha", "runs", "live-0001", "run.json")));
    assert.ok(existsSync(join(archive, "accounts", account, "strategies", "alpha", "running.json")));
    assert.ok(existsSync(join(archive, "accounts", account, "strategies", ".locks", "trading-start.lock")));
    assert.ok(existsSync(join(strategy, "runs", "backtest-0001", "run.json")), "backtests stay");
    assert.equal(existsSync(jobs), false);
  } finally {
    try { const c = JSON.parse(readFileSync(join(home, "plugins/connections/live.json"))); await stopHost(join(home, "plugins"), c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("v1 handover: old tasks that already exited need no confirmation and are archived", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-v1-exited-"));
  const old = fixture(root, "1.2.8", { legacy: true }), target = fixture(root, "1.2.10"), home = join(root, "home");
  const channel = await channelServer(old), liveRoot = join(home, "live-state"), jobRef = `job_${"e".repeat(24)}`;
  try {
    assert.equal((await run(home, channel.url, old)).code, 0);
    mkdirSync(join(liveRoot, "runtime-live-process-jobs"), { recursive: true });
    writeFileSync(join(liveRoot, "runtime-live-process-jobs", `${jobRef}.json`), JSON.stringify({ job_ref: jobRef, state: "unknown" }));
    writeFileSync(join(liveRoot, "legacy-fixture.json"), JSON.stringify({ jobs: [{ job_ref: jobRef, account_ref: "a".repeat(64), kind: "demo.start", state: "unknown" }] }));
    channel.select(target);
    const upgraded = await run(home, channel.url, target);
    assert.equal(upgraded.code, 0, upgraded.stderr);
    assert.equal(JSON.parse(upgraded.stdout).runtime_id, target.manifest.runtime_id);
    assert.equal(existsSync(join(liveRoot, "runtime-live-process-jobs")), false);
    assert.equal(readdirSync(join(liveRoot, "tradingd", "legacy")).length, 1);
    assert.equal(await probeConnection(join(home, "plugins/connections/live.json"), target.manifest.runtime_id), true);
  } finally {
    try { const c = JSON.parse(readFileSync(join(home, "plugins/connections/live.json"))); await stopHost(join(home, "plugins"), c.runtime_id, "live"); } catch {}
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("repair resumes offline after old directory retirement and before candidate move", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-repair-interrupted-"));
  const selected = fixture(root, "1.2.10"), home = join(root, "home"), stateRoot = join(home, "runtime");
  const channel = await channelServer(selected);
  try {
    assert.equal((await run(home, channel.url, selected)).code, 0);
    assert.equal(await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live"), true);
    await installRuntime({ ...selected, stateRoot: join(stateRoot, "prepared"), activate: false });
    const journal = new LifecycleTransaction(stateRoot, "1.2.10", [selected.manifest.runtime_id]);
    const retired = `${selected.manifest.runtime_id.slice(7, 23)}-${randomUUID()}`;
    journal.advance("retire", { cutover_started: true, target_runtime_id: selected.manifest.runtime_id, retired_directory: retired });
    mkdirSync(join(stateRoot, "retired"), { recursive: true });
    renameSync(join(stateRoot, "releases", selected.manifest.runtime_id.slice(7, 23)), join(stateRoot, "retired", retired));
    channel.server.close(); await once(channel.server, "close");
    const resumed = await run(home, channel.url, selected, "repair");
    assert.equal(resumed.code, 0, resumed.stderr);
    const result = JSON.parse(resumed.stdout);
    assert.equal(result.lifecycle.operation_id, journal.value.operation_id);
    assert.equal(result.lifecycle.phase, "ready");
    assert.equal(result.runtime_id, selected.manifest.runtime_id);
  } finally {
    await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("bound channel rejects another build", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-bound-channel-"));
  const first = fixture(root, "1.2.7"), second = fixture(root, "1.2.8");
  const channel = await channelServer(second);
  const stateRoot = join(root, "runtime");
  try {
    await installRuntime({ ...first, stateRoot });
    await assert.rejects(installFromFunctionalChannel({ home: root, stateRoot, channelUrl: channel.url, expectedProduct: "live", expectedProductVersion: "1.2.8", expectedRuntimeIds: [first.manifest.runtime_id], enforcePlatform: false, probe: async () => {} }), { code: "runtime_identity_incompatible" });
    assert.deepEqual(channel.requests, ["/channel"]);
    assert.equal(JSON.parse(readFileSync(join(stateRoot, "current.json"))).current_runtime_id, first.manifest.runtime_id);
    assert.deepEqual(readdirSync(join(root, "downloads")), []);
  } finally { channel.server.close(); rmSync(root, { recursive: true, force: true }); }
});

test("repair restores damaged same-ID files and restarts the owned Host", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-repair-e2e-"));
  const selected = fixture(root, "1.2.8");
  const channel = await channelServer(selected), home = join(root, "home");
  const connection = join(home, "plugins/connections/live.json");
  try {
    const first = await run(home, channel.url, selected);
    assert.equal(first.code, 0, first.stderr);
    const owner = JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid;
    const python = join(home, "runtime/releases", selected.manifest.runtime_id.slice(7, 23), "runtime/python/bin/python3");
    const original = readFileSync(python);
    writeFileSync(python, "corrupt");
    const repaired = await run(home, channel.url, selected, "repair");
    assert.equal(repaired.code, 0, repaired.stderr);
    assert.deepEqual(readFileSync(python), original);
    assert.notEqual(JSON.parse(readFileSync(join(home, "runtime/host.lock"))).pid, owner);
    assert.equal(await probeConnection(connection, selected.manifest.runtime_id), true);
    assert.equal(readdirSync(join(home, "runtime/releases")).some((name) => name.startsWith(".repair-")), false);
  } finally {
    await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live");
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("a start reads no file content; a damaged file of the right size is hashed after the Host fails and reinstalled", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-damaged-start-"));
  const selected = fixture(root, "1.2.8");
  const channel = await channelServer(selected), home = join(root, "home");
  const connection = join(home, "plugins/connections/live.json");
  const args = ["ensure-start", "--runtime-home", home, "--product", "live", "--environment", "production", "--channel-url", channel.url,
    "--expected-product-version", "1.2.8", "--expected-runtime-id", selected.manifest.runtime_id, "--live-state-root", join(home, "live-state"),
    "--marketplace-origin", "https://api.algorover.ai"];
  try {
    const first = await run(home, channel.url, selected);
    assert.equal(first.code, 0, first.stderr);
    assert.equal(await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live"), true);
    const python = join(home, "runtime/releases", selected.manifest.runtime_id.slice(7, 23), "runtime/python/bin/python3");
    const original = readFileSync(python);
    writeFileSync(python, Buffer.alloc(original.length, 0x20)); // same size, cannot run
    const report = await doctor({ stateRoot: join(home, "runtime"), pluginStateRoot: join(home, "plugins"), liveStateRoot: join(home, "live-state"), product: "live" });
    assert.equal(report.runtime.error, "runtime_file_digest_mismatch");
    const requests = channel.requests.length;
    const result = await cli(args, { hostStartTimeoutMs: 1500 });
    assert.equal(result.runtime_id, selected.manifest.runtime_id);
    assert.deepEqual(readFileSync(python), original);
    assert.equal(channel.requests.slice(requests).some((url) => url.endsWith("/runtime.zip")), true);
    assert.equal(await probeConnection(connection, selected.manifest.runtime_id), true);
  } finally {
    try { await stopHost(join(home, "plugins"), selected.manifest.runtime_id, "live"); } catch { /* no Host */ }
    channel.server.close(); rmSync(root, { recursive: true, force: true });
  }
});

test("same-ID repair: failed preparation leaves original bytes", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-repair-pinned-"));
  const selected = fixture(root, "1.2.8"), stateRoot = join(root, "runtime");
  try {
    const installed = await installRuntime({ ...selected, stateRoot });
    const python = join(installed.runtimeRoot, "runtime/python/bin/python3"), original = readFileSync(python);
    await assert.rejects(installRuntime({ ...selected, stateRoot, repair: true, probe: async () => { throw new Error("probe failed"); } }), /probe failed/);
    assert.deepEqual(readFileSync(python), original);
    assert.equal(readdirSync(join(stateRoot, "releases")).length, 1);
    const backup = join(stateRoot, "releases", `.repair-${selected.manifest.runtime_id.slice(7, 23)}`);
    renameSync(installed.runtimeRoot, backup); // Interrupted after retiring the old directory.
    await installRuntime({ ...selected, stateRoot, repair: true });
    assert.deepEqual(readFileSync(python), original);
    assert.equal(readdirSync(join(stateRoot, "releases")).length, 1);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("whole lifecycle lock serializes independent actions", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-lifecycle-lock-"));
  const events = [];
  try {
    await Promise.all([1, 2, 3].map((id) => withLifecycleLock(root, async () => { events.push(`start${id}`); await new Promise((resolve) => setTimeout(resolve, 10)); events.push(`end${id}`); })));
    for (let index = 0; index < events.length; index += 2) assert.equal(events[index].slice(5), events[index + 1].slice(3));
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("concurrent startup can wait beyond the old three-minute install lock budget", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const root = mkdtempSync(join(tmpdir(), "algorover-long-lifecycle-"));
  const lock = join(root, "lifecycle.lock");
  mkdirSync(lock); writeFileSync(join(lock, "owner.json"), JSON.stringify({ pid: process.pid }));
  try {
    const waiting = withLifecycleLock(root, async () => "ready");
    t.mock.timers.tick(181_000);
    await new Promise((resolve) => setImmediate(resolve));
    rmSync(lock, { recursive: true });
    t.mock.timers.tick(100);
    assert.equal(await waiting, "ready");
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("an advanced channel resolves the plugin's immutable pinned release", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-pinned-release-"));
  const expected = fixture(root, "1.2.8"), later = fixture(root, "1.2.9");
  const channel = await channelServer(expected);
  channel.select(later);
  try {
    const installed = await installFromFunctionalChannel({ home: root, stateRoot: join(root, "runtime"), channelUrl: channel.url, expectedProduct: "live", expectedProductVersion: "1.2.8", expectedRuntimeIds: [expected.manifest.runtime_id], enforcePlatform: false, probe: async () => {} });
    assert.equal(installed.manifest.runtime_id, expected.manifest.runtime_id);
    assert.ok(channel.requests.some((url) => url.includes("/releases/1.2.8/") && url.endsWith("RUNTIME.json")));
    assert.ok(!channel.requests.includes("/archive"));
  } finally { channel.server.close(); rmSync(root, { recursive: true, force: true }); }
});

test("offline startup refuses the old release but reuses the exact bound install", { timeout: 30000, skip: process.platform === "win32" }, async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-offline-binding-"));
  const first = fixture(root, "1.2.7"), second = fixture(root, "1.2.8"), home = join(root, "home");
  const channel = await channelServer(first);
  const url = channel.url;
  const connection = join(home, "plugins/connections/live.json");
  channel.server.close(); await once(channel.server, "close");
  try {
    await installRuntime({ ...first, stateRoot: join(home, "runtime") });
    const rejected = await run(home, url, second);
    assert.notEqual(rejected.code, 0);
    assert.match(rejected.stderr, /channel_unavailable/);
    assert.match(rejected.stderr, /^AlgoRover bootstrap detail: cause=ECONNREFUSED step=manifest system_proxy=unknown$/mu);
    assert.equal(await probeConnection(connection, first.manifest.runtime_id), false);
    const accepted = await run(home, url, first);
    assert.equal(accepted.code, 0, accepted.stderr);
    assert.equal(JSON.parse(accepted.stdout).offline, true);
    assert.equal(await probeConnection(connection, first.manifest.runtime_id), true);
  } finally {
    try { await stopHost(join(home, "plugins"), first.manifest.runtime_id, "live"); } catch { /* no fixture Host */ }
    rmSync(root, { recursive: true, force: true });
  }
});

function zipFiles(entries) {
  const locals = [], centrals = [];
  let offset = 0;
  for (const [name, bytes] of entries) {
    const filename = Buffer.from(name);
    let crc = 0xffffffff;
    for (const value of bytes) { crc ^= value; for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0); }
    crc = (crc ^ 0xffffffff) >>> 0;
    const local = Buffer.alloc(30);
    local.writeUInt32LE(0x04034b50); local.writeUInt16LE(20, 4); local.writeUInt32LE(crc, 14); local.writeUInt32LE(bytes.length, 18); local.writeUInt32LE(bytes.length, 22); local.writeUInt16LE(filename.length, 26);
    const central = Buffer.alloc(46);
    central.writeUInt32LE(0x02014b50); central.writeUInt16LE(0x0314, 4); central.writeUInt16LE(20, 6); central.writeUInt32LE(crc, 16); central.writeUInt32LE(bytes.length, 20); central.writeUInt32LE(bytes.length, 24); central.writeUInt16LE(filename.length, 28); central.writeUInt32LE((0o100755 << 16) >>> 0, 38); central.writeUInt32LE(offset, 42);
    locals.push(local, filename, bytes);
    centrals.push(central, filename);
    offset += local.length + filename.length + bytes.length;
  }
  const directory = Buffer.concat(centrals);
  const end = Buffer.alloc(22);
  end.writeUInt32LE(0x06054b50); end.writeUInt16LE(entries.length, 8); end.writeUInt16LE(entries.length, 10); end.writeUInt32LE(directory.length, 12); end.writeUInt32LE(offset, 16);
  return Buffer.concat([...locals, directory, end]);
}
