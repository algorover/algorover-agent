import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { LifecycleTransaction, readLifecycleState, switchSelection, selectionCovers } from "./lifecycle.mjs";
import { classifyRuntimeCommand, stopAuthorizedProcesses, runtimeExecutablesInUse } from "./processes.mjs";
import { probeConnection } from "./bootstrap.mjs";

test("malformed connection metadata never sends a bearer to a remote endpoint", async () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-connection-scope-"));
  const original = globalThis.fetch;
  let requests = 0;
  globalThis.fetch = async () => { requests += 1; throw new Error("must not fetch"); };
  try {
    const runtime = `sha256:${"c".repeat(64)}`;
    const path = join(root, "connection.json");
    for (const endpoint of ["https://example.invalid/mcp/live", "http://127.0.0.1:9999/mcp/live?other=1", "http://name:secret@127.0.0.1:9999/mcp/live"]) {
      writeFileSync(path, JSON.stringify({ runtime_id: runtime, bearer_token: "fixture-token", endpoint }));
      assert.equal(await probeConnection(path, runtime), false);
    }
    assert.equal(requests, 0);
  } finally { globalThis.fetch = original; rmSync(root, { recursive: true, force: true }); }
});

test("interrupted cutover retains operation identity and forward-only floor on retry", () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-journal-"));
  try {
    const ids = [`sha256:${"a".repeat(64)}`];
    const first = new LifecycleTransaction(root, "1.2.10", ids);
    first.advance("start", { cutover_started: true });
    first.failure({ code: "host_start_failed" });
    const retry = new LifecycleTransaction(root, "1.2.10", ids);
    assert.equal(retry.value.operation_id, first.value.operation_id);
    assert.equal(retry.value.cutover_started, true);
    retry.advance("ready");
    assert.equal(readLifecycleState(root).phase, "ready");
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("corrupt journal cannot turn a retirement path into arbitrary deletion", () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-journal-invalid-"));
  try {
    new LifecycleTransaction(root, "1.2.10", [`sha256:${"b".repeat(64)}`]);
    const path = join(root, "lifecycle.json"), value = JSON.parse(readFileSync(path));
    value.retired_directory = "../../business-data";
    writeFileSync(path, JSON.stringify(value));
    assert.throws(() => readLifecycleState(root), { code: "lifecycle_state_invalid" });
    // A 16-digit release name, or the whole digest from a switch an earlier Bootstrap began.
    const uuid = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0";
    for (const [name, valid] of [["c".repeat(16), true], ["c".repeat(64), true], ["c".repeat(17), false], ["C".repeat(16), false]]) {
      writeFileSync(path, JSON.stringify({ ...value, retired_directory: `${name}-${uuid}` }));
      if (valid) assert.equal(readLifecycleState(root).retired_directory, `${name}-${uuid}`);
      else assert.throws(() => readLifecycleState(root), { code: "lifecycle_state_invalid" });
    }
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("service retirement recognizes exact entries, never a string in user code", () => {
  const python = "/private/runtime with spaces/python";
  assert.equal(classifyRuntimeCommand(python, `${python} -I -B -m algorover_runtime_host.host_main --runtime-state-root /state`), "host");
  assert.equal(classifyRuntimeCommand(python, `${python} -I -B -u -m algorover_worker.worker_main --profile live`), "worker");
  assert.equal(classifyRuntimeCommand(python, `"${python}" -I -B -c "from algorover.dashboard.http import _serve_unmanaged_for_test as serve;serve()"`), "dashboard");
  assert.equal(classifyRuntimeCommand(python, `"${python}" -I -B -c "from algorover.dashboard.http import serve;serve()"`), "dashboard");
  assert.equal(classifyRuntimeCommand(python, `${python} -c print('algorover_worker.worker_main')`), null);
  assert.equal(classifyRuntimeCommand(python, `${python} -m algorover.cli live alpha`), null);
  assert.equal(classifyRuntimeCommand(python, `/another/python -m algorover_worker.worker_main`), null);
});

test("Windows inventory finds the running interpreter and excludes a missing quoted path", { skip: process.platform !== "win32" }, () => {
  const missing = join(tmpdir(), "algorover 未安装 ' runtime", "python.exe");
  const inUse = runtimeExecutablesInUse([process.execPath, missing]);
  assert.equal(inUse.has(process.execPath), true);
  assert.equal(inUse.has(missing), false);
});

test("switch confirmation binds the displayed process births and task set", () => {
  const root = mkdtempSync(join(tmpdir(), "algorover-switch-snapshot-"));
  try {
    const transaction = new LifecycleTransaction(root, "1.2.10", [`sha256:${"a".repeat(64)}`]);
    transaction.advance("inspect", { target_runtime_id: `sha256:${"a".repeat(64)}` });
    const processes = [{ pid: 123, birth: "original", role: "host" }], jobs = [{ job_ref: "job_first", runtime_id: "old" }];
    const selection = switchSelection(transaction, { product: "live", environment: "local", runtimeId: "old", processes, jobs });
    assert.equal(selectionCovers(selection, { processes, jobs }), true);
    assert.equal(selectionCovers(selection, { processes: [], jobs: [] }), true, "exited targets need no new permission");
    assert.equal(selectionCovers(selection, { processes: [{ ...processes[0], birth: "reused" }], jobs }), false);
    assert.equal(selectionCovers(selection, { processes, jobs: [...jobs, { job_ref: "job_new", runtime_id: "old" }] }), false);
    assert.deepEqual(readLifecycleState(root).selection, selection);
    const resumed = new LifecycleTransaction(root, "1.2.10", [`sha256:${"a".repeat(64)}`]);
    assert.deepEqual(resumed.value.selection, selection);
  } finally { rmSync(root, { recursive: true, force: true }); }
});

test("authorized process stop escalates only a still-matching PID and never its replacement", async () => {
  const signals = [], living = new Map([[10, "original"], [20, "reused"]]);
  await stopAuthorizedProcesses([{ pid: 10, birth: "original", role: "worker" }, { pid: 20, birth: "previous", role: "host" }], {
    birthOf: pid => living.get(pid), exists: pid => living.has(pid), gracefulMs: 0, forcedMs: 0,
    signal: (pid, signal) => { signals.push([pid, signal]); if (signal === "SIGKILL") living.delete(pid); },
  });
  assert.deepEqual(signals, [[10, "SIGTERM"], [10, "SIGKILL"]]);
  assert.equal(living.get(20), "reused");
  await assert.rejects(stopAuthorizedProcesses([{ pid: 30, birth: "old", role: "host" }], {
    birthOf: () => null, exists: () => true, signal: () => assert.fail("unverified process must not be signalled"),
  }), { code: "runtime_process_identity_unverified" });
});
