// Durable lifecycle journal and bounded bundled-Python maintenance transport.
import { closeSync, existsSync, fsyncSync, lstatSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { createHash, randomUUID } from "node:crypto";
import { spawn } from "node:child_process";

export function lifecycleError(code) { return Object.assign(new Error(code), { code }); }

export function writeLifecycleState(path, value) {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  if (existsSync(path) && lstatSync(path).isSymbolicLink()) throw lifecycleError("runtime_state_invalid");
  const temporary = `${path}.${randomUUID()}.tmp`;
  const fd = openSync(temporary, "wx", 0o600);
  try {
    writeFileSync(fd, JSON.stringify(value) + "\n");
    fsyncSync(fd);
  } finally { closeSync(fd); }
  try { renameSync(temporary, path); } finally { rmSync(temporary, { force: true }); }
}

// A retired release keeps its directory name plus a UUID. Migration: a switch an
// earlier Bootstrap interrupted names it by the whole 64-digit digest.
const RETIRED_DIRECTORY = /^(?:[0-9a-f]{16}|[0-9a-f]{64})-[0-9a-f-]{36}$/;

export function readLifecycleState(root) {
  const path = join(root, "lifecycle.json");
  if (!existsSync(path)) return null;
  const metadata = lstatSync(path);
  if (!metadata.isFile() || metadata.isSymbolicLink() || metadata.size > 65536) throw lifecycleError("lifecycle_state_invalid");
  let state;
  try { state = JSON.parse(readFileSync(path, "utf8")); } catch { throw lifecycleError("lifecycle_state_invalid"); }
  if (state?.schema !== "algorover-lifecycle-v1" || !/^[0-9a-f-]{36}$/.test(state.operation_id)
      || !["prepare", "inspect", "awaiting_confirmation", "deferred", "quiesce", "retire", "migrate", "start", "commit", "ready", "blocked", "repair_required"].includes(state.phase)
      || !/^\d+\.\d+\.\d+$/.test(state.target_version) || !Array.isArray(state.target_ids)
      || state.target_ids.some(id => !/^sha256:[0-9a-f]{64}$/.test(id))
      || (state.retired_directory !== undefined && !RETIRED_DIRECTORY.test(state.retired_directory))) throw lifecycleError("lifecycle_state_invalid");
  for (const selection of [state.selection, state.authorized]) {
    if (selection == null) continue;
    if (selection.operation_id !== state.operation_id || selection.target_version !== state.target_version
        || !state.target_ids.includes(selection.target_runtime_id) || !/^sha256:[0-9a-f]{64}$/.test(selection.snapshot_digest)
        || selection.product !== "live" || !["local", "production"].includes(selection.environment)
        || !Array.isArray(selection.processes) || !Array.isArray(selection.jobs)
        || selection.processes.length > 200 || selection.jobs.length > 200
        || selection.processes.some(item => !Number.isSafeInteger(item.pid) || item.pid <= 0 || typeof item.birth !== "string" || !item.birth))
      throw lifecycleError("lifecycle_state_invalid");
  }
  return state;
}

export class LifecycleTransaction {
  constructor(root, targetVersion, targetIds) {
    this.root = root;
    const previous = readLifecycleState(root);
    const same = previous?.target_version === targetVersion && JSON.stringify(previous.target_ids) === JSON.stringify(targetIds);
    this.value = {
      schema: "algorover-lifecycle-v1", operation_id: same && previous.phase !== "ready" ? previous.operation_id : randomUUID(),
      target_version: targetVersion, target_ids: targetIds, phase: "prepare", last_error: null,
      started_at: same && previous.phase !== "ready" ? previous.started_at : new Date().toISOString(),
      cutover_started: previous?.cutover_started === true && previous.phase !== "ready",
      ...(same && previous.phase !== "ready" ? { selection: previous.selection ?? null, authorized: previous.authorized ?? null } : {}),
      updated_at: new Date().toISOString(),
      ...(previous?.retired_directory ? { retired_directory: previous.retired_directory } : {}),
    };
    this.advance("prepare");
  }
  advance(phase, extra = {}) {
    this.value = { ...this.value, ...extra, phase, updated_at: new Date().toISOString() };
    writeLifecycleState(join(this.root, "lifecycle.json"), this.value);
  }
  failure(error) {
    const interruptedPhase = this.value.phase;
    this.advance(error?.code === "runtime_pinned" ? "blocked" : "repair_required", {
      interrupted_phase: interruptedPhase, last_error: /^[a-z][a-z0-9_]{0,100}$/.test(error?.code) ? error.code : "lifecycle_failed",
    });
  }
}

export function switchSelection(transaction, { product, environment, runtimeId, processes, jobs }) {
  const snapshot = { product, environment, runtime_id: runtimeId,
    processes: [...processes].sort((a, b) => a.pid - b.pid),
    jobs: [...jobs].sort((a, b) => a.job_ref.localeCompare(b.job_ref)) };
  const digest = `sha256:${createHash("sha256").update(JSON.stringify(snapshot)).digest("hex")}`;
  const selection = { operation_id: transaction.value.operation_id, target_version: transaction.value.target_version,
    target_runtime_id: transaction.value.target_runtime_id, snapshot_digest: digest, ...snapshot };
  if (Buffer.byteLength(JSON.stringify(selection)) > 24 * 1024) throw lifecycleError("runtime_process_inventory_exceeded");
  transaction.advance("awaiting_confirmation", { selection, authorized: null });
  return selection;
}

export function selectionCovers(selection, { processes, jobs }) {
  return selection && Array.isArray(selection.processes) && Array.isArray(selection.jobs)
    && processes.every(item => selection.processes.some(old => old.pid === item.pid && old.birth === item.birth))
    && jobs.every(item => selection.jobs.some(old => old.job_ref === item.job_ref && old.runtime_id === item.runtime_id));
}

export async function runLiveMaintenance({ python, liveStateRoot, runtimeId, operation = "inspect", jobRef, accountRef, idempotencyKey, env }) {
  const args = ["-I", "-B", "-m", "algorover.runtime_maintenance", operation, "--state-root", liveStateRoot, "--runtime-id", runtimeId];
  for (const [name, value] of [["job-ref", jobRef], ["account-ref", accountRef], ["idempotency-key", idempotencyKey]]) {
    if (value !== undefined) args.push(`--${name}`, value);
  }
  return new Promise((resolve, reject) => {
    const child = spawn(python, args, { stdio: ["ignore", "pipe", "pipe"], windowsHide: true, env });
    let output = "";
    let overflow = false;
    child.stdout.on("data", chunk => {
      if (overflow) return;
      output += chunk.toString("utf8");
      if (Buffer.byteLength(output) > 1024 * 1024) { overflow = true; child.kill(); }
    });
    child.stderr.resume(); // Never forward interpreter errors containing paths or state.
    const timer = setTimeout(() => child.kill("SIGKILL"), operation === "stop" ? 40000 : 30000);
    child.once("error", () => { clearTimeout(timer); reject(lifecycleError("maintenance_start_failed")); });
    child.once("close", (code) => {
      clearTimeout(timer);
      if (overflow) return reject(lifecycleError("maintenance_output_exceeded"));
      let value;
      try { value = JSON.parse(output); } catch { return reject(lifecycleError("maintenance_unavailable")); }
      if (code !== 0) return reject(lifecycleError(/^[a-z][a-z0-9_]+$/.test(value?.error?.code) ? value.error.code : "maintenance_failed"));
      if (value?.schema !== "algorover-live-maintenance-v1" || !Array.isArray(value.jobs) || !Array.isArray(value.pinned_runtime_ids)) return reject(lifecycleError("maintenance_response_invalid"));
      resolve(value);
    });
  });
}
