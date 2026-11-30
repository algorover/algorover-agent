#!/usr/bin/env node
// Dependency-free installer/launcher for the AlgoRover Runtime.

import { createHash, randomBytes, randomUUID } from "node:crypto";
import {
  chmodSync,
  closeSync,
  constants,
  createReadStream,
  existsSync,
  fstatSync,
  mkdirSync,
  openSync,
  readdirSync,
  lstatSync,
  readFileSync,
  realpathSync,
  readSync,
  renameSync,
  rmSync,
  statSync,
  statfsSync,
  writeFileSync,
  writeSync,
  fsyncSync,
} from "node:fs";
import { readFile } from "node:fs/promises";
import { homedir, platform as hostPlatform, arch as hostArch, release as hostRelease, totalmem } from "node:os";
import { basename, dirname, isAbsolute, join, resolve, sep, toNamespacedPath, win32 } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn, spawnSync } from "node:child_process";
import { Transform, Readable, Writable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { createInflateRaw } from "node:zlib";
import { LifecycleTransaction, readLifecycleState, writeLifecycleState, runLiveMaintenance, switchSelection, selectionCovers } from "./lifecycle.mjs";
import { runtimeProcessesByRole, stopAuthorizedProcesses, runtimeExecutablesInUse, managedTradingProcesses } from "./processes.mjs";
import { ServiceManager, capturedEnvironment, launcherPath, readServicesRecord, resolvedPlacement, writeLauncher, writeServicesRecord } from "./services.mjs";

const MAX_MANIFEST_BYTES = 4 * 1024 * 1024;
const MAX_CHANNEL_BYTES = 512 * 1024;
const MAX_FILES = 200_000;
const METADATA_DOWNLOAD_TIMEOUT_MS = 120_000;
const RUNTIME_DOWNLOAD_TIMEOUT_MS = 15 * 60_000;
const ARCHIVE_DOWNLOAD_ATTEMPTS = 3;
const ARCHIVE_STALL_MS = 120_000;
const DOWNLOAD_PROGRESS_INTERVAL_MS = 5_000;
export const RUNTIME_PROBE_TIMEOUT_MS = 300_000;
// A Host start reads file metadata only (hashing the tree took ~66s on Windows and was
// removed from the start path); the budget still covers a slow machine's Python imports.
export const HOST_START_TIMEOUT_MS = 90_000;
const DEFAULT_HOST_PORT = 0;
const BOOTSTRAP_PRODUCT_VERSION = "__ALGOROVER_PRODUCT_VERSION__";
const PRODUCTION_MARKETPLACE_ORIGIN = "https://api.algorover.ai";
const LOCAL_MARKETPLACE_ORIGIN = "http://127.0.0.1:18080";
// Finder/Explorer may materialize these files while a Runtime state directory
// is being inspected. They are not Runtime releases and must not make a local
// build fail; unknown entries remain fail-closed below.
const GENERATED_FILESYSTEM_METADATA = new Set([".DS_Store", "Thumbs.db", "desktop.ini"]);
const ENVIRONMENT_PORTS = Object.freeze({ local: 19797, production: 9797 });

export class BootstrapError extends Error {
  constructor(code, message, details = null) {
    super(message);
    this.code = code;
    this.details = details;
  }
}

export function validateEnvironmentIsolation({ environmentName, marketplaceOrigin, runtimeHome, liveStateRoot, liveDashboardPort }) {
  const port = ENVIRONMENT_PORTS[environmentName];
  if (port === undefined) fail("environment_invalid", "Runtime environment is invalid");
  if (liveDashboardPort !== port) {
    fail("environment_port_mismatch", `${environmentName} requires Dashboard port ${port}`);
  }
  const expectedOrigin = environmentName === "local" ? LOCAL_MARKETPLACE_ORIGIN : PRODUCTION_MARKETPLACE_ORIGIN;
  if (marketplaceOrigin !== expectedOrigin) {
    fail("environment_origin_mismatch", `${environmentName} Live Runtime requires its fixed Marketplace origin`);
  }
  if (environmentName === "local") {
    const forbidden = new Set([
      physicalStatePath(join(homedir(), ".algorover-runtime-live")),
      physicalStatePath(join(homedir(), ".algorover-runtime-live-production")),
      physicalStatePath(join(homedir(), ".algorover")),
    ]);
    if ([runtimeHome, liveStateRoot].some((value) => {
      const candidate = physicalStatePath(value);
      return [...forbidden].some((root) => candidate === root || candidate.startsWith(`${root}${sep}`));
    })) {
      fail("environment_state_mismatch", "local Runtime requires isolated Runtime and product state roots");
    }
  }
}

// Python runs a Runtime only from its release directory and, for the install probe, from
// a candidate beside it whose name is exactly as long; Node's own file operations accept
// long paths. Python opens files within MAX_PATH (260 WCHARs including the terminator).
// LoadLibrary also opens "<module>.2.Config" for an extension module with an embedded
// manifest, even when long paths are enabled, so a .pyd or .dll must leave room for that
// suffix (the same 250 as packaging/platform_build_home.py). The budget is measured
// against the real file inventory, not a guess.
const WINDOWS_MAX_PATH_CHARS = 259;
export const WINDOWS_EXTENSION_MODULE_CHARS = WINDOWS_MAX_PATH_CHARS - ".2.Config".length;

export function validateWindowsReleasePathBudget(directory, manifest, platform = process.platform) {
  if (platform !== "win32") return;
  let worst = null;
  for (const entry of manifest.payload.files) {
    const length = directory.length + 1 + entry.path.length;
    const limit = /\.(?:pyd|dll)$/iu.test(entry.path) ? WINDOWS_EXTENSION_MODULE_CHARS : WINDOWS_MAX_PATH_CHARS;
    if (length - limit > (worst?.excess ?? 0)) worst = { path: entry.path, length, limit, excess: length - limit };
  }
  if (worst !== null) {
    throw new BootstrapError("runtime_path_too_long",
      `Windows Runtime file ${worst.path} would reach ${worst.length} characters under ${directory} (limit ${worst.limit}); choose a --runtime-home at least ${worst.excess} characters shorter`,
      { runtime_id: manifest.runtime_id, directory, path: worst.path, length: worst.length, limit: worst.limit, required_reduction: worst.excess });
  }
}

// Python file APIs honor this machine setting when python.exe is longPathAware.
// LoadLibrary of a .pyd/.dll still ignores it, so the release path budget above stays.
const WINDOWS_LONG_PATHS_KEY = "HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem";

function windowsSystemExecutable(...parts) {
  return win32.join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", ...parts);
}

function windowsLongPathsEnabled(stdout) {
  const match = /LongPathsEnabled\s+REG_DWORD\s+0x([0-9a-f]+)/i.exec(String(stdout ?? ""));
  return match !== null && Number.parseInt(match[1], 16) === 1;
}

function powershellLiteral(value) {
  return `'${String(value).replaceAll("'", "''")}'`;
}

const WINDOWS_LONG_PATHS_PROMPT = {
  zh: {
    title: "AlgoRover 需要打开 Windows 长路径",
    body: [
      "接下来会弹出 Windows 的管理员授权窗口，只修改一项系统设置：允许超过 260 个字符的文件路径（LongPathsEnabled）。",
      "需要它的原因：检查策略时要保存结果文件。路径太长时，没有这项设置就创建不了临时文件，回测会在开始计算前失败。",
      "如果拒绝授权：这次安装或升级会停止。较短的路径不受影响，但超过限制的策略无法完成检查。",
      "请先点“确定”，再在随后的 Windows 窗口里选择“是”。点“取消”则不会提权。",
    ].join("\n"),
  },
  en: {
    title: "AlgoRover needs Windows long paths",
    body: [
      "Windows will ask for administrator approval next. AlgoRover changes one setting: allow file paths longer than 260 characters (LongPathsEnabled).",
      "Why: a strategy check saves a result file. Without this setting, a path that is too long cannot be created, and a backtest fails before it starts.",
      "If you decline: this install or upgrade stops. Shorter paths are unaffected, but a strategy whose path is too long cannot be checked.",
      "Choose OK here, then Yes on the Windows prompt. Cancel does not request administrator approval.",
    ].join("\n"),
  },
};

function windowsLongPathsElevationScript(reg) {
  const zh = WINDOWS_LONG_PATHS_PROMPT.zh;
  const en = WINDOWS_LONG_PATHS_PROMPT.en;
  return [
    "$ErrorActionPreference='Stop'",
    "Add-Type -AssemblyName System.Windows.Forms",
    "$zh = (Get-UICulture).Name -like 'zh*'",
    `$title = if ($zh) { ${powershellLiteral(zh.title)} } else { ${powershellLiteral(en.title)} }`,
    `$body = if ($zh) { ${powershellLiteral(zh.body)} } else { ${powershellLiteral(en.body)} }`,
    "$answer = [System.Windows.Forms.MessageBox]::Show($body, $title, [System.Windows.Forms.MessageBoxButtons]::OKCancel, [System.Windows.Forms.MessageBoxIcon]::Information, [System.Windows.Forms.MessageBoxDefaultButton]::Button1, [System.Windows.Forms.MessageBoxOptions]::DefaultDesktopOnly)",
    "if ($answer -ne 'OK') { exit 2 }",
    `$p=Start-Process -FilePath ${powershellLiteral(reg)} -ArgumentList @('add','${WINDOWS_LONG_PATHS_KEY}','/v','LongPathsEnabled','/t','REG_DWORD','/d','1','/f') -Verb RunAs -Wait -PassThru -WindowStyle Hidden`,
    "if ($null -eq $p -or $p.ExitCode -ne 0) { exit 1 }",
    "exit 0",
  ].join("; ");
}

// The command a user runs once in an administrator terminal when this process may not start reg.exe.
const WINDOWS_LONG_PATHS_MANUAL_COMMAND = `reg add "${WINDOWS_LONG_PATHS_KEY}" /v LongPathsEnabled /t REG_DWORD /d 1 /f`;

function windowsProgramUnavailable(result) {
  return result?.error != null || result?.status == null;
}

function windowsLongPathsByPowerShell(run, options) {
  const powershell = windowsSystemExecutable("WindowsPowerShell", "v1.0", "powershell.exe");
  const script = "$v=(Get-ItemProperty -LiteralPath 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\FileSystem' -ErrorAction Stop).LongPathsEnabled; if ($null -eq $v) { '0' } else { [string][int]$v }";
  const result = run(powershell, ["-NoProfile", "-NonInteractive", "-Command", script], { ...options, timeout: 30_000 });
  if (windowsProgramUnavailable(result) || result.status !== 0) return null;
  const text = String(result.stdout ?? "").trim();
  return /^[0-9]+$/.test(text) ? Number(text) === 1 : null;
}

export function ensureWindowsLongPaths({ platform = process.platform, run = spawnSync } = {}) {
  if (platform !== "win32") return;
  const reg = windowsSystemExecutable("reg.exe");
  const options = { encoding: "utf8", timeout: 180_000, windowsHide: true };
  const read = () => {
    const result = run(reg, ["query", WINDOWS_LONG_PATHS_KEY, "/v", "LongPathsEnabled"], options);
    if (!windowsProgramUnavailable(result)) return result.status === 0 && windowsLongPathsEnabled(result.stdout);
    return windowsLongPathsByPowerShell(run, options);
  };
  const current = read();
  if (current === true) return;
  // Nothing here may read the setting, so nothing here could change it either. Refusing the
  // install would leave no way forward on such a machine; a path that is too long still fails
  // later with its own error.
  if (current === null) return;
  const added = run(reg, ["add", WINDOWS_LONG_PATHS_KEY, "/v", "LongPathsEnabled", "/t", "REG_DWORD", "/d", "1", "/f"], options);
  if (!windowsProgramUnavailable(added) && added.status === 0) return;
  const powershell = windowsSystemExecutable("WindowsPowerShell", "v1.0", "powershell.exe");
  const elevated = run(powershell, ["-NoProfile", "-STA", "-Command", windowsLongPathsElevationScript(reg)], { ...options, timeout: 300_000 });
  if (!windowsProgramUnavailable(elevated) && elevated.status === 0 && read() === true) return;
  if (windowsProgramUnavailable(added)) {
    throw new BootstrapError(
      "windows_long_paths_blocked",
      `Windows long path support is off and this process was not allowed to start reg.exe; run once as administrator: ${WINDOWS_LONG_PATHS_MANUAL_COMMAND}`,
    );
  }
  throw new BootstrapError(
    "windows_long_paths_denied",
    "Windows long path support could not be enabled; approve the administrator prompt for LongPathsEnabled",
  );
}

function physicalStatePath(value) {
  let ancestor = resolve(value);
  const missing = [];
  while (!existsSync(ancestor)) {
    if (dirname(ancestor) === ancestor) fail("environment_state_mismatch", "State path cannot be resolved");
    missing.unshift(basename(ancestor));
    ancestor = dirname(ancestor);
  }
  const physical = resolve(realpathSync(ancestor), ...missing);
  return process.platform === "win32" ? physical.toLowerCase() : physical;
}

export function canonicalBytes(value) {
  return Buffer.from(canonical(value), "utf8");
}

function canonical(value) {
  if (value === null || typeof value === "boolean" || typeof value === "string") {
    return JSON.stringify(value);
  }
  if (typeof value === "number") {
    if (!Number.isSafeInteger(value)) fail("manifest_number_invalid", "manifest numbers must be safe integers");
    return String(value);
  }
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (typeof value === "object") {
    const keys = Object.keys(value).sort(compareCodePoints);
    return `{${keys.map((key) => `${JSON.stringify(key)}:${canonical(value[key])}`).join(",")}}`;
  }
  fail("manifest_json_invalid", "manifest contains a non-JSON value");
}

function compareCodePoints(left, right) {
  const a = Array.from(left, (value) => value.codePointAt(0));
  const b = Array.from(right, (value) => value.codePointAt(0));
  for (let index = 0; index < Math.min(a.length, b.length); index += 1) {
    if (a[index] !== b[index]) return a[index] - b[index];
  }
  return a.length - b.length;
}

function sha256(data) {
  return `sha256:${createHash("sha256").update(data).digest("hex")}`;
}

function exactKeys(value, required, code) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) fail(code, "expected an object");
  const actual = Object.keys(value).sort();
  const expected = [...required].sort();
  if (actual.length !== expected.length || actual.some((key, index) => key !== expected[index])) {
    fail(code, "object fields differ from the contract");
  }
  return value;
}

function validateRelativePath(value, targetOs) {
  if (typeof value !== "string" || value.length < 1 || value.length > 1024 || value.includes("\\") || value.startsWith("/")) {
    fail("runtime_path_invalid", "Runtime path is not normalized");
  }
  const parts = value.split("/");
  if (!/^[\x20-\x7e]+$/u.test(value)) fail("runtime_path_invalid", "bootstrap Runtime paths must be ASCII");
  if (parts.some((part) => !part || part === "." || part === ".." || /[\u0000-\u001f\u007f]/u.test(part))) {
    fail("runtime_path_invalid", "Runtime path contains an unsafe segment");
  }
  if (targetOs === "windows") {
    const reserved = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$/iu;
    if (parts.some((part) => reserved.test(part) || /[. ]$/u.test(part) || /[:*?"<>|]/u.test(part))) {
      fail("runtime_path_invalid", "Runtime path is not portable to Windows");
    }
  }
}

function currentTarget() {
  const os = { darwin: "macos", win32: "windows", linux: "linux" }[hostPlatform()];
  const architecture = { arm64: "arm64", x64: "amd64" }[hostArch()];
  if (!os || !architecture) fail("platform_unsupported", "this operating system or CPU is unsupported");
  const glibc = os === "linux" ? process.report?.getReport?.().header?.glibcVersionRuntime ?? null : null;
  return { os, arch: architecture, osVersion: hostRelease(), glibc };
}

export function hasLegacySignatureField(manifest) {
  return manifest !== null && typeof manifest === "object" && Object.hasOwn(manifest, "signatures");
}

export function validateManifest(value, { enforcePlatform = true } = {}) {
  const envelope = exactKeys(value, hasLegacySignatureField(value) ? ["runtime_id", "payload", "signatures"] : ["runtime_id", "payload"], "manifest_invalid");
  const payload = exactKeys(
    envelope.payload,
    [
      "schema",
      "contract_version",
      "release_version",
      "symlink_policy",
      "archive_size",
      "archive_sha256",
      "target",
      "python",
      "profiles",
      "operation_registry_digest",
      "components",
      "capabilities",
      "files",
      "sbom",
    ],
    "manifest_payload_invalid",
  );
  if (payload.schema !== "algorover-runtime-manifest-v1" || payload.contract_version?.major !== 1 || payload.symlink_policy !== "dereference_and_forbid") {
    fail("manifest_version_unsupported", "Runtime Manifest version or policy is unsupported");
  }
  if (!Number.isSafeInteger(payload.archive_size) || payload.archive_size < 1 || !isDigest(payload.archive_sha256)) {
    fail("archive_identity_invalid", "Runtime archive identity is invalid");
  }
  if (envelope.runtime_id !== sha256(canonicalBytes(payload))) fail("runtime_identity_invalid", "Runtime ID differs from canonical payload");
  const target = exactKeys(
    payload.target,
    ["os", "arch", "minimum_os_version", "libc_family", "minimum_libc_version", "archive_format"],
    "target_invalid",
  );
  if (target.archive_format !== "zip") fail("archive_format_unsupported", "bootstrap currently accepts ZIP Runtime archives");
  if (enforcePlatform) {
    const host = currentTarget();
    if (target.os !== host.os || target.arch !== host.arch) fail("platform_mismatch", "Runtime target differs from this machine");
    if (target.os === "linux") {
      if (target.libc_family !== "glibc" || typeof target.minimum_libc_version !== "string" || typeof host.glibc !== "string" || compareNumericVersion(host.glibc, target.minimum_libc_version) < 0) fail("platform_mismatch", "Runtime requires a newer glibc platform");
    }
  }
  const python = exactKeys(
    payload.python,
    ["implementation", "version", "abi", "executable", "isolated", "user_site_enabled"],
    "python_identity_invalid",
  );
  const pythonVersion = typeof python.version === "string" ? /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/u.exec(python.version) : null;
  if (python.implementation !== "cpython" || pythonVersion === null || compareNumericVersion(python.version, "3.12.0") < 0 || python.abi !== `cp${pythonVersion[1]}${pythonVersion[2]}` || python.isolated !== true || python.user_site_enabled !== false) {
    fail("python_identity_invalid", "Runtime Python identity is unsupported");
  }
  if (!Array.isArray(payload.files) || payload.files.length < 1 || payload.files.length > MAX_FILES) {
    fail("runtime_inventory_invalid", "Runtime file inventory is invalid");
  }
  const paths = new Set();
  const portable = new Set();
  for (const entry of payload.files) {
    exactKeys(entry, ["path", "kind", "size", "sha256", "executable"], "runtime_inventory_invalid");
    validateRelativePath(entry.path, target.os);
    if (entry.kind !== "file" || !Number.isSafeInteger(entry.size) || entry.size < 0 || !isDigest(entry.sha256) || typeof entry.executable !== "boolean") {
      fail("runtime_inventory_invalid", "Runtime file entry is invalid");
    }
    if (paths.has(entry.path)) fail("runtime_path_collision", "Runtime contains duplicate paths");
    paths.add(entry.path);
    const key = ["windows", "macos"].includes(target.os) ? entry.path.normalize("NFC").toLocaleLowerCase("en-US") : entry.path;
    if (portable.has(key)) fail("runtime_path_collision", "Runtime paths collide on the target platform");
    portable.add(key);
  }
  validateRelativePath(python.executable, target.os);
  const pythonEntry = payload.files.find((entry) => entry.path === python.executable);
  if (!pythonEntry?.executable) fail("python_identity_invalid", "bundled Python executable is missing");
  return envelope;
}

function validateFunctionalUrl(value) {
  let parsed;
  try { parsed = new URL(value); } catch { fail("download_url_invalid", "Runtime download URL is invalid"); }
  if (!["http:", "https:"].includes(parsed.protocol) || parsed.username || parsed.password) fail("download_url_invalid", "Runtime download URL must use HTTP(S) without credentials");
  return parsed;
}

export function validateFunctionalChannel(value, channelUrl, { enforcePlatform = true, expectedProduct = null, expectedProductVersion = null } = {}) {
  const channel = exactKeys(value, ["schema", "product", "channel", "bootstrap", "targets"], "channel_invalid");
  if (channel.schema !== "algorover-channel-v1" || channel.product !== "live" || !["local", "production"].includes(channel.channel)) fail("channel_invalid", "functional Runtime channel is invalid");
  if (expectedProduct !== null && channel.product !== expectedProduct) fail("runtime_product_incompatible", "plugin selected another product Runtime channel");
  const bootstrap = exactKeys(channel.bootstrap, ["version", "url", "size", "sha256"], "channel_invalid");
  if (typeof bootstrap.version !== "string" || !Number.isSafeInteger(bootstrap.size) || bootstrap.size < 1 || !isDigest(bootstrap.sha256)) fail("channel_invalid", "Bootstrap artifact is invalid");
  validateFunctionalUrl(channelUrl); validateFunctionalUrl(bootstrap.url);
  if (!Array.isArray(channel.targets) || channel.targets.length < 1) fail("channel_invalid", "Runtime channel has no targets");
  const host = enforcePlatform ? currentTarget() : null;
  let selected = null;
  for (const raw of channel.targets) {
    const target = exactKeys(raw, ["os", "arch", "runtime_id", "release_version", "manifest_url", "archive_url", "archive_size", "archive_sha256"], "channel_invalid");
    if (!["macos", "windows", "linux"].includes(target.os) || !["arm64", "amd64"].includes(target.arch) || typeof target.release_version !== "string" || !isDigest(target.runtime_id) || !Number.isSafeInteger(target.archive_size) || target.archive_size < 1 || !isDigest(target.archive_sha256)) fail("channel_invalid", "Runtime target is invalid");
    validateFunctionalUrl(target.manifest_url); validateFunctionalUrl(target.archive_url);
    if (host === null || (host.os === target.os && host.arch === target.arch)) {
      if (selected !== null) fail("channel_target_ambiguous", "Runtime channel selected more than one target");
      selected = target;
    }
  }
  if (selected === null) {
    const available = channel.targets.map((target) => `${target.os}-${target.arch}`).join(", ");
    const hostLabel = host === null ? "unknown" : `${host.os}-${host.arch}`;
    fail("platform_unsupported", `Runtime channel has no matching target for ${hostLabel}; available targets: ${available}`);
  }
  if (expectedProductVersion !== null && selected.release_version !== expectedProductVersion) fail("runtime_version_incompatible", "plugin requires another Runtime product version");
  return { channel, target: selected };
}

function manifestProduct(manifest) {
  const profiles = manifest?.payload?.profiles;
  if (!Array.isArray(profiles) || profiles.length !== 1 || profiles[0] !== "live") fail("runtime_product_incompatible", "Runtime must contain exactly one product profile");
  return profiles[0];
}

function isSemver(value) { return typeof value === "string" && /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?$/u.test(value); }
function compareSemver(left, right) {
  if (!isSemver(left) || !isSemver(right)) fail("version_invalid", "version is not SemVer");
  const a = left.split("-", 1)[0].split(".").map(Number);
  const b = right.split("-", 1)[0].split(".").map(Number);
  for (let index = 0; index < 3; index += 1) if (a[index] !== b[index]) return a[index] < b[index] ? -1 : 1;
  return 0;
}
function compareNumericVersion(left, right) {
  const a = String(left).split(".").map(Number);
  const b = String(right).split(".").map(Number);
  if (a.some((value) => !Number.isSafeInteger(value) || value < 0) || b.some((value) => !Number.isSafeInteger(value) || value < 0)) fail("platform_mismatch", "platform version is invalid");
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    const x = a[index] ?? 0; const y = b[index] ?? 0;
    if (x !== y) return x < y ? -1 : 1;
  }
  return 0;
}

function isDigest(value) {
  return typeof value === "string" && /^sha256:[0-9a-f]{64}$/u.test(value);
}

async function fileDigest(path) {
  const digest = createHash("sha256");
  await pipeline(createReadStream(path), new Transform({ transform(chunk, _encoding, callback) { digest.update(chunk); callback(); } }));
  return `sha256:${digest.digest("hex")}`;
}

function readExactly(descriptor, buffer, offset, length, position) {
  let completed = 0;
  while (completed < length) {
    const count = readSync(descriptor, buffer, offset + completed, length - completed, position + completed);
    if (count === 0) fail("archive_invalid", "Runtime ZIP ended unexpectedly");
    completed += count;
  }
}

function parseZipEntries(archivePath, expected) {
  const descriptor = openSync(archivePath, "r");
  try {
    const size = fstatSync(descriptor).size;
    const tailLength = Math.min(size, 65_557);
    const tail = Buffer.alloc(tailLength);
    readExactly(descriptor, tail, 0, tailLength, size - tailLength);
    let eocd = -1;
    for (let index = tail.length - 22; index >= 0; index -= 1) {
      if (tail.readUInt32LE(index) === 0x06054b50) { eocd = index; break; }
    }
    if (eocd < 0) fail("archive_invalid", "Runtime ZIP has no end record");
    const disk = tail.readUInt16LE(eocd + 4);
    const centralDisk = tail.readUInt16LE(eocd + 6);
    const count = tail.readUInt16LE(eocd + 10);
    const centralSize = tail.readUInt32LE(eocd + 12);
    const centralOffset = tail.readUInt32LE(eocd + 16);
    const commentLength = tail.readUInt16LE(eocd + 20);
    if (disk !== 0 || centralDisk !== 0 || count === 0xffff || centralSize === 0xffffffff || centralOffset === 0xffffffff || eocd + 22 + commentLength !== tail.length) {
      fail("archive_zip64_unsupported", "Runtime ZIP central directory is unsupported");
    }
    if (count !== expected.size || centralOffset + centralSize > size) fail("archive_inventory_mismatch", "Runtime ZIP inventory differs");
    const central = Buffer.alloc(centralSize);
    readExactly(descriptor, central, 0, centralSize, centralOffset);
    const entries = [];
    const names = new Set();
    let cursor = 0;
    for (let entryIndex = 0; entryIndex < count; entryIndex += 1) {
      if (cursor + 46 > central.length || central.readUInt32LE(cursor) !== 0x02014b50) fail("archive_invalid", "Runtime ZIP central entry is invalid");
      const flags = central.readUInt16LE(cursor + 8);
      const method = central.readUInt16LE(cursor + 10);
      let compressedSize = central.readUInt32LE(cursor + 20);
      let uncompressedSize = central.readUInt32LE(cursor + 24);
      const nameLength = central.readUInt16LE(cursor + 28);
      const extraLength = central.readUInt16LE(cursor + 30);
      const entryCommentLength = central.readUInt16LE(cursor + 32);
      const externalAttributes = central.readUInt32LE(cursor + 38);
      let localOffset = central.readUInt32LE(cursor + 42);
      const end = cursor + 46 + nameLength + extraLength + entryCommentLength;
      if (end > central.length || (flags & 1) !== 0 || ![0, 8].includes(method)) fail("archive_invalid", "Runtime ZIP entry is encrypted, truncated or unsupported");
      const name = central.subarray(cursor + 46, cursor + 46 + nameLength).toString("utf8");
      const extra = central.subarray(cursor + 46 + nameLength, cursor + 46 + nameLength + extraLength);
      const zip64 = parseZip64(extra, uncompressedSize === 0xffffffff, compressedSize === 0xffffffff, localOffset === 0xffffffff);
      if (uncompressedSize === 0xffffffff) uncompressedSize = zip64.shift();
      if (compressedSize === 0xffffffff) compressedSize = zip64.shift();
      if (localOffset === 0xffffffff) localOffset = zip64.shift();
      const mode = externalAttributes >>> 16;
      if ((mode & 0o170000) === 0o120000 || name.endsWith("/")) fail("archive_symlink", "Runtime ZIP contains a link or directory entry");
      if (names.has(name) || !expected.has(name)) fail("archive_inventory_mismatch", "Runtime ZIP contains an unexpected or duplicate path");
      names.add(name);
      entries.push({ name, method, compressedSize, uncompressedSize, localOffset });
      cursor = end;
    }
    if (cursor !== central.length || names.size !== expected.size) fail("archive_inventory_mismatch", "Runtime ZIP central directory differs");
    return entries;
  } finally {
    closeSync(descriptor);
  }
}

function parseZip64(extra, needsUncompressed, needsCompressed, needsOffset) {
  let cursor = 0;
  while (cursor + 4 <= extra.length) {
    const id = extra.readUInt16LE(cursor);
    const length = extra.readUInt16LE(cursor + 2);
    const value = extra.subarray(cursor + 4, cursor + 4 + length);
    if (cursor + 4 + length > extra.length) break;
    if (id === 0x0001) {
      const result = [];
      let position = 0;
      for (const needed of [needsUncompressed, needsCompressed, needsOffset]) {
        if (!needed) continue;
        if (position + 8 > value.length) fail("archive_invalid", "Runtime ZIP64 entry is incomplete");
        const integer = value.readBigUInt64LE(position);
        if (integer > BigInt(Number.MAX_SAFE_INTEGER)) fail("archive_too_large", "Runtime ZIP entry is too large");
        result.push(Number(integer));
        position += 8;
      }
      return result;
    }
    cursor += 4 + length;
  }
  if (needsUncompressed || needsCompressed || needsOffset) fail("archive_invalid", "Runtime ZIP64 metadata is missing");
  return [];
}

async function extractZip(archivePath, destination, manifest) {
  const expected = new Map(manifest.payload.files.map((entry) => [entry.path, entry]));
  const entries = parseZipEntries(archivePath, expected);
  mkdirSync(destination, { recursive: false, mode: 0o700 });
  const directories = new Set([destination]);
  const archiveDescriptor = openSync(archivePath, "r");
  try {
    for (const entry of entries) {
      const header = Buffer.alloc(30);
      readExactly(archiveDescriptor, header, 0, header.length, entry.localOffset);
      if (header.readUInt32LE(0) !== 0x04034b50 || header.readUInt16LE(8) !== entry.method) fail("archive_invalid", "Runtime ZIP local header differs");
      const nameLength = header.readUInt16LE(26);
      const extraLength = header.readUInt16LE(28);
      const localName = Buffer.alloc(nameLength);
      readExactly(archiveDescriptor, localName, 0, nameLength, entry.localOffset + 30);
      if (localName.toString("utf8") !== entry.name) fail("archive_invalid", "Runtime ZIP path identity differs");
      const dataStart = entry.localOffset + 30 + nameLength + extraLength;
      const destinationPath = safeDestination(destination, entry.name);
      mkdirSync(dirname(destinationPath), { recursive: true, mode: 0o700 });
      for (let directory = dirname(destinationPath); directory.startsWith(destination) && !directories.has(directory); directory = dirname(directory)) directories.add(directory);
      const expectedEntry = expected.get(entry.name);
      let written = 0;
      const digest = createHash("sha256");
      const meter = new Transform({
        transform(chunk, _encoding, callback) {
          written += chunk.length;
          if (written > expectedEntry.size) return callback(new BootstrapError("archive_file_size_mismatch", "Runtime ZIP member expands beyond its manifest size"));
          digest.update(chunk);
          callback(null, chunk);
        },
      });
      // The file is flushed before it counts as installed: without that a power loss soon
      // after installation can leave a file of the right size with other content, which the
      // size-only check of an ordinary start cannot see.
      const descriptor = openSync(destinationPath, "wx", expectedEntry.executable ? 0o755 : 0o644);
      try {
        if (entry.compressedSize !== 0) {
          const input = createReadStream(archivePath, { start: dataStart, end: dataStart + entry.compressedSize - 1 });
          const output = new Writable({ write(chunk, _encoding, callback) {
            try {
              for (let offset = 0; offset < chunk.length;) offset += writeSync(descriptor, chunk, offset);
              callback();
            } catch (error) { callback(error); }
          } });
          await (entry.method === 8 ? pipeline(input, createInflateRaw(), meter, output) : pipeline(input, meter, output));
        }
        flushDescriptor(descriptor);
      } finally {
        closeSync(descriptor);
      }
      if (written !== expectedEntry.size || written !== entry.uncompressedSize || `sha256:${digest.digest("hex")}` !== expectedEntry.sha256) {
        fail("archive_file_digest_mismatch", "Runtime ZIP member differs from its manifest identity");
      }
      if (process.platform !== "win32") chmodSync(destinationPath, expectedEntry.executable ? 0o755 : 0o644);
    }
    for (const directory of directories) flushDirectory(directory);
  } finally {
    closeSync(archiveDescriptor);
  }
}

function flushDescriptor(descriptor) {
  try { fsyncSync(descriptor); } catch (error) {
    if (!["EINVAL", "ENOTSUP", "ENOSYS"].includes(error?.code)) throw error;
  }
}

function flushDirectory(path) {
  if (process.platform === "win32") return;
  let descriptor;
  try { descriptor = openSync(path, "r"); fsyncSync(descriptor); } catch { /* best effort */ } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

function safeDestination(root, relative) {
  const destination = resolve(root, ...relative.split("/"));
  const prefix = resolve(root) + sep;
  if (!destination.startsWith(prefix)) fail("archive_path_escape", "Runtime archive path escapes the candidate root");
  return destination;
}

async function verifyTree(root, manifest, { content = true } = {}) {
  for (const entry of manifest.payload.files) {
    const path = safeDestination(root, entry.path);
    let metadata;
    try {
      let current = resolve(root);
      for (const part of entry.path.split("/")) {
        current = join(current, part);
        const component = lstatSync(current);
        if (component.isSymbolicLink()) fail("runtime_symlink", "installed Runtime contains a symlink");
      }
      metadata = lstatSync(path);
    } catch (error) {
      if (error instanceof BootstrapError) throw error;
      fail("runtime_file_missing", "installed Runtime file is missing");
    }
    if (!metadata.isFile() || metadata.size !== entry.size || (content && await fileDigest(path) !== entry.sha256)) fail("runtime_file_digest_mismatch", "installed Runtime file differs");
  }
}

function atomicJson(path, value, mode = 0o600) {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  const temporary = join(dirname(path), `.${basename(path)}.${randomUUID()}.tmp`);
  try {
    const descriptor = openSync(temporary, "wx", mode);
    try {
      writeSync(descriptor, `${canonical(value)}\n`);
      flushDescriptor(descriptor);
    } finally {
      closeSync(descriptor);
    }
    renameSync(temporary, path);
    if (process.platform !== "win32") chmodSync(path, mode);
    flushDirectory(dirname(path));
  } finally {
    rmSync(temporary, { force: true });
  }
}

// A release directory is named by the first 16 hex digits of its Runtime ID, which keeps
// 48 characters of the Windows path budget. The full ID stays the identity: every reader
// compares the directory's RUNTIME.json runtime_id. The Host (release/resolver.py) and the
// plugin resolvers name it the same way.
const RELEASE_DIRECTORY_CHARS = 16;
const RELEASE_DIRECTORY = /^[0-9a-f]{16}$/u;

function runtimeDirectory(runtimeId) {
  if (!isDigest(runtimeId)) fail("runtime_identity_invalid", "Runtime ID is invalid");
  return runtimeId.slice("sha256:".length, "sha256:".length + RELEASE_DIRECTORY_CHARS);
}

function releaseRoot(stateRoot, runtimeId) {
  return join(stateRoot, "releases", runtimeDirectory(runtimeId));
}

// 64-character directories that have not been migrated can still be queried, started, stopped and repaired; new installs write only short directories.
// After an upgrade, gc removes the old directory once the interpreter has exited. Delete the old-format read once every supported version uses short directories.
const LEGACY_RELEASE_DIRECTORY = /^[0-9a-f]{64}$/u;

function legacyReleaseRoot(stateRoot, runtimeId) {
  return join(stateRoot, "releases", runtimeId.slice("sha256:".length));
}

function installedReleaseRoot(stateRoot, runtimeId) {
  const current = releaseRoot(stateRoot, runtimeId);
  const legacy = legacyReleaseRoot(stateRoot, runtimeId);
  return !existsSync(current) && existsSync(legacy) ? legacy : current;
}

function releaseDirectoryHolds(name, runtimeId) {
  return RELEASE_DIRECTORY.test(name) ? runtimeDirectory(runtimeId) === name : `sha256:${name}` === runtimeId;
}

function requireReleaseSlot(root, runtimeId) {
  let installed;
  try { installed = JSON.parse(readFileSync(join(root, "RUNTIME.json"), "utf8"))?.runtime_id; } catch { return; }
  if (installed !== runtimeId) fail("runtime_directory_conflict", "Runtime release directory holds another Runtime");
}

function readPointer(path) {
  let value;
  try { value = JSON.parse(readFileSync(path, "utf8")); } catch { fail("runtime_pointer_invalid", "active Runtime pointer is invalid"); }
  exactKeys(value, ["schema", "current_runtime_id", "previous_runtime_id"], "runtime_pointer_invalid");
  if (value.schema !== "algorover-runtime-pointer-v1" || !isDigest(value.current_runtime_id) || (value.previous_runtime_id !== null && !isDigest(value.previous_runtime_id))) {
    fail("runtime_pointer_invalid", "active Runtime pointer identity is invalid");
  }
  return value;
}

async function withInstallLock(stateRoot, action) {
  return withStateLock(stateRoot, "install.lock", action);
}

export async function withLifecycleLock(stateRoot, action) {
  return withStateLock(stateRoot, "lifecycle.lock", action, 19 * 60_000);
}

async function withStateLock(stateRoot, name, action, timeoutMs = 180_000) {
  mkdirSync(stateRoot, { recursive: true, mode: 0o700 });
  const lock = join(stateRoot, name);
  const deadline = Date.now() + timeoutMs;
  while (true) {
    try {
      mkdirSync(lock, { mode: 0o700 });
      break;
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
      let owner;
      try { owner = JSON.parse(readFileSync(join(lock, "owner.json"), "utf8")); } catch { owner = null; }
      // A competing mkdir owner may not have written owner.json yet.
      if (owner === null) {
        try { if (Date.now() - lstatSync(lock).mtimeMs < 5_000) { await new Promise((accept) => setTimeout(accept, 50)); continue; } } catch { continue; }
      }
      const birth = owner !== null && Number.isSafeInteger(owner.pid) ? processBirth(owner.pid) : null;
      if (owner === null || !Number.isSafeInteger(owner.pid) || !processExists(owner.pid)
          || (typeof owner.birth === "string" && birth !== null && owner.birth !== birth)) {
        const stale = `${lock}.stale-${randomUUID()}`;
        try { renameSync(lock, stale); rmSync(stale, { recursive: true, force: true }); } catch { /* another waiter recovered it */ }
        continue;
      }
      if (Date.now() >= deadline) fail("runtime_busy", "another Runtime installation did not finish in time");
      await new Promise((accept) => setTimeout(accept, 100));
    }
  }
  const ownerId = randomUUID();
  atomicJson(join(lock, "owner.json"), { schema: "algorover-bootstrap-lock-v1", pid: process.pid, birth: processBirth(process.pid), owner_id: ownerId });
  try { return await action(); } finally {
    let current;
    try { current = JSON.parse(readFileSync(join(lock, "owner.json"), "utf8")); } catch { current = null; }
    if (current?.owner_id === ownerId) rmSync(lock, { recursive: true, force: true });
  }
}

function processBirth(pid) {
  if (!Number.isSafeInteger(pid) || pid <= 0) return null;
  if (process.platform === "linux") {
    try { const fields = readFileSync(`/proc/${pid}/stat`, "utf8").split(") ")[1].split(" "); return `linux:${fields[19]}`; } catch { return null; }
  }
  if (process.platform === "darwin") {
    const result = spawnSync("/bin/ps", ["-o", "lstart=", "-p", String(pid)], { encoding: "utf8", timeout: 1000 });
    return result.status === 0 && result.stdout.trim() ? `macos:${result.stdout.trim()}` : null;
  }
  if (process.platform === "win32") {
    const powershell = join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
    const result = spawnSync(powershell, ["-NoProfile", "-NonInteractive", "-Command", `(Get-Process -Id ${pid} -ErrorAction Stop).StartTime.ToUniversalTime().Ticks`], { encoding: "utf8", timeout: 3000, windowsHide: true });
    return result.status === 0 && /^\d+$/.test(result.stdout.trim()) ? `windows:${result.stdout.trim()}` : null;
  }
  return null;
}

function processExists(pid) {
  try { process.kill(pid, 0); return true; } catch (error) { return error?.code === "EPERM"; }
}

function directoryBytes(root) {
  let total = 0;
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const path = join(root, entry.name);
    const metadata = lstatSync(path);
    if (metadata.isSymbolicLink()) fail("runtime_path_invalid", "Runtime lifecycle root contains a symbolic link");
    if (metadata.isDirectory()) total += directoryBytes(path);
    else if (metadata.isFile()) total += metadata.size;
  }
  return total;
}

// -- v1 trading state (design/11 section 5, design/13 section 4; D46) ------------------------------
const LEGACY_MAINTENANCE = "/algorover/runtime_maintenance.py";
const LEGACY_JOBS = "runtime-live-process-jobs";

function readSmallJson(path) {
  try {
    const metadata = lstatSync(path);
    return metadata.isFile() && metadata.size <= 1024 * 1024 ? JSON.parse(readFileSync(path, "utf8")) : null;
  } catch { return null; }
}

export function legacyTradingStatePresent(liveStateRoot) {
  const root = join(liveStateRoot, LEGACY_JOBS);
  if (!existsSync(root)) return false;
  if (lstatSync(root).isSymbolicLink() || !lstatSync(root).isDirectory()) fail("legacy_state_invalid", "Legacy trading job root is invalid");
  return readdirSync(root).some((name) => /^job_[A-Za-z0-9_-]{20,128}\.json$/u.test(name)
    && !["succeeded", "completed", "failed", "cancelled"].includes(readSmallJson(join(root, name))?.state));
}

async function legacyTradingJobs(old, liveStateRoot, operation = "inspect", options = {}) {
  if (old === null || !old.manifest.payload.files.some((file) => file.path.endsWith(LEGACY_MAINTENANCE)) || !existsSync(join(liveStateRoot, LEGACY_JOBS)))
    return { jobs: [], pinned_runtime_ids: [] };
  return runLiveMaintenance({ python: old.python, liveStateRoot, runtimeId: old.manifest.runtime_id, operation, env: cleanHostEnvironment(), ...options });
}

export function archiveLegacyTradingState(liveStateRoot, now = new Date()) {
  const stamp = now.toISOString().replaceAll(/[-:]/gu, "").replace(/\.\d+Z$/u, "Z");
  const archive = join(liveStateRoot, "tradingd", "legacy", stamp);
  const moved = [];
  const move = (relative) => {
    const source = join(liveStateRoot, relative);
    if (!existsSync(source)) return;
    if (lstatSync(source).isSymbolicLink()) fail("legacy_state_invalid", "Legacy trading state contains a link");
    const target = join(archive, relative);
    mkdirSync(dirname(target), { recursive: true, mode: 0o700 });
    renameSync(source, target);
    moved.push(relative.split(sep).join("/"));
  };
  move(LEGACY_JOBS);
  move("runtime-live-intents");
  const roots = ["strategies"];
  const accounts = join(liveStateRoot, "accounts");
  if (existsSync(accounts) && lstatSync(accounts).isDirectory())
    for (const entry of readdirSync(accounts, { withFileTypes: true })) if (entry.isDirectory()) roots.push(join("accounts", entry.name, "strategies"));
  for (const root of roots) {
    const absolute = join(liveStateRoot, root);
    if (!existsSync(absolute) || !lstatSync(absolute).isDirectory() || lstatSync(absolute).isSymbolicLink()) continue;
    move(join(root, ".locks", "trading-start.lock"));
    for (const strategy of readdirSync(absolute, { withFileTypes: true })) {
      if (!strategy.isDirectory() || strategy.name.startsWith(".")) continue;
      move(join(root, strategy.name, "running.json"));
      const runs = join(absolute, strategy.name, "runs");
      if (!existsSync(runs) || !lstatSync(runs).isDirectory()) continue;
      for (const run of readdirSync(runs, { withFileTypes: true })) {
        if (!run.isDirectory()) continue;
        const mode = readSmallJson(join(runs, run.name, "run.json"))?.mode ?? readSmallJson(join(runs, run.name, "execution.json"))?.mode;
        if (mode === "demo" || mode === "live") move(join(root, strategy.name, "runs", run.name));
      }
    }
  }
  return { archive: moved.length ? archive : null, moved };
}

function removeGeneratedFilesystemMetadata(root, errorCode) {
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    if (!GENERATED_FILESYSTEM_METADATA.has(entry.name)) continue;
    const path = join(root, entry.name);
    const metadata = lstatSync(path);
    if (!metadata.isFile() || metadata.isSymbolicLink()) fail(errorCode, "Generated filesystem metadata is invalid");
    rmSync(path, { force: true });
  }
}

function cleanupManifest(entry) {
  let manifest;
  try {
    manifest = validateManifest(JSON.parse(readFileSync(join(entry.path, "RUNTIME.json"), "utf8")), { enforcePlatform: false });
  } catch (error) {
    if (error instanceof BootstrapError && error.code === "runtime_identity_invalid") return null;
    throw error;
  }
  return releaseDirectoryHolds(entry.name, manifest.runtime_id) ? manifest : null;
}

export async function garbageCollect({ stateRoot, pluginStateRoot = null, maximumReleases = 1, maximumBytes = 5 * 1024 ** 3, force = false }) {
  if (!Number.isSafeInteger(maximumReleases) || maximumReleases < 1 || !Number.isSafeInteger(maximumBytes) || maximumBytes < 1) fail("gc_policy_invalid", "Runtime GC policy is invalid");
  return withInstallLock(stateRoot, async () => {
    const releases = join(stateRoot, "releases");
    if (!existsSync(releases)) return { removed: [], retained: [], bytes: 0 };
    await recoverRepairBackups(releases);
    removeGeneratedFilesystemMetadata(releases, "runtime_release_root_invalid");
    const pointer = readPointer(join(stateRoot, "current.json"));
    const releaseEntries = readdirSync(releases, { withFileTypes: true });
    const candidate = (name) => name.startsWith(".c-") || name.startsWith(".candidate-");
    for (const entry of releaseEntries.filter((item) => candidate(item.name))) {
      const path = join(releases, entry.name);
      if (!entry.isDirectory() || entry.isSymbolicLink() || lstatSync(path).isSymbolicLink()) fail("runtime_release_root_invalid", "Runtime candidate path is invalid");
      rmSync(path, { recursive: true, force: true });
    }
    const entries = releaseEntries.filter((entry) => !candidate(entry.name)).map((entry) => {
      const legacy = LEGACY_RELEASE_DIRECTORY.test(entry.name);
      if (!(legacy || RELEASE_DIRECTORY.test(entry.name)) || !entry.isDirectory() || entry.isSymbolicLink()) fail("runtime_release_root_invalid", "Runtime releases root contains an unmanaged entry");
      const path = join(releases, entry.name);
      const metadata = lstatSync(path);
      return { name: entry.name, legacy, path, bytes: directoryBytes(path), modified: metadata.mtimeMs };
    }).sort((left, right) => right.modified - left.modified);
    // The pointer protects its release; before the first switch that is still a legacy directory.
    const currentName = entries.some((entry) => entry.name === runtimeDirectory(pointer.current_runtime_id))
      ? runtimeDirectory(pointer.current_runtime_id) : pointer.current_runtime_id.slice("sha256:".length);
    for (const entry of entries) entry.current = entry.name === currentName;
    // Every release other than the current one proves which Runtime it holds before it is kept or removed.
    const unidentified = [];
    for (const entry of entries) {
      if (entry.current) { entry.runtimeId = pointer.current_runtime_id; continue; }
      const manifest = cleanupManifest(entry);
      if (manifest === null) { unidentified.push(entry); continue; }
      entry.runtimeId = manifest.runtime_id;
      entry.executable = safeDestination(entry.path, manifest.payload.python.executable);
    }
    if (unidentified.length > 0 && !force) {
      throw new BootstrapError("runtime_identity_invalid", "Cleanup Runtime identity differs", { paths: unidentified.map((entry) => entry.path).sort() });
    }
    for (const entry of unidentified) rmSync(entry.path, { recursive: true, force: true });
    const manageable = entries.filter((entry) => !unidentified.includes(entry));
    const others = manageable.filter((entry) => !entry.current);
    const inUse = others.length ? runtimeExecutablesInUse(others.map((entry) => entry.executable)) : new Set();
    // A release whose interpreter still runs (a task finishing on the old Runtime, D44) is kept.
    const keep = new Set(manageable.filter((entry) => entry.current || inUse.has(entry.executable)));
    // Any other legacy release is never a rollback candidate: it stays only while its interpreter runs.
    for (const entry of manageable) if (!entry.legacy && keep.size < maximumReleases) keep.add(entry);
    let retainedBytes = [...keep].reduce((sum, entry) => sum + entry.bytes, 0);
    const removed = new Set();
    for (const entry of [...manageable].reverse()) {
      if (keep.has(entry)) continue;
      if (!entry.legacy && manageable.length - removed.size <= maximumReleases && retainedBytes <= maximumBytes) continue;
      rmSync(entry.path, { recursive: true, force: true });
      removed.add(entry);
    }
    for (const root of [join(dirname(stateRoot), "downloads"), join(stateRoot, "probes")]) {
      if (!existsSync(root)) continue;
      if (lstatSync(root).isSymbolicLink() || !lstatSync(root).isDirectory()) fail("runtime_path_invalid", "Runtime temporary root is invalid");
      for (const name of readdirSync(root)) {
        const path = join(root, name);
        if (lstatSync(path).isSymbolicLink()) fail("runtime_path_invalid", "Runtime temporary path is a symbolic link");
        rmSync(path, { recursive: true, force: true });
      }
    }
    const pluginStagesRemoved = pluginStateRoot === null ? [] : garbageCollectPluginStages(pluginStateRoot);
    return { removed: [...removed].map((entry) => entry.runtimeId).sort(), retained: manageable.filter((entry) => !removed.has(entry)).map((entry) => entry.runtimeId).sort(), bytes: retainedBytes, plugin_stages_removed: pluginStagesRemoved, forced: unidentified.map((entry) => entry.path).sort() };
  });
}

function garbageCollectPluginStages(pluginStateRoot) {
  const stages = join(pluginStateRoot, "stages");
  if (!existsSync(stages)) return [];
  if (lstatSync(stages).isSymbolicLink() || !lstatSync(stages).isDirectory()) fail("plugin_state_invalid", "plugin stages root is invalid");
  removeGeneratedFilesystemMetadata(stages, "plugin_state_invalid");
  const keep = new Set();
  try {
    const value = JSON.parse(readFileSync(join(pluginStateRoot, "current-live.json"), "utf8"));
    for (const key of ["current_stage_id", "previous_stage_id"]) if (isDigest(value[key])) keep.add(value[key].slice(7));
  } catch { /* a missing profile pointer protects nothing */ }
  const removed = [];
  for (const entry of readdirSync(stages, { withFileTypes: true })) {
    const path = join(stages, entry.name);
    if (entry.name.startsWith(".candidate-")) {
      if (!entry.isDirectory() || entry.isSymbolicLink()) fail("plugin_state_invalid", "plugin candidate is invalid");
      rmSync(path, { recursive: true, force: true }); removed.push(entry.name); continue;
    }
    if (!/^[0-9a-f]{64}$/u.test(entry.name) || !entry.isDirectory() || entry.isSymbolicLink()) fail("plugin_state_invalid", "plugin stages contain an unmanaged entry");
    if (!keep.has(entry.name)) { rmSync(path, { recursive: true, force: true }); removed.push(entry.name); }
  }
  return removed.sort();
}

function rotateHostLog(logPath, maximumBytes = 10 * 1024 * 1024, retainedFiles = 3) {
  if (!existsSync(logPath) || statSync(logPath).size <= maximumBytes) return;
  for (let index = retainedFiles - 1; index >= 1; index -= 1) {
    const source = `${logPath}.${index}`;
    if (existsSync(source)) renameSync(source, `${logPath}.${index + 1}`);
  }
  renameSync(logPath, `${logPath}.1`);
}

async function recoverRepairBackups(releases, enforcePlatform = true) {
  for (const entry of readdirSync(releases, { withFileTypes: true })) {
    if (!entry.name.startsWith(".repair-")) continue;
    const name = entry.name.slice(".repair-".length);
    if (!RELEASE_DIRECTORY.test(name) && !LEGACY_RELEASE_DIRECTORY.test(name)) continue;
    if (!entry.isDirectory() || entry.isSymbolicLink()) fail("runtime_path_invalid", "Runtime repair backup is invalid");
    const backup = join(releases, entry.name), final = join(releases, name);
    if (!existsSync(final)) {
      renameSync(backup, final);
    } else {
      const manifest = validateManifest(JSON.parse(readFileSync(join(final, "RUNTIME.json"), "utf8")), { enforcePlatform });
      if (!releaseDirectoryHolds(name, manifest.runtime_id)) fail("runtime_identity_invalid", "Runtime repair recovery identity differs");
      await verifyTree(final, manifest);
      rmSync(backup, { recursive: true, force: true });
    }
  }
}

export async function installRuntime({ archivePath, manifestPath, stateRoot, enforcePlatform = true, probe = probeRuntime, beforeActivate = null, repair = false, activate = true }) {
  const manifestBytes = readFileSync(manifestPath);
  if (manifestBytes.length < 2 || manifestBytes.length > MAX_MANIFEST_BYTES) fail("manifest_size_invalid", "Runtime manifest size is invalid");
  let parsed;
  try { parsed = JSON.parse(manifestBytes.toString("utf8")); } catch { fail("manifest_json_invalid", "Runtime manifest is not strict JSON"); }
  const manifest = validateManifest(parsed, { enforcePlatform });
  const archiveMetadata = statSync(archivePath);
  if (!archiveMetadata.isFile() || archiveMetadata.size !== manifest.payload.archive_size || await fileDigest(archivePath) !== manifest.payload.archive_sha256) {
    fail("archive_digest_mismatch", "Runtime archive differs from the manifest");
  }
  return withInstallLock(stateRoot, async () => {
    const releases = join(stateRoot, "releases");
    mkdirSync(releases, { recursive: true, mode: 0o700 });
    await recoverRepairBackups(releases, enforcePlatform);
    const final = installedReleaseRoot(stateRoot, manifest.runtime_id);
    validateWindowsReleasePathBudget(final, manifest);
    requireReleaseSlot(final, manifest.runtime_id);
    const pointerPath = join(stateRoot, "current.json");
    let previous = null;
    if (existsSync(pointerPath)) {
      previous = readPointer(pointerPath);
    }
    if (previous !== null && previous.current_runtime_id !== manifest.runtime_id) {
      const currentPath = join(installedReleaseRoot(stateRoot, previous.current_runtime_id), "RUNTIME.json");
      let current;
      try {
        current = validateManifest(JSON.parse(readFileSync(currentPath, "utf8")), { enforcePlatform });
      } catch (error) {
        if (error instanceof BootstrapError) throw error;
        fail("runtime_identity_invalid", "installed Runtime manifest is invalid");
      }
      if (current.runtime_id !== previous.current_runtime_id) fail("runtime_identity_invalid", "installed Runtime identity differs from its pointer");
    }
    let reused = existsSync(final) && !repair;
    let activated = false;
    if (reused) {
      await verifyTree(final, manifest);
      const installed = JSON.parse(readFileSync(join(final, "RUNTIME.json"), "utf8"));
      if (canonical(installed) !== canonical(manifest)) fail("runtime_identity_invalid", "installed Runtime manifest differs");
      await probe(final, manifest, stateRoot);
    } else {
      // The probe runs Python from the candidate, so its name is exactly as long as the
      // release directory: a probe that loads here proves the same depth loads after the
      // rename, and the path budget above covers both.
      const candidate = join(releases, `.c-${randomBytes(32).toString("hex").slice(0, basename(final).length - ".c-".length)}`);
      try {
        // extractZip hashed every file as it wrote it, and the probe hashes the tree again.
        await extractZip(archivePath, candidate, manifest);
        atomicJson(join(candidate, "RUNTIME.json"), manifest);
        await probe(candidate, manifest, stateRoot);
        if (beforeActivate !== null) await beforeActivate(manifest);
        const backup = join(releases, `.repair-${basename(final)}`);
        const replacing = repair && existsSync(final);
        if (replacing) renameSync(final, backup);
        try { renameSync(candidate, final); } catch (error) {
          if (replacing) renameSync(backup, final);
          throw error;
        }
        activated = true;
        flushDirectory(releases);
        if (replacing) rmSync(backup, { recursive: true, force: true });
      } catch (error) {
        if (error?.code === "ENOSPC") fail("disk_full", "Runtime installation stopped because disk space is exhausted");
        throw error;
      } finally {
        rmSync(candidate, { recursive: true, force: true });
      }
    }
    if (!activated && beforeActivate !== null) await beforeActivate(manifest);
    if (activate) atomicJson(pointerPath, {
      schema: "algorover-runtime-pointer-v1",
      current_runtime_id: manifest.runtime_id,
      previous_runtime_id: previous?.current_runtime_id === manifest.runtime_id ? previous?.previous_runtime_id ?? null : previous?.current_runtime_id ?? null,
    });
    return { runtimeRoot: final, manifest, reused, previousPointer: previous };
  });
}

export async function prepareBoundRuntime({ home, stateRoot, channelUrl, product, version, runtimeIds, repair = false, resumeRuntimeId = null, onProgress = null }) {
  if (!isSemver(version) || runtimeIds.length === 0 || runtimeIds.some(id => !isDigest(id))) fail("runtime_binding_missing", "A fixed release binding is required");
  const os = process.platform === "darwin" ? "macos" : process.platform === "win32" ? "windows" : "linux";
  const arch = process.arch === "x64" ? "amd64" : process.arch;
  const base = new URL(`../releases/${version}/${os}-${arch}/`, channelUrl);
  const downloads = join(home, "downloads");
  mkdirSync(downloads, { recursive: true, mode: 0o700 });
  const manifestPath = join(downloads, `manifest-${randomUUID()}.json`);
  const archiveUrl = new URL("runtime.zip", base).href;
  const archivePath = resumableArchivePath(downloads, archiveUrl);
  let keepPartial = false;
  {
    for (const id of runtimeIds) {
      for (const cacheRoot of [stateRoot, join(stateRoot, "prepared")]) {
        const resumeCurrent = cacheRoot === stateRoot && id === resumeRuntimeId
          && existsSync(join(stateRoot, "current.json")) && readPointer(join(stateRoot, "current.json")).current_runtime_id === id;
        if (repair && cacheRoot === stateRoot && !resumeCurrent) continue;
        try {
          // Hashed in full: this copy is about to replace the running release, possibly days
          // and a restart after it was prepared. A damaged copy is downloaded again below.
          const cached = await runtimeById(cacheRoot, id, { allowLegacy: resumeCurrent, content: true });
          if (manifestProduct(cached.manifest) === product && cached.manifest.payload.release_version === version) {
            return { runtimeRoot: cached.root, manifest: cached.manifest, reused: true };
          }
        } catch (error) {
          if (error?.code === "EACCES" || error?.code === "EPERM") throw error;
        }
      }
    }
  }
  try {
    await download(new URL("RUNTIME.json", base).href, manifestPath, MAX_MANIFEST_BYTES);
    const manifest = validateManifest(JSON.parse(readFileSync(manifestPath, "utf8")));
    if (manifestProduct(manifest) !== product || manifest.payload.release_version !== version || !runtimeIds.includes(manifest.runtime_id)) fail("runtime_identity_incompatible", "Fixed release identity differs");
    // Checked again by installRuntime; here it spares a Runtime download that cannot install.
    validateWindowsReleasePathBudget(installedReleaseRoot(join(stateRoot, "prepared"), manifest.runtime_id), manifest);
    await download(archiveUrl, archivePath, manifest.payload.archive_size, RUNTIME_DOWNLOAD_TIMEOUT_MS, { resume: true, attempts: ARCHIVE_DOWNLOAD_ATTEMPTS, onProgress });
    return await installRuntime({ archivePath, manifestPath, stateRoot: join(stateRoot, "prepared"), repair, activate: false });
  } catch (error) {
    keepPartial = retryableDownload(error);
    throw error;
  } finally {
    rmSync(manifestPath, { force: true });
    if (!keepPartial) rmSync(archivePath, { force: true });
  }
}

async function switchHostIdentity(pluginStateRoot, product) {
  const connection = registeredConnection(pluginStateRoot, product);
  if (!connection || !await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), connection.runtime_id)) return null;
  const authority = JSON.parse(readFileSync(join(pluginStateRoot, "connection-authority.json"), "utf8"));
  const token = authority[`${product}_app`];
  if (typeof token !== "string" || token.length < 40) fail("connection_state_invalid", "Host identity cannot be verified");
  const endpoint = new URL(connection.endpoint); endpoint.pathname = "/host/status";
  const response = await fetch(endpoint, { method: "POST", redirect: "error", signal: AbortSignal.timeout(2000),
    headers: { Authorization: ["Bearer", token].join(" "), "Content-Type": "application/json" }, body: "{}" });
  const identity = response.ok ? await response.json() : null;
  if (identity?.runtime_id !== connection.runtime_id || !Number.isSafeInteger(identity.pid) || identity.pid <= 0)
    fail("runtime_process_identity_unverified", "Host identity cannot be verified");
  return identity;
}

function switchResult(transaction, state) {
  return { schema: "algorover-bootstrap-result-v1", state, runtime_id: transaction.value.target_runtime_id,
    connection_ready: false, required_action: state === "awaiting_confirmation" ? "choose_runtime_switch" : null,
    switch: transaction.value.selection, lifecycle: transaction.value,
    choices: ["defer", "stop_and_continue"] };
}

export async function resumeTradingAfterUpgrade(home, control = tradingdCommand) {
  const result = await control(home, ["--resume-after-upgrade", "--wait", "300"], 330_000);
  // Also covers continuing after the commit: lifecycle is marked ready only when the trading supervisor explicitly confirms it is ready.
  if (!["resumed", "not_held"].includes(result?.result))
    fail("upgrade_trading_not_ready", `Trading stays paused: ${result?.error?.code ?? "engines not ready"}`);
  return result.result;
}

async function completeSwitch({ transaction, runtime, home, stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, hostPort }) {
  transaction.advance("start", { cutover_started: true });
  const started = await startHost({ home, stateRoot, pluginStateRoot, liveStateRoot,
    marketplaceOrigin, environmentName, hostPort, selectedRuntime: runtime });
  const trading = await resumeTradingAfterUpgrade(home);
  transaction.advance("ready", { blockers: [], last_error: null });
  try {
    await garbageCollect({ stateRoot, pluginStateRoot, maximumReleases: 1 });
    if (transaction.value.retired_directory) rmSync(join(stateRoot, "retired", transaction.value.retired_directory), { recursive: true, force: true });
  } catch { transaction.advance("ready", { cleanup_pending: true }); }
  return { schema: "algorover-bootstrap-result-v1", runtime_id: runtime.manifest.runtime_id, reused: runtime.reused ?? false, offline: runtime.reused ?? false,
    host: started, trading, lifecycle: transaction.value };
}

export function previousRuntime(stateRoot, transaction, previousId, product) {
  if (!previousId) return null;
  // ``root`` is where the old Host ran from, also when a switch already retired the directory.
  const installed = releaseRoot(stateRoot, previousId), legacy = legacyReleaseRoot(stateRoot, previousId);
  const legacyRetired = transaction.value.retired_directory?.startsWith(`${basename(legacy)}-`) ?? false;
  const root = !existsSync(join(installed, "RUNTIME.json")) && (existsSync(join(legacy, "RUNTIME.json")) || legacyRetired) ? legacy : installed;
  const manifestPath = existsSync(join(root, "RUNTIME.json")) ? join(root, "RUNTIME.json")
    : transaction.value.retired_directory ? join(stateRoot, "retired", transaction.value.retired_directory, "RUNTIME.json") : null;
  // This install is being replaced. A missing or rewritten manifest cannot name leftover
  // processes, and the new Runtime still has to pass its own identity check.
  if (!manifestPath) return null;
  let manifest;
  try {
    manifest = validateManifest(JSON.parse(readFileSync(manifestPath, "utf8")));
  } catch (error) {
    if (error instanceof BootstrapError && error.code === "runtime_identity_invalid") return null;
    throw error;
  }
  if (manifest.runtime_id !== previousId || manifestProduct(manifest) !== product) return null;
  return { root, manifest, python: safeDestination(root, manifest.payload.python.executable) };
}

function oldHostProcesses(old, identity) {
  const found = old === null ? [] : runtimeProcessesByRole({ python: old.python, roles: ["host", "worker", "dashboard"], birthOf: processBirth });
  const birth = identity ? processBirth(identity.pid) : null;
  if (birth && !found.some((item) => item.pid === identity.pid)) found.push({ pid: identity.pid, birth, role: "host" });
  return found;
}

async function forwardUpgrade({ home, stateRoot, pluginStateRoot, liveStateRoot, product, environmentName, marketplaceOrigin, channelUrl, version, runtimeIds, repair, hostPort, choice = null }) {
  const previous = readLifecycleState(stateRoot);
  if (choice && (previous?.operation_id !== choice.operation_id || previous?.selection?.snapshot_digest !== choice.snapshot_digest
      || previous.target_version !== version || previous.selection.product !== product || previous.selection.environment !== environmentName
      || JSON.stringify(previous.target_ids) !== JSON.stringify(runtimeIds)))
    fail("runtime_switch_selection_stale", "The Runtime switch selection has changed");
  if (choice?.action === "defer") {
    if (previous.cutover_started) fail("runtime_switch_selection_stale", "A started cutover cannot be deferred");
    writeLifecycleState(join(stateRoot, "lifecycle.json"), { ...previous, phase: "deferred", updated_at: new Date().toISOString() });
    return switchResult({ value: { ...previous, phase: "deferred" } }, "deferred");
  }
  const transaction = new LifecycleTransaction(stateRoot, version, runtimeIds);
  let quiesced = false, oldRuntimeId = null;
  const switchArguments = { home, stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, hostPort };
  try {
    const resumeRuntimeId = previous?.cutover_started && previous.phase !== "ready"
      && previous.target_version === version && runtimeIds.includes(previous.target_runtime_id) ? previous.target_runtime_id : null;
    const prepared = await prepareBoundRuntime({
      home, stateRoot, channelUrl, product, version, runtimeIds, repair, resumeRuntimeId,
      onProgress: (received, total) => transaction.advance("prepare", { download_received: received, download_total: total }),
    });
    const stateMarker = join(liveStateRoot, "runtime-state-format.json");
    if (existsSync(stateMarker)) {
      const metadata = lstatSync(stateMarker);
      if (!metadata.isFile() || metadata.isSymbolicLink() || metadata.size > 4096) fail("product_state_invalid", "Product state format is invalid");
      if (canonical(JSON.parse(readFileSync(stateMarker, "utf8"))) !== canonical({ schema: "algorover-product-state-format-v1", product, version: 1 }))
        fail("product_state_incompatible", "Product state is newer or belongs to another product");
    }
    transaction.advance("inspect", { target_runtime_id: prepared.manifest.runtime_id });
    let pointer = null;
    try { pointer = readPointer(join(stateRoot, "current.json")); } catch { /* first installation */ }
    const shortFinal = releaseRoot(stateRoot, prepared.manifest.runtime_id);
    const legacyFinal = legacyReleaseRoot(stateRoot, prepared.manifest.runtime_id);
    // A same-ID repair keeps the original layout; an old Host still looks the directory up by the full digest, and an interrupted repair also resumes in the original directory.
    const preserveLegacy = pointer?.current_runtime_id === prepared.manifest.runtime_id && !existsSync(shortFinal)
      && (existsSync(legacyFinal) || previous?.retired_directory?.startsWith(`${basename(legacyFinal)}-`));
    const final = preserveLegacy ? legacyFinal : shortFinal;
    validateWindowsReleasePathBudget(final, prepared.manifest);
    requireReleaseSlot(final, prepared.manifest.runtime_id);
    const identity = await switchHostIdentity(pluginStateRoot, product);
    // Past the commit point already (or the new Host already runs from an interrupted
    // switch): continue from the start step, forward only.
    if (previous?.cutover_started && previous.phase !== "ready" && prepared.runtimeRoot === final
        && (pointer?.current_runtime_id === prepared.manifest.runtime_id || identity?.runtime_id === prepared.manifest.runtime_id)) {
      transaction.advance("commit", { cutover_started: true });
      atomicJson(join(stateRoot, "current.json"), { schema: "algorover-runtime-pointer-v1", current_runtime_id: prepared.manifest.runtime_id, previous_runtime_id: null });
      return await completeSwitch({ transaction, runtime: { root: final, manifest: prepared.manifest, reused: prepared.reused }, ...switchArguments });
    }
    const previousId = identity?.runtime_id ?? pointer?.current_runtime_id ?? null;
    oldRuntimeId = previousId;
    const old = previousRuntime(stateRoot, transaction, previousId, product);
    // A same-ID repair replaces byte-identical files: running engines are unaffected and
    // the trading service keeps running; only the Host restarts.
    const tradingAffected = previousId !== prepared.manifest.runtime_id;
    const inspect = async () => {
      const trading = tradingAffected ? await tradingdCommand(home, ["--status"]) : null;
      // Losing IPC contact does not mean there is no trading; an upgrade must not skip the work check and automatically replace a live service.
      if (tradingAffected && !trading?.running && (serviceManager(home, product, environmentName).active("tradingd")
          || (old && runtimeProcessesByRole({ python: old.python, roles: ["tradingd", "engine"], birthOf: processBirth }).length)))
        fail("trading_engine_unresponsive", "Trading state is unknown; explicitly recover the trading service before upgrading");
      const legacy = await legacyTradingJobs(old, liveStateRoot);
      const running = legacy.jobs.filter((job) => job.runtime_in_use);
      const unverified = running.filter((job) => job.runtime_id !== previousId || job.process_evidence !== "running");
      if (legacy.truncated || unverified.length) {
        transaction.advance("inspect", { blockers: unverified.map((job) => ({ job_ref: job.job_ref, runtime_id: job.runtime_id, process_evidence: job.process_evidence })) });
        fail("runtime_process_identity_unverified", "An old task process cannot be verified");
      }
      const jobs = running.map((job) => ({ job_ref: job.job_ref, account_ref: job.account_ref, runtime_id: job.runtime_id, kind: job.kind }));
      // Open trading work pauses on upgrade: the user confirms it (D47).
      if (trading?.work_open) jobs.push({ job_ref: "trading_service", runtime_id: previousId, kind: "trading" });
      return { processes: [], jobs, trading, legacy: running };
    };
    let snapshot = await inspect();
    if (snapshot.jobs.length > 200) fail("runtime_process_inventory_exceeded", "Too many tasks to confirm in one switch");
    const authorized = transaction.value.authorized ?? (choice?.action === "stop_and_continue" ? previous.selection : null);
    if (snapshot.jobs.length && !selectionCovers(authorized, snapshot)) {
      switchSelection(transaction, { product, environment: environmentName, runtimeId: previousId, processes: [], jobs: snapshot.jobs });
      return switchResult(transaction, "awaiting_confirmation");
    }
    const stuck = (snapshot.trading?.engines ?? []).find((engine) => ["crash_loop", "unresponsive"].includes(engine.process));
    if (stuck) fail("trading_engine_unresponsive", "Restart the trading service before upgrading");
    if (authorized) transaction.advance("quiesce", { authorized });
    if (identity) {
      const admission = await controlHost(pluginStateRoot, previousId, product, "quiesce");
      quiesced = admission !== null;
      // Tasks keep running on the old Runtime (D44); only requests in flight block.
      if (admission?.blockers.some((item) => item.code !== "job_active")) fail("host_quiesce_failed", "Requests or invalid task state prevent switching");
    }
    transaction.advance("retire", { cutover_started: true, authorized });
    if (snapshot.legacy.length) {
      for (const job of snapshot.legacy)
        await legacyTradingJobs(old, liveStateRoot, "stop", { jobRef: job.job_ref, accountRef: job.account_ref,
          idempotencyKey: `runtime-switch-${transaction.value.operation_id}-${job.job_ref}` });
      snapshot = await inspect();
      if (snapshot.legacy.length) fail("runtime_process_in_use", "An old trading task survived the confirmed switch");
    }
    if (identity) await stopHost(pluginStateRoot, previousId, product);
    // End the service task even when no Python Host is visible. The Windows launcher
    // sleeps for a minute after a non-zero exit; during that sleep the task is still
    // running, and a later start is ignored as a second instance.
    serviceManager(home, product, environmentName).stop("host");
    const remaining = oldHostProcesses(old, identity);
    if (remaining.length) await stopAuthorizedProcesses(remaining, { birthOf: processBirth });
    // The old Host (and a v1 Dashboard) read this state; move it only once they are gone.
    if (old !== null && existsSync(join(liveStateRoot, LEGACY_JOBS))) archiveLegacyTradingState(liveStateRoot);
    if (snapshot.trading?.running) {
      const drained = await tradingdCommand(home, ["--drain", "--hold-upgrade"], 180_000);
      if (drained?.result === "failed") fail("trading_service_drain_timeout", "The trading service did not drain");
    }
    if (prepared.runtimeRoot !== final) {
      mkdirSync(dirname(final), { recursive: true, mode: 0o700 });
      if (existsSync(final)) {
        const retired = join(stateRoot, "retired");
        mkdirSync(retired, { recursive: true, mode: 0o700 });
        const retiredName = `${basename(final)}-${randomUUID()}`;
        transaction.advance("retire", { retired_directory: retiredName });
        renameSync(final, join(retired, retiredName));
      }
      renameSync(prepared.runtimeRoot, final);
    }
    // Commit point: from here the switch only moves forward.
    transaction.advance("commit", { cutover_started: true });
    atomicJson(join(stateRoot, "current.json"), { schema: "algorover-runtime-pointer-v1", current_runtime_id: prepared.manifest.runtime_id, previous_runtime_id: null });
    return await completeSwitch({ transaction, runtime: { root: final, manifest: prepared.manifest, reused: prepared.reused }, ...switchArguments });
  } catch (error) {
    transaction.failure(error);
    if (quiesced && oldRuntimeId && !transaction.value.cutover_started) await controlHost(pluginStateRoot, oldRuntimeId, product, "resume");
    throw error;
  }
}

export async function controlHost(pluginStateRoot, runtimeId, product, action) {
  if (!["quiesce", "resume"].includes(action)) fail("maintenance_operation_invalid", "Invalid Host maintenance action");
  const connectionPath = join(pluginStateRoot, "connections", `${product}.json`);
  if (!await probeConnection(connectionPath, runtimeId)) return null;
  const connection = JSON.parse(readFileSync(connectionPath, "utf8"));
  const authority = JSON.parse(readFileSync(join(pluginStateRoot, "connection-authority.json"), "utf8"));
  const endpoint = new URL(connection.endpoint);
  endpoint.pathname = `/host/${action}`;
  const response = await fetch(endpoint, { method: "POST", redirect: "error", signal: AbortSignal.timeout(15000),
    headers: { Authorization: ["Bearer", authority[`${product}_app`]].join(" "), "Content-Type": "application/json" }, body: JSON.stringify({ runtime_id: runtimeId }) });
  if (response.status === 404) return null; // Supported first migration from a pre-control Host.
  if (!response.ok) fail("host_quiesce_failed", "Host maintenance admission failed");
  const value = await response.json();
  if (typeof value?.maintenance !== "boolean" || !Array.isArray(value.blockers)) fail("host_quiesce_failed", "Invalid Host admission response");
  return value;
}

export function runtimeInventoryPreflightScript() {
  // This runs before importing any Runtime code. Keep its policy aligned with
  // the Host verifier; declared legacy metadata is still integrity protected.
  return [
    "import json,pathlib,sys",
    "root=pathlib.Path(sys.argv[1])",
    "raw=json.loads((root/'RUNTIME.json').read_text(encoding='utf-8'))",
    "expected={item['path'] for item in raw['payload']['files']}",
    `generated_metadata=${JSON.stringify([...GENERATED_FILESYSTEM_METADATA])}`,
    "def runtime_inventory():",
    "    actual=set()",
    "    for path in root.rglob('*'):",
    "        relative=path.relative_to(root).as_posix()",
    "        if path.is_symlink() or path.is_junction(): raise RuntimeError('Runtime inventory contains a link')",
    "        if path.name in generated_metadata:",
    "            if not path.is_file(): raise RuntimeError('Runtime metadata is not a regular file')",
    "            if relative not in expected: continue",
    "        if path.is_file() and relative!='RUNTIME.json': actual.add(relative)",
    "        elif not path.is_file() and not path.is_dir(): raise RuntimeError('Runtime inventory contains a special file')",
    "    return actual",
    "actual=runtime_inventory()",
    "(_ for _ in ()).throw(RuntimeError(f'Runtime inventory preflight missing={sorted(expected-actual)[:3]} extra={sorted(actual-expected)[:3]}')) if expected!=actual else None",
  ].join("\n");
}

async function probeRuntime(runtimeRoot, manifest, stateRoot) {
  const python = safeDestination(runtimeRoot, manifest.payload.python.executable);
  const probeRoot = join(stateRoot, "probes", randomUUID());
  mkdirSync(probeRoot, { recursive: true, mode: 0o700 });
  const script = [
    runtimeInventoryPreflightScript(),
    "from algorover_core.contracts.runtime_manifest import RuntimeManifestEnvelope",
    "from algorover_runtime_host.release import RuntimeArtifactVerifier,RuntimePlatform",
    "from algorover_runtime_host.release.probe import RuntimeProbe",
    "after_import=runtime_inventory()",
    "(_ for _ in ()).throw(RuntimeError(f'Runtime import mutated tree dont_write={sys.dont_write_bytecode} extra={sorted(after_import-expected)[:10]}')) if after_import!=expected else None",
    "manifest=RuntimeManifestEnvelope.from_dict(raw)",
    "print('runtime_probe_stage=verify_tree',flush=True)",
    "RuntimeArtifactVerifier(RuntimePlatform.current()).verify_tree(root,manifest,allow_installed_manifest=True)",
    "print('runtime_probe_stage=product_probe',flush=True)",
    "RuntimeProbe(pathlib.Path(sys.argv[2]))(root,manifest)",
  ].join("\n");
  try {
    await new Promise((accept, reject) => {
      let tail = "runtime_probe_stage=starting\n";
      let settled = false;
      const child = spawn(python, ["-I", "-B", "-c", script, runtimeRoot, probeRoot], {
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
        env: cleanHostEnvironment(),
      });
      const collect = (chunk) => { tail = (tail + chunk.toString("utf8")).slice(-8192); };
      child.stdout.on("data", collect);
      child.stderr.on("data", collect);
      const deadline = setTimeout(() => {
        if (settled) return;
        settled = true;
        child.kill("SIGKILL");
        atomicJson(join(stateRoot, "probe-failure.json"), { schema: "algorover-runtime-probe-failure-v1", code: "runtime_probe_timeout", diagnostic: tail });
        reject(new BootstrapError("runtime_probe_timeout", "Runtime probe timed out"));
      }, RUNTIME_PROBE_TIMEOUT_MS);
      child.once("error", (error) => {
        if (settled) return;
        settled = true;
        clearTimeout(deadline);
        atomicJson(join(stateRoot, "probe-failure.json"), { schema: "algorover-runtime-probe-failure-v1", code: "runtime_probe_start_failed", diagnostic: String(error?.code ?? "spawn_failed") });
        reject(error);
      });
      child.once("exit", (code) => {
        if (settled) return;
        settled = true;
        clearTimeout(deadline);
        if (code === 0) accept();
        else {
          atomicJson(join(stateRoot, "probe-failure.json"), { schema: "algorover-runtime-probe-failure-v1", code: "runtime_probe_failed", exit_code: code, diagnostic: tail || null });
          reject(new BootstrapError("runtime_probe_failed", "Runtime probe failed"));
        }
      });
    });
    rmSync(join(stateRoot, "probe-failure.json"), { force: true });
  } finally {
    rmSync(probeRoot, { recursive: true, force: true });
  }
}

function retryableDownload(error) {
  return error instanceof BootstrapError && ["download_interrupted", "download_timeout", "channel_unavailable"].includes(error.code);
}

function downloadStep(url) {
  let path = "";
  try { path = new URL(url).pathname; } catch { /* the step name is only a hint */ }
  if (path.endsWith("/RUNTIME.json")) return "manifest";
  if (path.endsWith("/runtime.zip")) return "archive";
  return "channel";
}

function windowsSystemProxyState() {
  if (process.platform !== "win32") return null;
  try {
    const result = spawnSync(windowsSystemExecutable("reg.exe"),
      ["query", "HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Internet Settings", "/v", "ProxyEnable"],
      { encoding: "utf8", timeout: 5000, windowsHide: true });
    if (result.status !== 0) return null;
    return /ProxyEnable\s+REG_DWORD\s+0x0*1\b/iu.test(result.stdout) ? "enabled" : "disabled";
  } catch { return null; }
}

function downloadFailureDetails(url, error) {
  const cause = error?.cause ?? error;
  const code = typeof cause?.code === "string" && cause.code
    ? cause.code
    : /unexpected redirect/iu.test(String(cause?.message ?? "")) ? "REDIRECT" : String(cause?.name ?? "unknown");
  return { cause: code, step: downloadStep(url), system_proxy: windowsSystemProxyState() };
}

function resumableArchivePath(directory, url) {
  return join(directory, `runtime-${createHash("sha256").update(String(url)).digest("hex").slice(0, 32)}.partial`);
}

function downloadProgress(total, onProgress, enabled) {
  let lastAt = 0;
  let lastBytes = -1;
  return (received, force = false, heartbeat = false) => {
    if (!enabled) return;
    const now = Date.now();
    if (!heartbeat && received === lastBytes) return;
    if (!heartbeat && !force && received !== total && now - lastAt < DOWNLOAD_PROGRESS_INTERVAL_MS) return;
    lastAt = now;
    lastBytes = received;
    bootstrapNote(`AlgoRover bootstrap: download_progress ${received}/${total}`);
    onProgress?.(received, total);
  };
}

function bootstrapNote(line) {
  try { writeSync(2, `${line}\n`); } catch { /* A progress line must not fail the download. */ }
}

function linkAbortSignals(signals) {
  const controller = new AbortController();
  const abortFrom = (source) => { if (!controller.signal.aborted) controller.abort(source.reason); };
  for (const source of signals) {
    if (source.aborted) {
      abortFrom(source);
      break;
    }
    source.addEventListener("abort", () => abortFrom(source), { once: true });
  }
  return controller.signal;
}

function partialSize(destination, maximumBytes) {
  if (!existsSync(destination)) return 0;
  const metadata = lstatSync(destination);
  if (!metadata.isFile() || metadata.isSymbolicLink() || metadata.size <= 0 || metadata.size > maximumBytes) {
    rmSync(destination, { force: true });
    return 0;
  }
  return metadata.size;
}

async function download(url, destination, maximumBytes, timeoutMs = METADATA_DOWNLOAD_TIMEOUT_MS, options = {}) {
  const parsed = validateFunctionalUrl(url);
  const attempts = options.attempts ?? 1;
  const resume = options.resume === true;
  const report = downloadProgress(maximumBytes, options.onProgress ?? null, resume);
  const signal = AbortSignal.timeout(timeoutMs);
  let lastError = null;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    if (signal.aborted) break;
    try {
      return await downloadOnce(parsed, destination, maximumBytes, signal, resume, report);
    } catch (error) {
      lastError = error;
      if (!resume || !retryableDownload(error)) rmSync(destination, { force: true });
      if (!resume || !retryableDownload(error) || signal.aborted || attempt === attempts) throw error;
      bootstrapNote(`AlgoRover bootstrap: download_retry ${attempt + 1}/${attempts} ${error.code}`);
    }
  }
  throw lastError ?? new BootstrapError("download_timeout", "Runtime download timed out");
}

async function downloadOnce(parsed, destination, maximumBytes, signal, resume, report) {
  let existing = resume ? partialSize(destination, maximumBytes) : 0;
  if (existing === maximumBytes) {
    report(existing, true);
    return existing;
  }
  const headers = existing > 0 ? { Range: `bytes=${existing}-` } : undefined;
  let written = existing;
  const stall = new AbortController();
  let stallTimer = null;
  let heartbeat = null;
  const stopWatch = () => {
    clearTimeout(stallTimer);
    clearInterval(heartbeat);
  };
  const armStall = () => {
    if (!resume) return;
    clearTimeout(stallTimer);
    stallTimer = setTimeout(() => stall.abort(new DOMException("stalled", "TimeoutError")), ARCHIVE_STALL_MS);
  };
  if (resume) {
    armStall();
    heartbeat = setInterval(() => report(written, false, true), DOWNLOAD_PROGRESS_INTERVAL_MS);
  }
  const requestSignal = resume ? linkAbortSignals([signal, stall.signal]) : signal;
  try {
  let response;
  try {
    response = await fetch(parsed, { redirect: "error", signal: requestSignal, ...(headers === undefined ? {} : { headers }) });
  } catch (error) {
    const timedOut = error?.name === "TimeoutError" || signal.aborted;
    throw new BootstrapError(timedOut ? "download_timeout" : "channel_unavailable", "Runtime source is unavailable", downloadFailureDetails(parsed, error));
  }
  if (response.status === 416) {
    rmSync(destination, { force: true });
    fail("download_interrupted", "Runtime download resume was rejected");
  }
  const appending = response.status === 206 && existing > 0;
  if (response.status !== 200 && !appending) fail("download_failed", `Runtime download failed with HTTP ${response.status}`);
  if (!response.body) fail("download_failed", `Runtime download failed with HTTP ${response.status}`);
  if (!appending && existing > 0) {
    rmSync(destination, { force: true });
    existing = 0;
    written = 0;
  }
  if (appending) {
    const match = /^bytes (\d+)-(\d+)\/(\d+|\*)$/.exec(response.headers.get("content-range") ?? "");
    const total = match === null ? null : match[3] === "*" ? maximumBytes : Number(match[3]);
    if (match === null || Number(match[1]) !== existing || total !== maximumBytes) {
      rmSync(destination, { force: true });
      fail("download_interrupted", "Runtime download resume was rejected");
    }
  }
  const declared = Number(response.headers.get("content-length"));
  if (Number.isSafeInteger(declared) && declared > maximumBytes - existing) fail("download_size_invalid", "Runtime download exceeds its declared size");
  const descriptor = openSync(destination, appending ? "a" : "wx", 0o600);
  let closed = false;
  const closeDestination = (sync) => {
    if (closed) return;
    closed = true;
    if (sync) {
      try { fsyncSync(descriptor); } catch { /* Closing still releases the descriptor. */ }
    }
    closeSync(descriptor);
  };
  const meter = new Transform({
    transform(chunk, _encoding, callback) {
      written += chunk.length;
      if (written > maximumBytes) {
        callback(new BootstrapError("download_size_invalid", "Runtime download exceeds its declared size"));
        return;
      }
      try {
        writeSync(descriptor, chunk);
      } catch (error) {
        callback(error);
        return;
      }
      armStall();
      report(written);
      callback();
    },
  });
  const sink = new Writable({
    write(_chunk, _encoding, callback) { callback(); },
  });
  try {
    await pipeline(Readable.fromWeb(response.body), meter, sink);
    closeDestination(true);
    report(written, true);
    return written;
  } catch (error) {
    try { closeDestination(resume); } catch { /* Closing a failed download must not hide its cause. */ }
    if (error instanceof BootstrapError) {
      if (error.code !== "download_interrupted") rmSync(destination, { force: true });
      throw error;
    }
    if (error?.code === "ENOSPC") {
      rmSync(destination, { force: true });
      fail("disk_full", "Runtime download stopped because disk space is exhausted");
    }
    if (!resume) rmSync(destination, { force: true });
    fail("download_interrupted", "Runtime download was interrupted");
  }
  } finally {
    stopWatch();
  }
}

export async function installFromFunctionalChannel({ home, stateRoot, channelUrl, expectedProduct, expectedProductVersion = null, expectedRuntimeIds = [], beforeActivate = null, enforcePlatform = true, probe = probeRuntime, repair = false }) {
  const downloads = join(home, "downloads");
  mkdirSync(downloads, { recursive: true, mode: 0o700 });
  const channelPath = join(downloads, `channel-${randomUUID()}.json`);
  const manifestPath = join(downloads, `manifest-${randomUUID()}.json`);
  let archivePath = null;
  let keepPartial = false;
  try {
    await download(channelUrl, channelPath, MAX_CHANNEL_BYTES);
    const selected = validateFunctionalChannel(JSON.parse(readFileSync(channelPath, "utf8")), channelUrl, { enforcePlatform, expectedProduct });
    let manifest = null;
    if (expectedProductVersion !== null && selected.target.release_version !== expectedProductVersion) {
      if (!isSemver(expectedProductVersion) || expectedRuntimeIds.length === 0) fail("runtime_version_incompatible", "channel release differs from plugin binding");
      // The mutable channel may advance before an already installed plugin is opened.
      // Its immutable release remains admissible only through the plugin's digest pin.
      const base = new URL(`../releases/${expectedProductVersion}/${selected.target.os}-${selected.target.arch}/`, channelUrl);
      const pinnedManifestUrl = new URL("RUNTIME.json", base).href;
      await download(pinnedManifestUrl, manifestPath, MAX_MANIFEST_BYTES);
      manifest = validateManifest(JSON.parse(readFileSync(manifestPath, "utf8")), { enforcePlatform });
      if (manifest.payload.release_version !== expectedProductVersion) fail("runtime_version_incompatible", "immutable release version differs");
      selected.target = { ...selected.target, runtime_id: manifest.runtime_id, release_version: expectedProductVersion, manifest_url: pinnedManifestUrl, archive_url: new URL("runtime.zip", base).href, archive_size: manifest.payload.archive_size, archive_sha256: manifest.payload.archive_sha256 };
    }
    if (expectedRuntimeIds.length > 0 && !expectedRuntimeIds.includes(selected.target.runtime_id)) fail("runtime_identity_incompatible", "channel Runtime differs from plugin release binding");
    try {
      const active = await activeRuntime(stateRoot);
      if (manifestProduct(active.manifest) !== expectedProduct) fail("runtime_product_incompatible", "installed Runtime belongs to another product");
      if (!repair && active.manifest.runtime_id === selected.target.runtime_id) {
        atomicJson(join(stateRoot, "channel.json"), { schema: "algorover-installed-channel-v1", channel: selected.channel.channel, runtime_id: active.manifest.runtime_id });
        return { runtimeRoot: active.root, manifest: active.manifest, reused: true, previousPointer: readPointer(join(stateRoot, "current.json")) };
      }
    } catch { /* a missing or invalid active Runtime is installed below */ }
    if (manifest === null) {
      await download(selected.target.manifest_url, manifestPath, MAX_MANIFEST_BYTES);
      manifest = validateManifest(JSON.parse(readFileSync(manifestPath, "utf8")), { enforcePlatform });
    }
    if (manifestProduct(manifest) !== expectedProduct) fail("runtime_product_incompatible", "Runtime manifest contains another product profile");
    if (manifest.runtime_id !== selected.target.runtime_id || manifest.payload.archive_size !== selected.target.archive_size || manifest.payload.archive_sha256 !== selected.target.archive_sha256) fail("channel_runtime_mismatch", "Runtime manifest differs from channel");
    validateWindowsReleasePathBudget(installedReleaseRoot(stateRoot, manifest.runtime_id), manifest);
    archivePath = resumableArchivePath(downloads, selected.target.archive_url);
    await download(selected.target.archive_url, archivePath, selected.target.archive_size, RUNTIME_DOWNLOAD_TIMEOUT_MS, { resume: true, attempts: ARCHIVE_DOWNLOAD_ATTEMPTS });
    const installed = await installRuntime({ archivePath, manifestPath, stateRoot, beforeActivate, enforcePlatform, probe, repair });
    atomicJson(join(stateRoot, "channel.json"), { schema: "algorover-installed-channel-v1", channel: selected.channel.channel, runtime_id: installed.manifest.runtime_id });
    return installed;
  } catch (error) {
    keepPartial = retryableDownload(error);
    throw error;
  } finally {
    rmSync(channelPath, { force: true });
    rmSync(manifestPath, { force: true });
    if (archivePath !== null && !keepPartial) rmSync(archivePath, { force: true });
  }
}

async function activeRuntime(stateRoot, { content = false } = {}) {
  const pointer = readPointer(join(stateRoot, "current.json"));
  return runtimeById(stateRoot, pointer.current_runtime_id, { content });
}

async function runtimeById(stateRoot, runtimeId, { allowLegacy = true, content = false } = {}) {
  const root = allowLegacy ? installedReleaseRoot(stateRoot, runtimeId) : releaseRoot(stateRoot, runtimeId);
  const manifest = validateManifest(JSON.parse(readFileSync(join(root, "RUNTIME.json"), "utf8")));
  if (manifest.runtime_id !== runtimeId) fail("runtime_identity_invalid", "Runtime directory and manifest differ");
  await verifyTree(root, manifest, { content });
  return { root, manifest };
}

export async function probeConnection(path, expectedRuntimeId) {
  let connection;
  try { connection = JSON.parse(await readFile(path, "utf8")); } catch { return false; }
  if (connection.runtime_id !== expectedRuntimeId || !validControlConnection(connection)) return false;
  try {
    const response = await fetch(connection.endpoint, {
      method: "POST",
      headers: { Authorization: ["Bearer", connection.bearer_token].join(" "), "Content-Type": "application/json", "X-AlgoRover-Runtime-ID": expectedRuntimeId },
      body: JSON.stringify({ jsonrpc: "2.0", id: "bootstrap-probe", method: "initialize", params: { protocolVersion: "2025-06-18" } }),
      redirect: "error",
      signal: AbortSignal.timeout(1_000),
    });
    if (!response.ok) return false;
    const body = await response.json();
    return body?.result?.serverInfo?.runtimeId === expectedRuntimeId;
  } catch { return false; }
}

function validControlConnection(value) {
  if (!value || !isDigest(value.runtime_id) || typeof value.bearer_token !== "string") return false;
  try {
    const endpoint = new URL(value.endpoint);
    return endpoint.protocol === "http:" && endpoint.hostname === "127.0.0.1" && Boolean(endpoint.port)
      && !endpoint.username && !endpoint.password && !endpoint.search && !endpoint.hash
      && endpoint.pathname === "/mcp/live";
  } catch { return false; }
}


export async function stopHost(pluginStateRoot, runtimeId, product) {
  let connection;
  let authority;
  try {
    connection = JSON.parse(await readFile(join(pluginStateRoot, "connections", `${product}.json`), "utf8"));
    authority = JSON.parse(await readFile(join(pluginStateRoot, "connection-authority.json"), "utf8"));
  } catch {
    return false;
  }
  if (connection.runtime_id !== runtimeId) return false;
  if (!validControlConnection(connection)) return false;
  const appToken = authority[`${product}_app`];
  if (typeof appToken !== "string" || appToken.length < 40) return false;
  let endpoint;
  try {
    endpoint = new URL(connection.endpoint);
    endpoint.pathname = "/host/status";
    endpoint.search = "";
    endpoint.hash = "";
  } catch {
    return false;
  }
  try {
    const headers = { Authorization: ["Bearer", appToken].join(" "), "Content-Type": "application/json" };
    const status = await fetch(endpoint, { method: "POST", headers, body: "{}", redirect: "error", signal: AbortSignal.timeout(1_000) });
    const identity = status.ok ? await status.json() : null;
    if (identity?.runtime_id !== runtimeId) return false;
    endpoint.pathname = "/host/stop";
    const stopped = await fetch(endpoint, { method: "POST", headers, body: JSON.stringify({ runtime_id: runtimeId }), redirect: "error", signal: AbortSignal.timeout(2_000) });
    if (stopped.status !== 202) return false;
    const deadline = Date.now() + 5_000;
    while (Date.now() < deadline) {
      if (!await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), runtimeId) && (!Number.isSafeInteger(identity.pid) || !processExists(identity.pid))) return true;
      await new Promise((accept) => setTimeout(accept, 50));
    }
  } catch {
    return false;
  }
  return false;
}

export function hostArguments({ root, manifest, stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, hostPort, liveDashboardPort }) {
  manifestProduct(manifest);
  if (!marketplaceOrigin) fail("marketplace_origin_missing", "Live Runtime requires --marketplace-origin");
  const values = [
    "--runtime-state-root", stateRoot,
    "--runtime-id", manifest.runtime_id,
    "--plugin-state-root", pluginStateRoot,
    "--live-state-root", liveStateRoot,
    "--live-plugin-template", join(root, "plugins", "algorover-live"),
    "--host-port", String(hostPort),
    "--environment", environmentName,
    "--marketplace-origin", marketplaceOrigin,
    "--live-dashboard-port", String(liveDashboardPort),
  ];
  // The Host of a release that still carries the placeholder field refuses to start without this flag.
  if (hasLegacySignatureField(manifest)) values.push("--functional-unsigned");
  return values;
}

function serviceManager(home, product, environmentName) {
  return new ServiceManager({ home, product, environment: environmentName });
}

export function refreshServices({ home, runtime, product, environmentName, marketplaceOrigin, liveStateRoot, hostArgs, mode, fallback = undefined }) {
  // The record is what a running Host reads; the launcher carries the same value to a Host from
  // before it read the record.
  const previous = readServicesRecord(home);
  const placement = resolvedPlacement(process.env, previous?.placement);
  // Why the services run detached (design/11 section 2); a caller that did not start a service
  // keeps the recorded reason.
  const reason = mode === "detached" ? fallback ?? previous?.fallback ?? null : null;
  const environment = capturedEnvironment(process.env, placement);
  writeLauncher(home, {
    runtimeId: runtime.manifest.runtime_id,
    python: safeDestination(runtime.root, runtime.manifest.payload.python.executable),
    host: hostArgs,
    tradingd: { stateRoot: liveStateRoot, environment: environmentName },
    environment,
  });
  const common = ["--product", product, "--runtime-home", home, "--environment", environmentName,
    "--live-state-root", liveStateRoot, "--marketplace-origin", marketplaceOrigin];
  const bootstrap = realpathSync(fileURLToPath(import.meta.url));
  const names = serviceManager(home, product, environmentName).names;
  const python = safeDestination(runtime.root, runtime.manifest.payload.python.executable);
  writeServicesRecord(home, {
    product, environment: environmentName, mode, ...(reason ? { fallback: reason } : {}), placement, launcher: launcherPath(home), services: names,
    // Windows runs trading service commands without the .vbs launcher (tradingdCommand).
    tradingd_command: [python, "-I", "-B", "-m", "algorover.tradingd", "--environment", environmentName],
    tradingd_environment: { ...environment, ALGOROVER_HOME: liveStateRoot, ALGOROVER_RUNTIME_ID: runtime.manifest.runtime_id },
    control: {
      start_tradingd: [process.execPath, bootstrap, "service", "start", "--service", "tradingd", ...common],
      restart_tradingd: [process.execPath, bootstrap, "service", "restart", "--service", "tradingd", ...common],
    },
  });
}

export async function tradingdCommand(home, args, timeoutMs = 60_000) {
  const launcher = launcherPath(home);
  if (!existsSync(launcher)) return null;
  let command, commandArguments, environment = { ...cleanHostEnvironment() };
  if (process.platform === "win32") {
    // The .vbs launcher cannot return output; named pipes do not depend on the environment.
    const record = readServicesRecord(home);
    if (!record?.tradingd_command) return null;
    [command, ...commandArguments] = [...record.tradingd_command, ...args];
    environment = { ...environment, ...record.tradingd_environment };
  } else {
    [command, commandArguments] = ["/bin/sh", [launcher, "tradingd", ...args]];
  }
  return new Promise((accept, reject) => {
    const child = spawn(command, commandArguments, { stdio: ["ignore", "pipe", "ignore"], windowsHide: true, env: environment });
    let output = "";
    child.stdout.on("data", (chunk) => { output = (output + chunk.toString("utf8")).slice(-65536); });
    const timer = setTimeout(() => child.kill("SIGKILL"), timeoutMs);
    child.once("error", () => { clearTimeout(timer); reject(new BootstrapError("trading_service_command_failed", "Trading service command could not start")); });
    child.once("close", () => {
      clearTimeout(timer);
      try { accept(JSON.parse(output.trim().split("\n").at(-1))); }
      catch { reject(new BootstrapError("trading_service_command_failed", "Trading service command returned no result")); }
    });
  });
}

async function waitForTradingService(home, timeoutMs = 30_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const status = await tradingdCommand(home, ["--status"]);
    if (status?.running) return status;
    await new Promise((accept) => setTimeout(accept, 500));
  }
  fail("trading_service_start_timeout", "The trading service did not start");
}

export async function startHost({ home = null, stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin = null, environmentName = "production", hostPort = DEFAULT_HOST_PORT, selectedRuntime = null, startTimeoutMs = HOST_START_TIMEOUT_MS }) {
  const runtime = selectedRuntime ?? await activeRuntime(stateRoot);
  const { manifest } = runtime;
  const product = manifestProduct(manifest);
  const runtimeHome = home ?? dirname(stateRoot);
  const liveDashboardPort = Number(process.env.ALGOROVER_LIVE_DASHBOARD_PORT ?? ENVIRONMENT_PORTS.production);
  validateEnvironmentIsolation({ environmentName, marketplaceOrigin, runtimeHome, liveStateRoot, liveDashboardPort });
  const hostArgs = hostArguments({ root: runtime.root, manifest, stateRoot, pluginStateRoot, liveStateRoot,
    marketplaceOrigin, environmentName, hostPort, liveDashboardPort });
  const connections = join(pluginStateRoot, "connections");
  const services = serviceManager(runtimeHome, product, environmentName);
  const refresh = (mode, fallback = undefined) => refreshServices({ home: runtimeHome, runtime, product, environmentName, marketplaceOrigin,
    liveStateRoot, hostArgs, mode, fallback });
  const running = await probeConnection(join(connections, `${product}.json`), manifest.runtime_id);
  if (!running && await switchHostIdentity(pluginStateRoot, product))
    fail("runtime_switch_confirmation_required", "A different Host must be confirmed before replacement");
  refresh(readServicesRecord(runtimeHome)?.mode ?? null);
  mkdirSync(join(stateRoot, "logs"), { recursive: true, mode: 0o700 });
  // The trading service keeps running across Host restarts; start it whenever Live is used.
  rotateHostLog(join(stateRoot, "logs", "tradingd.log"));
  services.ensureRunning("tradingd");
  if (running) {
    if (services.mode !== null) refresh(services.mode, services.fallback);
    return { alreadyRunning: true, runtimeId: manifest.runtime_id, service_mode: services.mode };
  }
  // A launcher can still own the service task after its Python Host has exited.
  // End that task before starting, or the new start is ignored while the old one sleeps.
  services.stop("host");
  rotateHostLog(join(stateRoot, "logs", "host.log"));
  services.ensureRunning("host");
  refresh(services.mode, services.fallback);
  const deadline = Date.now() + startTimeoutMs;
  while (Date.now() < deadline) {
    // The Host serves the product page itself; a ready Host is a ready page.
    if (await probeConnection(join(connections, `${product}.json`), manifest.runtime_id))
      return { alreadyRunning: false, runtimeId: manifest.runtime_id, service_mode: services.mode };
    await new Promise((accept) => setTimeout(accept, 100));
  }
  // Starts compare sizes only, so a file of the right size with other content is found
  // here: the failure then names the damage instead of a timeout, and ensure-start reinstalls.
  await verifyTree(runtime.root, manifest);
  fail("host_start_timeout", "Runtime Host did not become ready");
}

function ensureLoopbackNoProxy(environment) {
  const result = { ...environment };
  const proxied = Object.entries(result).some(([key, value]) => ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "ALGOROVER_PROXY_URL"].includes(key.toUpperCase()) && value);
  if (!proxied) return result;
  const names = Object.keys(result).filter((key) => key.toUpperCase() === "NO_PROXY");
  if (names.length === 0) {
    result.NO_PROXY = "127.0.0.1";
    return result;
  }
  for (const name of names) {
    const raw = String(result[name] ?? "");
    const tokens = raw.split(",").map((item) => item.trim()).filter(Boolean);
    if (!tokens.some((item) => item.toLowerCase() === "127.0.0.1")) {
      result[name] = ["127.0.0.1", ...tokens].join(",");
    }
  }
  return result;
}

export function cleanHostEnvironment() {
  // Keep the account home available to Python's platform/path libraries while
  // continuing to drop inherited Python paths, credentials and unrelated
  // process state. Windows Python resolves Path.home() from USERPROFILE (or
  // HOMEDRIVE/HOMEPATH); Unix builds use HOME. USERPROFILE is not the user
  // environment: spawn({env}) replaces inheritance, so proxy variables must
  // be allowlisted or backtests cannot reach venue HTTP endpoints. Forwarded
  // An explicit proxy without a loopback bypass would send Dashboard traffic
  // through it, so NO_PROXY then contains 127.0.0.1. No proxy variable, no invented bypass.
  const allowed = new Set(["SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "LANG", "LC_ALL",
    "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE"]);
  return {
    ...ensureLoopbackNoProxy(Object.fromEntries(Object.entries(process.env).filter(([key]) => allowed.has(key.toUpperCase())))),
    PYTHONDONTWRITEBYTECODE: "1",
    PYTHONNOUSERSITE: "1",
    PYTHONUTF8: "1",
  };
}

export async function doctor({ stateRoot, pluginStateRoot, liveStateRoot, product }) {
  let active = null;
  let runtimeError = null;
  try { active = await activeRuntime(stateRoot, { content: true }); } catch (error) { runtimeError = error instanceof BootstrapError ? error.code : "runtime_invalid"; }
  let channel = null;
  try { channel = JSON.parse(readFileSync(join(stateRoot, "channel.json"), "utf8")); } catch { channel = null; }
  const runtimeId = active?.manifest.runtime_id ?? null;
  const profiles = { [product]: runtimeId === null ? false : await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), runtimeId) };
  let host = null;
  try {
    const owner = JSON.parse(readFileSync(join(stateRoot, "host.lock"), "utf8"));
    host = { pid: Number.isSafeInteger(owner.pid) ? owner.pid : null, running: Number.isSafeInteger(owner.pid) && processExists(owner.pid) };
  } catch { host = { pid: null, running: false }; }
  if (runtimeId !== null) {
    try {
      const connection = JSON.parse(readFileSync(join(pluginStateRoot, "connections", `${product}.json`), "utf8"));
      const authority = JSON.parse(readFileSync(join(pluginStateRoot, "connection-authority.json"), "utf8"));
      const endpoint = new URL(connection.endpoint); endpoint.pathname = "/host/status"; endpoint.search = ""; endpoint.hash = "";
      const response = await fetch(endpoint, { method: "POST", headers: { Authorization: ["Bearer", authority[`${product}_app`]].join(" "), "Content-Type": "application/json" }, body: "{}", redirect: "error", signal: AbortSignal.timeout(2_000) });
      if (response.ok) {
        const value = await response.json();
        if (value.runtime_id === runtimeId) host = { pid: value.pid, running: true, started_at: value.started_at, endpoint: `${endpoint.origin}`, products: value.products };
      }
    } catch { /* the process/connection summary above remains authoritative */ }
  }
  const logs = join(stateRoot, "logs");
  const logBytes = existsSync(logs) ? directoryBytes(logs) : 0;
  let recentError = null;
  try { recentError = JSON.parse(readFileSync(join(stateRoot, "probe-failure.json"), "utf8"))?.code ?? null; } catch { recentError = null; }
  return {
    schema: "algorover-runtime-doctor-v1",
    product,
    bootstrap_version: BOOTSTRAP_PRODUCT_VERSION,
    channel: channel === null ? null : { name: channel.channel, channel_id: typeof channel.channel_id === "string" ? channel.channel_id : null },
    runtime: active === null ? { runtime_id: null, error: runtimeError } : {
      runtime_id: runtimeId,
      release_version: active.manifest.payload.release_version,
      registry_digest: active.manifest.payload.operation_registry_digest,
      python: { implementation: active.manifest.payload.python.implementation, version: active.manifest.payload.python.version, abi: active.manifest.payload.python.abi },
      tree_verified: true,
    },
    host,
    connections: profiles,
    services: readServicesRecord(dirname(stateRoot))?.mode ?? null,
    legacy_trading_state: legacyTradingStatePresent(liveStateRoot),
    lifecycle: readLifecycleState(stateRoot),
    recent_error_code: recentError,
    logs: { directory: "runtime/logs", bytes: logBytes, maximum_file_bytes: 10 * 1024 * 1024, retained_files: 3 },
  };
}

export async function uninstallRuntime({ stateRoot, pluginStateRoot, liveStateRoot, product, environmentName = "production" }) {
  const home = dirname(stateRoot);
  if (legacyTradingStatePresent(liveStateRoot))
    fail("legacy_trading_state_present", "Upgrade once so the old trading tasks are handed over before uninstalling");
  const trading = await tradingdCommand(home, ["--status"]);
  if (trading?.work_open) fail("trading_work_open", "Stop the running strategies before uninstalling");
  const executables = installedPythons(stateRoot);
  if (trading?.running) {
    const drained = await tradingdCommand(home, ["--drain"], 180_000);
    if (drained?.result === "failed") fail("trading_service_drain_timeout", "The trading service did not drain");
  }
  let running = false;
  let runtimeId = null;
  const registered = registeredConnection(pluginStateRoot, product);
  if (registered !== null) {
    runtimeId = registered.runtime_id;
    running = await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), runtimeId);
  }
  if (running && !(await stopHost(pluginStateRoot, runtimeId, product))) fail("host_stop_failed", "verified Runtime Host must stop before uninstall");
  if (recordedHostAlive(stateRoot)) fail("host_stop_failed", "An unresponsive Host must retire before uninstall");
  // A task finishing on this Runtime (D44) still runs its interpreter.
  if (executables.length && runtimeExecutablesInUse(executables).size) fail("runtime_in_use", "A task still runs on this Runtime; wait for it or cancel it");
  const services = serviceManager(home, product, environmentName);
  for (const kind of services.kinds()) services.unregister(kind);
  for (const path of [launcherPath(home), join(stateRoot, "services.json")]) rmSync(path, { force: true });
  return withInstallLock(stateRoot, async () => {
    for (const name of ["releases", "probes", "logs"]) {
      const path = join(stateRoot, name);
      if (!existsSync(path)) continue;
      if (lstatSync(path).isSymbolicLink()) fail("runtime_path_invalid", "Runtime uninstall target is a symbolic link");
      rmSync(path, { recursive: true, force: true });
    }
    const downloads = join(dirname(stateRoot), "downloads");
    if (existsSync(downloads)) {
      if (lstatSync(downloads).isSymbolicLink()) fail("runtime_path_invalid", "Runtime downloads root is a symbolic link");
      rmSync(downloads, { recursive: true, force: true });
    }
    for (const name of ["current.json", "channel.json", "probe-failure.json", "host.lock"]) rmSync(join(stateRoot, name), { force: true });
    if (existsSync(pluginStateRoot)) {
      if (lstatSync(pluginStateRoot).isSymbolicLink()) fail("runtime_path_invalid", "plugin state root is a symbolic link");
      rmSync(pluginStateRoot, { recursive: true, force: true });
    }
    return { schema: "algorover-bootstrap-result-v1", uninstalled: true, preserved: [liveStateRoot] };
  });
}

function installedPythons(stateRoot) {
  const releases = join(stateRoot, "releases");
  if (!existsSync(releases)) return [];
  return readdirSync(releases).filter((name) => RELEASE_DIRECTORY.test(name) || LEGACY_RELEASE_DIRECTORY.test(name)).flatMap((name) => {
    try {
      const manifest = validateManifest(JSON.parse(readFileSync(join(releases, name, "RUNTIME.json"), "utf8")), { enforcePlatform: false });
      return [safeDestination(join(releases, name), manifest.payload.python.executable)];
    } catch { return []; }
  });
}

export async function disableRuntime({ stateRoot, pluginStateRoot, liveStateRoot, product, environmentName = "production", checkOnly = false }) {
  const home = dirname(stateRoot);
  if (legacyTradingStatePresent(liveStateRoot))
    fail("legacy_trading_state_present", "Upgrade once so the old trading tasks are handed over before moving the Runtime");
  const trading = await tradingdCommand(home, ["--status"]);
  if (trading?.work_open) fail("trading_work_open", "Stop the running strategies and close their positions before moving the Runtime");
  const tasks = installedPythons(stateRoot).flatMap((python) => runtimeProcessesByRole({ python, roles: ["worker"], birthOf: processBirth }));
  if (tasks.length) fail("runtime_in_use", "A background task still runs on this Runtime; wait for it or cancel it");
  // ``--check-only yes``: the same refusals without stopping anything (the plugin asks first).
  if (checkOnly) {
    return { schema: "algorover-bootstrap-result-v1", disable_allowed: true, product,
      installed: existsSync(join(stateRoot, "current.json")), trading_service_running: trading?.running === true };
  }
  if (trading?.running) {
    const drained = await tradingdCommand(home, ["--drain"], 180_000);
    if (drained?.result === "failed") fail("trading_service_drain_timeout", "The trading service did not drain");
  }
  const registered = registeredConnection(pluginStateRoot, product);
  if (registered !== null && await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), registered.runtime_id)
      && !(await stopHost(pluginStateRoot, registered.runtime_id, product))) fail("host_stop_failed", "verified Runtime Host must stop before it is disabled");
  if (recordedHostAlive(stateRoot)) fail("host_stop_failed", "An unresponsive Host must retire before it is disabled");
  const services = serviceManager(home, product, environmentName);
  for (const kind of services.kinds()) services.unregister(kind);
  return { schema: "algorover-bootstrap-result-v1", disabled: true, product, preserved: [stateRoot, liveStateRoot] };
}

// Public, unauthenticated time/ping endpoints: whether this machine may reach each venue
// (a VPS region can be blocked, for example Binance answers 451 in the United States).
const VENUE_PROBES = Object.freeze([
  ["binance", "https://api.binance.com/api/v3/ping", null],
  ["okx", "https://www.okx.com/api/v5/public/time", null],
  ["bybit", "https://api.bybit.com/v5/market/time", null],
  ["bitget", "https://api.bitget.com/api/v2/public/time", null],
  ["gate", "https://api.gateio.ws/api/v4/spot/time", null],
  ["hyperliquid", "https://api.hyperliquid.xyz/info", '{"type":"meta"}'],
]);
const DASHBOARD_PORTS = Object.freeze([ENVIRONMENT_PORTS.production, ENVIRONMENT_PORTS.local]);

function linuxCommand(name, args) {
  const path = [`/usr/bin/${name}`, `/bin/${name}`].find((candidate) => existsSync(candidate));
  if (path === undefined) return null;
  const result = spawnSync(path, args, { encoding: "utf8", timeout: 10_000, windowsHide: true });
  return { status: result.error ? null : result.status, stdout: (result.stdout ?? "").trim(), stderr: (result.stderr ?? "").trim() };
}

function lingerEnabled() {
  const user = process.env.USER ?? process.env.LOGNAME ?? null;
  if (user !== null && /^[A-Za-z0-9._-]{1,64}$/u.test(user) && existsSync(join("/var/lib/systemd/linger", user))) return true;
  const result = linuxCommand("loginctl", ["show-user", String(process.getuid()), "--property=Linger", "--value"]);
  if (result?.status === 0 && ["yes", "no"].includes(result.stdout)) return result.stdout === "yes";
  return null;
}

export function exposedDashboardPorts(tables) {
  const exposed = [];
  for (const [family, text] of tables) {
    for (const line of text.split("\n").slice(1)) {
      const fields = line.trim().split(/\s+/u);
      if (fields.length < 4 || fields[3] !== "0A") continue;
      const [address, portHex] = fields[1].split(":");
      const port = Number.parseInt(portHex, 16);
      if (!DASHBOARD_PORTS.includes(port)) continue;
      const loopback = family === "tcp" ? address.endsWith("7F") : address === "00000000000000000000000001000000";
      if (!loopback) exposed.push({ port, family, address: address === "00000000" || /^0+$/u.test(address) ? "any" : "public" });
    }
  }
  return exposed;
}

async function probeVenue([venue, url, body]) {
  try {
    const response = await fetch(url, { method: body === null ? "GET" : "POST", redirect: "error", signal: AbortSignal.timeout(6_000),
      ...(body === null ? {} : { body, headers: { "Content-Type": "application/json" } }) });
    await response.body?.cancel();
    if (response.ok) return { venue, result: "reachable", status: response.status };
    return { venue, result: [403, 451].includes(response.status) ? "restricted" : "http_error", status: response.status };
  } catch { return { venue, result: "unreachable", status: null }; }
}

export async function hostCheck({ home, product, network = true }) {
  const target = (() => { try { return currentTarget(); } catch { return { os: null, arch: null, osVersion: hostRelease(), glibc: null }; } })();
  const linux = target.os === "linux";
  const linger = { enabled: linux ? lingerEnabled() : null };
  const systemd = linux ? linuxCommand("systemctl", ["--user", "is-system-running"]) : null;
  const time = linux ? linuxCommand("timedatectl", ["show", "--property=NTPSynchronized", "--value"]) : null;
  let disk = null;
  try { const stats = statfsSync(existsSync(home) ? home : homedir()); disk = { free_bytes: stats.bavail * stats.bsize }; } catch { disk = null; }
  let available = null;
  if (linux) {
    try { available = Number(/^MemAvailable:\s+(\d+) kB$/mu.exec(readFileSync("/proc/meminfo", "utf8"))?.[1]) * 1024 || null; } catch { available = null; }
  }
  let exposed = [];
  if (linux) {
    const tables = [];
    for (const family of ["tcp", "tcp6"]) { try { tables.push([family, readFileSync(`/proc/net/${family}`, "utf8")]); } catch { /* family absent */ } }
    exposed = exposedDashboardPorts(tables);
  }
  return {
    schema: "algorover-host-check-v1",
    product,
    platform: { os: target.os, arch: target.arch, glibc: target.glibc, os_version: target.osVersion },
    node: { version: process.versions.node },
    services: { manager: linux ? "systemd" : target.os === "macos" ? "launchd" : target.os === "windows" ? "schtasks" : null,
      available: linux ? systemd !== null && systemd.status !== null && ["running", "degraded"].includes(systemd.stdout) : target.os !== null },
    linger,
    time: { synchronized: time?.status === 0 && ["yes", "no"].includes(time.stdout) ? time.stdout === "yes" : null },
    disk,
    memory: { total_bytes: totalmem(), available_bytes: available },
    exposed_ports: exposed,
    venues: network ? await Promise.all(VENUE_PROBES.map(probeVenue)) : null,
  };
}

function registeredConnection(pluginStateRoot, product) {
  const path = join(pluginStateRoot, "connections", `${product}.json`);
  if (!existsSync(path)) return null;
  const info = lstatSync(path);
  if (!info.isFile() || info.isSymbolicLink() || info.size > 65536) fail("connection_state_invalid", "Registered connection is invalid");
  let connection;
  try { connection = JSON.parse(readFileSync(path, "utf8")); } catch { fail("connection_state_invalid", "Registered connection is unreadable"); }
  if (!validControlConnection(connection)) fail("connection_state_invalid", "Registered connection must be product-bound loopback");
  return connection;
}

function recordedHostAlive(stateRoot) {
  const path = join(stateRoot, "host.lock");
  if (!existsSync(path)) return false;
  try { const owner = JSON.parse(readFileSync(path, "utf8")); return Number.isSafeInteger(owner.pid) && owner.pid > 0 && processExists(owner.pid); }
  catch { fail("host_state_invalid", "Host ownership cannot be verified"); }
}

export function managedTradingRecovery({ home, stateRoot, liveStateRoot, environmentName, services,
  birthOf = processBirth, inventory, environmentOf }) {
  const record = readServicesRecord(home);
  if (record?.product !== "live" || record.environment !== environmentName
      || record.tradingd_environment?.ALGOROVER_HOME !== liveStateRoot)
    fail("runtime_process_identity_unverified", "Trading service scope cannot be verified");
  const pid = services.recoveryPid("tradingd");
  if (pid === null) return [];
  const releases = join(stateRoot, "releases"), runtimes = [];
  // Even after current has been committed, a live supervisor must still be identified from the verified old releases of the same home.
  for (const name of readdirSync(releases).filter(name => RELEASE_DIRECTORY.test(name) || LEGACY_RELEASE_DIRECTORY.test(name))) {
    const root = join(releases, name);
    if (lstatSync(root).isSymbolicLink()) continue;
    const manifest = validateManifest(JSON.parse(readFileSync(join(root, "RUNTIME.json"), "utf8")));
    manifestProduct(manifest);
    runtimes.push({ python: safeDestination(root, manifest.payload.python.executable), runtimeId: manifest.runtime_id });
  }
  return managedTradingProcesses({ pid, runtimes, stateRoot: liveStateRoot, environment: environmentName,
    birthOf, ...(inventory ? { inventory } : {}), ...(environmentOf ? { environmentOf } : {}) });
}

export async function serviceCommand({ action, kind, force, home, stateRoot, pluginStateRoot, liveStateRoot, product, environmentName, marketplaceOrigin,
  services = serviceManager(home, product, environmentName), control = tradingdCommand, recovery = managedTradingRecovery, stopProcesses = stopAuthorizedProcesses }) {
  if (!["status", "start", "restart", "stop"].includes(action) || !["host", "tradingd"].includes(kind)) fail("usage", "service <status|start|restart|stop> --service host|tradingd");
  const status = async () => ({
    mode: readServicesRecord(home)?.mode ?? null,
    // Detached: the launcher restarts the service after a failed exit, nothing starts it after a reboot.
    fallback: readServicesRecord(home)?.fallback ?? null,
    registered: services.registered(kind),
    ...(kind === "tradingd" ? { tradingd: await control(home, ["--status"]) }
      : { host: await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), (await activeRuntime(stateRoot)).manifest.runtime_id) }),
  });
  if (action === "status") return { schema: "algorover-bootstrap-result-v1", service: await status() };
  if (kind === "host") {
    const runtime = await activeRuntime(stateRoot);
    if (action !== "start") {
      const running = await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), runtime.manifest.runtime_id);
      if (running && !(await stopHost(pluginStateRoot, runtime.manifest.runtime_id, product))) fail("host_stop_failed", "the verified Runtime Host did not stop");
    }
    if (action !== "stop") await startHost({ stateRoot, pluginStateRoot, liveStateRoot,
      marketplaceOrigin, environmentName, selectedRuntime: runtime });
    return { schema: "algorover-bootstrap-result-v1", service: await status() };
  }
  if (action !== "start") {
    const drained = await control(home, ["--drain"], 180_000);
    if (drained?.result === "failed" || (drained?.result === "not_running" && services.active("tradingd"))) {
      // An engine that does not answer cannot drain; only an explicit restart or a forced
      // stop ends it, by its command line (11 section 1.3).
      if (action === "stop" && !force) fail("trading_service_drain_timeout", "The trading service did not drain; use --force yes to stop it");
      let processes;
      if (drained?.result === "failed") {
        // The existing recovery from a failed drain keeps its cross-platform behavior; the new branch only handles the control channel wrongly reporting not_running.
        const runtime = await activeRuntime(stateRoot);
        const python = safeDestination(runtime.root, runtime.manifest.payload.python.executable);
        processes = runtimeProcessesByRole({ python, roles: ["tradingd", "engine"], birthOf: processBirth });
      } else {
        processes = recovery({ home, stateRoot, liveStateRoot, environmentName, services });
      }
      // A detached restart loop would start the supervisor again right after it is ended.
      services.stopKeeper("tradingd");
      await stopProcesses(processes, { birthOf: processBirth });
    }
  }
  if (action !== "stop") {
    const runtime = await activeRuntime(stateRoot);
    const liveDashboardPort = Number(process.env.ALGOROVER_LIVE_DASHBOARD_PORT ?? ENVIRONMENT_PORTS.production);
    const hostArgs = hostArguments({ root: runtime.root, manifest: runtime.manifest, stateRoot, pluginStateRoot, liveStateRoot,
      marketplaceOrigin, environmentName, hostPort: DEFAULT_HOST_PORT, liveDashboardPort });
    refreshServices({ home, runtime, product, environmentName, marketplaceOrigin, liveStateRoot, hostArgs, mode: readServicesRecord(home)?.mode ?? null });
    rotateHostLog(join(stateRoot, "logs", "tradingd.log"));
    services.ensureRunning("tradingd");
    refreshServices({ home, runtime, product, environmentName, marketplaceOrigin, liveStateRoot, hostArgs, mode: services.mode, fallback: services.fallback });
    await waitForTradingService(home);
  }
  return { schema: "algorover-bootstrap-result-v1", service: await status() };
}

function parseOptions(arguments_) {
  const options = new Map();
  for (let index = 0; index < arguments_.length; index += 1) {
    const key = arguments_[index];
    if (!key.startsWith("--") || index + 1 >= arguments_.length) fail("usage", "bootstrap options use --name value");
    const name = key.slice(2);
    const values = options.get(name) ?? [];
    values.push(arguments_[index + 1]);
    options.set(name, values);
    index += 1;
  }
  return options;
}

function option(options, name, fallback = undefined) {
  const values = options.get(name);
  if (!values) return fallback;
  if (values.length !== 1) fail("usage", `--${name} may be provided once`);
  return values[0];
}

function optionMany(options, name) { return options.get(name) ?? []; }

function absoluteOption(options, name, fallback) {
  const value = option(options, name, fallback);
  if (!isAbsolute(value)) fail("usage", `--${name} must be absolute`);
  return resolve(value);
}

const LIFECYCLE_COMMANDS = ["ensure-start", "start", "update", "repair", "status", "stop", "restart", "service", "uninstall", "disable", "gc", "doctor", "host-check"];
const SERVICE_ACTIONS = ["status", "start", "restart", "stop"];

function commandOptions(arguments_) {
  if (arguments_[0] !== "service") return parseOptions(arguments_.slice(1));
  if (!SERVICE_ACTIONS.includes(arguments_[1])) fail("usage", "service <status|start|restart|stop> --service host|tradingd");
  return parseOptions(arguments_.slice(2));
}

export async function cli(arguments_, { hostStartTimeoutMs = HOST_START_TIMEOUT_MS } = {}) {
  const command = arguments_[0];
  // Reject unknown commands before any lock or state directory is created.
  if (!LIFECYCLE_COMMANDS.includes(command)) fail("usage", "Unknown Runtime lifecycle command");
  const options = commandOptions(arguments_);
  const product = option(options, "product", null);
  if (product !== "live") fail("usage", "bootstrap requires --product live");
  const home = absoluteOption(options, "runtime-home", join(homedir(), `.algorover-runtime-${product}-production`));
  const environmentName = option(options, "environment", "production");
  validateEnvironmentIsolation({ environmentName, marketplaceOrigin: option(options, "marketplace-origin", environmentName === "local" ? LOCAL_MARKETPLACE_ORIGIN : PRODUCTION_MARKETPLACE_ORIGIN), runtimeHome: home, liveStateRoot: absoluteOption(options, "live-state-root", join(homedir(), ".algorover")), liveDashboardPort: Number(process.env.ALGOROVER_LIVE_DASHBOARD_PORT ?? ENVIRONMENT_PORTS.production) });
  if (["status", "doctor", "host-check"].includes(command) || (command === "service" && arguments_[1] === "status")) return cliUnlocked(arguments_, hostStartTimeoutMs);
  return withLifecycleLock(join(home, "runtime"), () => cliUnlocked(arguments_, hostStartTimeoutMs));
}

async function cliUnlocked(arguments_, hostStartTimeoutMs = HOST_START_TIMEOUT_MS) {
  const command = arguments_[0];
  if (!LIFECYCLE_COMMANDS.includes(command)) fail("usage", "Unknown Runtime lifecycle command");
  const options = commandOptions(arguments_);
  const product = option(options, "product", null);
  if (product !== "live") fail("usage", "bootstrap requires --product live");
  const environmentName = option(options, "environment", "production");
  const marketplaceOrigin = option(options, "marketplace-origin", environmentName === "local" ? LOCAL_MARKETPLACE_ORIGIN : PRODUCTION_MARKETPLACE_ORIGIN);
  if (!["local", "production"].includes(environmentName)) fail("usage", "--environment must be local or production");
  const home = absoluteOption(options, "runtime-home", join(homedir(), `.algorover-runtime-${product}-production`));
  const stateRoot = join(home, "runtime");
  const pluginStateRoot = join(home, "plugins");
  const liveStateRoot = absoluteOption(options, "live-state-root", join(homedir(), ".algorover"));
  if (command === "service") {
    const force = option(options, "force", "no");
    if (!["yes", "no"].includes(force)) fail("usage", "--force takes yes or no");
    return serviceCommand({ action: arguments_[1], kind: option(options, "service", null), force: force === "yes", home, stateRoot, pluginStateRoot,
      liveStateRoot, product, environmentName, marketplaceOrigin });
  }
  if (command === "doctor") {
    const value = await doctor({ stateRoot, pluginStateRoot, liveStateRoot, product });
    const output = option(options, "output", null);
    if (output !== null) atomicJson(absoluteOption(options, "output"), value);
    return { ...value, diagnostic_output: output === null ? null : absoluteOption(options, "output") };
  }
  if (command === "gc") {
    const force = option(options, "force", "no");
    if (!["yes", "no"].includes(force)) fail("usage", "--force takes yes or no");
    return { schema: "algorover-bootstrap-result-v1", gc: await garbageCollect({ stateRoot, pluginStateRoot, maximumReleases: Number(option(options, "maximum-releases", "1")), maximumBytes: Number(option(options, "maximum-bytes", String(5 * 1024 ** 3))), force: force === "yes" }) };
  }
  if (command === "uninstall") {
    return uninstallRuntime({ stateRoot, pluginStateRoot, liveStateRoot, product, environmentName });
  }
  if (command === "disable") {
    const checkOnly = option(options, "check-only", "no");
    if (!["yes", "no"].includes(checkOnly)) fail("usage", "--check-only takes yes or no");
    return disableRuntime({ stateRoot, pluginStateRoot, liveStateRoot, product, environmentName, checkOnly: checkOnly === "yes" });
  }
  if (command === "host-check") {
    const network = option(options, "network", "yes");
    if (!["yes", "no"].includes(network)) fail("usage", "--network takes yes or no");
    return hostCheck({ home, product, network: network === "yes" });
  }
  if (["status", "stop"].includes(command)) {
    const registered = registeredConnection(pluginStateRoot, product);
    const runtimeId = registered?.runtime_id ?? null;
    const running = runtimeId !== null && await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), runtimeId);
    const stopped = command === "stop" && running ? await stopHost(pluginStateRoot, runtimeId, product) : false;
    if (command === "stop" && ((running && !stopped) || recordedHostAlive(stateRoot))) fail("host_stop_failed", "Host retirement is not verified");
    return { schema: "algorover-bootstrap-result-v1", runtime_id: runtimeId, running: command === "stop" ? false : running, stopped,
      lifecycle: readLifecycleState(stateRoot), plugin_state_root: pluginStateRoot };
  }
  if (["restart", "start"].includes(command)) {
    const pending = readLifecycleState(stateRoot);
    const incomplete = pending?.cutover_started && pending.phase !== "ready";
    if (incomplete) fail("runtime_repair_required", "Continue the bound upgrade before starting a Runtime");
    const active = incomplete && pending.target_runtime_id ? await runtimeById(stateRoot, pending.target_runtime_id) : await activeRuntime(stateRoot);
    if (manifestProduct(active.manifest) !== product) fail("runtime_product_incompatible", "installed Runtime belongs to another product");
    const running = await probeConnection(join(pluginStateRoot, "connections", `${product}.json`), active.manifest.runtime_id);
    const shouldStop = command === "restart" && running;
    const stopped = shouldStop ? await stopHost(pluginStateRoot, active.manifest.runtime_id, product) : false;
    if (shouldStop && !stopped) fail("host_stop_failed", "the verified Runtime Host did not stop");
    const started = await startHost({ stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, hostPort: Number(option(options, "host-port", String(DEFAULT_HOST_PORT))) });
    return { schema: "algorover-bootstrap-result-v1", runtime_id: started.runtimeId, running: true, stopped, host: started, plugin_state_root: pluginStateRoot };
  }
  if (["ensure-start", "update", "repair"].includes(command)) {
    const channelUrl = option(options, "channel-url", null);
    const expectedProductVersion = option(options, "expected-product-version", option(options, "plugin-version", "").split("+", 1)[0] || null);
    const expectedRuntimeIds = optionMany(options, "expected-runtime-id");
    const switchAction = option(options, "switch-action", null);
    const choice = switchAction === null ? null : { action: switchAction,
      operation_id: option(options, "operation-id"), snapshot_digest: option(options, "snapshot-digest") };
    if (choice && (!["defer", "stop_and_continue"].includes(choice.action) || !/^[0-9a-f-]{36}$/.test(choice.operation_id)
        || !isDigest(choice.snapshot_digest))) fail("usage", "Invalid Runtime switch selection");

    if ((expectedProductVersion !== null && !isSemver(expectedProductVersion)) || expectedRuntimeIds.some((id) => !isDigest(id))) fail("usage", "plugin Runtime binding is invalid");
    if (channelUrl === null) fail("usage", `${command} requires --channel-url`);
    ensureWindowsLongPaths();
    let active = null;
    try { active = await activeRuntime(stateRoot); } catch { /* missing or damaged install needs preparation */ }
    if (active !== null && manifestProduct(active.manifest) !== product) fail("runtime_product_incompatible", "installed Runtime belongs to another product");
    const pending = readLifecycleState(stateRoot);
    if (pending && expectedProductVersion !== null && compareSemver(pending.target_version, expectedProductVersion) > 0) {
      // This plugin still matches the active Runtime, so start it while another release is
      // only prepared. A different bound release replaces that transaction, including when
      // its version number is lower.
      const preparationOnly = !pending.cutover_started && ["prepare", "inspect"].includes(pending.interrupted_phase ?? pending.phase);
      if (command === "ensure-start" && preparationOnly && active !== null && expectedRuntimeIds.includes(active.manifest.runtime_id)) {
        const host = await startHost({ stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, selectedRuntime: active });
        return { schema: "algorover-bootstrap-result-v1", runtime_id: active.manifest.runtime_id, reused: true, offline: true, host, lifecycle: pending };
      }
    }
    const ordinaryStart = command !== "repair" && !pending?.cutover_started;
    const currentHost = active === null ? null : await switchHostIdentity(pluginStateRoot, product);
    if (active !== null && choice?.action !== "defer" && active.manifest.payload.release_version === expectedProductVersion
        && (currentHost === null || currentHost.runtime_id === active.manifest.runtime_id)
        && expectedRuntimeIds.includes(active.manifest.runtime_id)
        && (ordinaryStart || (command !== "repair" && pending?.phase === "ready"))) {
      let host = null;
      try {
        host = await startHost({ stateRoot, pluginStateRoot, liveStateRoot, marketplaceOrigin, environmentName, selectedRuntime: active, startTimeoutMs: hostStartTimeoutMs });
      } catch (error) {
        // The Host did not start and the full hash found a damaged file: install the bound
        // release again below, as a start that found a missing file does.
        if (!["runtime_file_missing", "runtime_file_digest_mismatch"].includes(error?.code)) throw error;
      }
      if (host !== null) {
        if (pending && pending.target_version === expectedProductVersion && pending.target_ids.includes(active.manifest.runtime_id)
            && (!pending.target_runtime_id || pending.target_runtime_id === active.manifest.runtime_id) && pending.phase !== "ready") {
          writeLifecycleState(join(stateRoot, "lifecycle.json"), { ...pending, phase: "ready", last_error: null, updated_at: new Date().toISOString() });
        }
        return { schema: "algorover-bootstrap-result-v1", runtime_id: active.manifest.runtime_id, reused: true, offline: true, host };
      }
    }
    if (expectedProductVersion !== null && expectedRuntimeIds.length > 0) {
      return forwardUpgrade({ home, stateRoot, pluginStateRoot, liveStateRoot, product, environmentName, marketplaceOrigin,
        channelUrl, version: expectedProductVersion, runtimeIds: expectedRuntimeIds, repair: command === "repair", hostPort: Number(option(options, "host-port", String(DEFAULT_HOST_PORT))), choice });
    }
    fail("runtime_binding_missing", "Use the plugin's bundled lifecycle entry with its exact version and Runtime ID");
  }
  fail("runtime_entry_retired", "Use the fixed-release plugin lifecycle entry");
}

function fail(code, message) { throw new BootstrapError(code, message); }

export function formatBootstrapError(error) {
  const code = /^[a-z][a-z0-9_]{0,100}$/.test(error?.code) ? error.code : "bootstrap_internal_failure";
  const lines = [`AlgoRover bootstrap: ${code}`];
  if (code === "windows_long_paths_denied") {
    lines.push("AlgoRover bootstrap: approve the administrator prompt to set LongPathsEnabled=1");
  }
  if (code === "windows_long_paths_blocked") {
    lines.push("AlgoRover bootstrap: reg.exe could not be started from this process (security software or the assistant's sandbox)",
      `AlgoRover bootstrap: the user runs once in an administrator terminal: ${WINDOWS_LONG_PATHS_MANUAL_COMMAND}`,
      "AlgoRover bootstrap: then start AlgoRover again; do not retry before that");
  }
  if (code === "runtime_identity_invalid" && error instanceof BootstrapError && Array.isArray(error.details?.paths)) {
    for (const path of error.details.paths) lines.push(`AlgoRover bootstrap path: ${path}`);
    lines.push("AlgoRover bootstrap: rerun gc with --force yes to delete these releases");
  }
  if (["channel_unavailable", "download_timeout"].includes(code) && error instanceof BootstrapError && error.details !== null) {
    const { cause, step, system_proxy } = error.details;
    lines.push(`AlgoRover bootstrap detail: cause=${cause} step=${step} system_proxy=${system_proxy ?? "unknown"}`);
  }
  if (code === "runtime_path_too_long" && error instanceof BootstrapError && error.details !== null) {
    const { length, limit, required_reduction, runtime_id, directory, path } = error.details;
    lines.push(`AlgoRover bootstrap path budget: ${JSON.stringify({ length, limit, required_reduction })}`,
      `AlgoRover bootstrap Runtime ID: ${runtime_id}`,
      `AlgoRover bootstrap directory: ${directory}`,
      `AlgoRover bootstrap file: ${path}`);
  }
  return `${lines.join("\n")}\n`;
}

const invokedPath = process.argv[1] ? realpathSync(resolve(process.argv[1])) : null;
if (invokedPath === realpathSync(fileURLToPath(import.meta.url))) {
  const startedAt = Date.now();
  cli(process.argv.slice(2)).then(
    (result) => process.stdout.write(`${canonical({ ...result, duration_ms: Date.now() - startedAt })}\n`),
    (error) => {
      for (const line of formatBootstrapError(error).split("\n")) {
        if (line !== "") bootstrapNote(line);
      }
      process.exitCode = 1;
    },
  );
}
