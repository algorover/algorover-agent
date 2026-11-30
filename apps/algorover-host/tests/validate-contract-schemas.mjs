import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const repository = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const serverRoot = process.env.ALGOROVER_SERVER_ROOT
  ? path.resolve(process.env.ALGOROVER_SERVER_ROOT)
  : path.resolve(repository, "../algorover-server");
const { default: Ajv2020 } = await import(
  pathToFileURL(path.resolve(serverRoot, "node_modules/ajv/dist/2020.js")).href
);

const read = (path) => JSON.parse(fs.readFileSync(new URL(path, import.meta.url), "utf8"));
const ajv = new Ajv2020({ strict: false, allErrors: true });
const channel = read("../../../contracts/runtime/channel-v1.schema.json");
const delivery = read("../../../contracts/runtime/delivery-v1.schema.json");
const deliveryConfig = read("../../../contracts/runtime/delivery-config-v1.schema.json");
const uploadPlan = read("../../../contracts/runtime/upload-plan-v1.schema.json");
const platformArtifact = read("../../../contracts/runtime/platform-artifact-v1.schema.json");
const meta = read("../../../contracts/mcp-operation/v1/examples/meta-tools.json");
const validateChannel = ajv.compile(channel);
const validateDelivery = ajv.compile(delivery);
const validateDeliveryConfig = ajv.compile(deliveryConfig);
const validateUploadPlan = ajv.compile(uploadPlan);
const validatePlatformArtifact = ajv.compile(platformArtifact);
if (validateChannel({ channel_id: `sha256:${"1".repeat(64)}`, payload: { schema: "algorover-runtime-channel-v1", version: 1, channel: "production", published_at: "2026-09-03T00:00:00Z", targets: [], unexpected: true }, signatures: [] })) throw new Error("Channel Schema accepted empty targets or unknown payload fields");
// One channel serves each platform's latest Runtime; versions may differ per platform.
const channelExample = { schema: "algorover-channel-v1", product: "live", channel: "production", bootstrap: { version: "1.1.0", url: "https://download.algorover.ai/live/bootstrap/1.1.0/bootstrap.mjs", size: 1, sha256: `sha256:${"3".repeat(64)}` }, targets: [
  { os: "linux", arch: "amd64", runtime_id: `sha256:${"2".repeat(64)}`, release_version: "1.1.0", manifest_url: "https://download.algorover.ai/live/releases/1.1.0/linux-amd64/RUNTIME.json", archive_url: "https://download.algorover.ai/live/releases/1.1.0/linux-amd64/runtime.zip", archive_size: 1, archive_sha256: `sha256:${"4".repeat(64)}` },
  { os: "macos", arch: "arm64", runtime_id: `sha256:${"1".repeat(64)}`, release_version: "1.0.9", manifest_url: "https://download.algorover.ai/live/releases/1.0.9/macos-arm64/RUNTIME.json", archive_url: "https://download.algorover.ai/live/releases/1.0.9/macos-arm64/runtime.zip", archive_size: 1, archive_sha256: `sha256:${"5".repeat(64)}` }] };
if (!validateChannel(channelExample)) throw new Error(`Channel Schema rejected a mixed-version channel: ${JSON.stringify(validateChannel.errors)}`);
const deliveryExample = { schema: "algorover-delivery-v1", product: "live", environment: "production", channel_url: "https://download.algorover.ai/live/channels/production.json", marketplace_origin: "https://api.algorover.ai", product_version: "1.1.0", compatibility: "release", runtime_bindings: [{ os: "linux", arch: "amd64", release_version: "1.1.0", runtime_id: `sha256:${"2".repeat(64)}` }, { os: "macos", arch: "arm64", release_version: "1.0.9", runtime_id: `sha256:${"1".repeat(64)}` }] };
if (!validateDelivery(deliveryExample)) throw new Error(`Delivery Schema rejected the public plugin contract: ${JSON.stringify(validateDelivery.errors)}`);
if (validateDelivery({ ...deliveryExample, runtime_bindings: [{ os: "macos", arch: "arm64", release_version: "1.0.9" }] }) || validateDelivery({ ...deliveryExample, expected_runtime_ids: [] })) throw new Error("Delivery Schema accepted an incomplete binding or a removed field");
if (!validateDeliveryConfig(read("../../../packaging/delivery-config.json"))) throw new Error(`Delivery config is invalid: ${JSON.stringify(validateDeliveryConfig.errors)}`);
if (validateUploadPlan({ schema: "algorover-r2-upload-plan-v1", product: "live", environment: "production", base_url: "https://example.test", remote_root: "r:x/y", version: "1.1.0", phases: [], objects: [], credentials_included: false, upload_performed: false })) throw new Error("Upload plan Schema accepted an incomplete plan");
for (const name of ["macos", "windows", "linux"]) {
  if (!validatePlatformArtifact(read(`../../../contracts/fixtures/runtime/platform-artifact-${name}.json`))) throw new Error(`platform receipt fixture is invalid: ${JSON.stringify(validatePlatformArtifact.errors)}`);
}
const validateGet = ajv.compile(meta.algorover_tool_get.output);
if (validateGet({ operations: [{ invented: true }] })) throw new Error("Get Schema accepted invented descriptor");
const validateState = ajv.compile(meta.algorover_result_state.input);
if (validateState({ result_ref: "rr_abcdefghijklmnop", revision: 1, action: "read", binding: { token: "secret" } })) throw new Error("Result state Schema accepted arbitrary binding");
const validateExecute = ajv.compile(meta.algorover_tool_execute.output);
if (validateExecute({ outcomes: [{ call_id: "c", operation_id: "x", status: "skipped", effect: "applied", retry_safe: false, output: null, job_ref: null, failure: { code: "skipped", effect: "applied", retry_safe: false, recovery: null } }], result_ref: null })) throw new Error("Execute Schema accepted skipped+applied");
const validateExecuteInput = ajv.compile(meta.algorover_tool_execute.input);
if (validateExecuteInput({ calls: [{ call_id: "c", operation_id: "x", schema_revision: "1".repeat(64), authority: "direct", arguments: {} }], presentation: "never" })) throw new Error("Execute Schema accepted unprefixed digest");
if (validateState({ result_ref: "rr_abcdefghijklmnop", revision: 1, action: "submit", binding: { binding_id: "x".repeat(257) } })) throw new Error("Result state Schema accepted oversized binding ID");
if (validateExecute({ outcomes: [{ call_id: "x".repeat(129), operation_id: "x", status: "accepted", effect: "known_no_effect", retry_safe: true, output: null, job_ref: "arbitrary", failure: null }], result_ref: null })) throw new Error("Execute Schema accepted invalid outcome identity/job ref");
// App-only in-chat view state (ADR 0020): the JSON Schemas refuse what the Python DTOs refuse.
const view = { view_id: `view_${"0".repeat(32)}`, kind: "onboarding", revision: 1, status: "answering", access: "owner", conflict: false, state: {}, model_summary: "s" };
const validateViewOutput = ajv.compile(meta.algorover_view_get.output);
if (!validateViewOutput(view)) throw new Error(`View output Schema rejected a view: ${JSON.stringify(validateViewOutput.errors)}`);
if (validateViewOutput({ ...view, access: "admin" }) || validateViewOutput({ ...view, view_id: "view_../x" }) || validateViewOutput({ ...view, model_summary: "x".repeat(2049) })) throw new Error("View output Schema accepted an invalid view");
const validateViewAct = ajv.compile(meta.algorover_view_act.input);
const act = { view_id: view.view_id, kind: "onboarding", expected_revision: 1, action_id: "act_00000001", action: "answer", payload: { key: "universe", value: "any" } };
if (!validateViewAct(act)) throw new Error(`View act Schema rejected an action: ${JSON.stringify(validateViewAct.errors)}`);
if (validateViewAct({ ...act, action: "delete" }) || validateViewAct({ ...act, action_id: "x" }) || validateViewAct({ ...act, kind: "portfolio" }) || validateViewAct({ ...act, extra: 1 })) throw new Error("View act Schema accepted an invalid action");
// Cards the model shows (ADR 0022, ADR 0023): only presented kinds, never onboarding.
const validateViewPresent = ajv.compile(meta.algorover_view_present.input);
if (!validateViewPresent({ kind: "backtest", params: { job_ref: `job_${"a".repeat(24)}` } }) || !validateViewPresent({ kind: "task", params: {} })) throw new Error("View present Schema rejected a card");
if (validateViewPresent({ kind: "onboarding", params: { locale: "en" } }) || validateViewPresent({ kind: "backtest" }) || validateViewPresent({ kind: "backtest", params: {}, extra: 1 })) throw new Error("View present Schema accepted an invalid card");
if (!validateViewOutput({ ...view, kind: "monitor", status: "stopping" }) || validateViewOutput({ ...view, status: "exploded" })) throw new Error("View output Schema statuses are wrong");
const validateViewOpen = ajv.compile(meta.algorover_view_open.input);
if (!validateViewOpen({ kind: "onboarding", params: { locale: "en" } }) || validateViewOpen({ kind: "onboarding" })) throw new Error("View open Schema is wrong");
const validateStateOutput = ajv.compile(meta.algorover_result_state.output);
const stateOutput = { result_ref: "rr_abcdefghijklmnop", revision: 2, state: "failed", snapshot: null, outcome: { status: "failed", failure_code: "instance_state_conflict" }, expires_at: "2026-10-15T09:00:00Z" };
if (!validateStateOutput(stateOutput)) throw new Error(`Result state output Schema rejected an outcome: ${JSON.stringify(validateStateOutput.errors)}`);
if (validateStateOutput({ ...stateOutput, outcome: { status: "exploded", failure_code: null } }) || validateStateOutput({ ...stateOutput, outcome: { status: "failed", failure_code: "Not A Code" } })) throw new Error("Result state output Schema accepted an invalid outcome");
const validatePresent = ajv.compile(meta.algorover_result_present.output);
if (!validatePresent({ presented: true, result_ref: "rr_abcdefghijklmnop" }) || validatePresent({ presented: true })) throw new Error("Result present output Schema must carry result_ref");
