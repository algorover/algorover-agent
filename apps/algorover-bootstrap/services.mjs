// User-level services: launcher, service definitions and the service manager
// (docs/architecture/design/11 section 1; decisions D40, D41).
//
// The service definitions point at a fixed launcher under the Runtime home. The
// launcher carries the current Runtime's Python, arguments and environment and is
// rewritten atomically whenever they change, so an upgrade never rewrites a service
// definition. The launcher is also the only place that defines the environment of the
// Host, the trading service and bootstrap's own trading service commands: the trading
// socket lives under XDG_RUNTIME_DIR/TMPDIR, so all of them must agree.
import { spawn, spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { chmodSync, closeSync, constants, existsSync, lstatSync, mkdirSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { launcherKeepers } from "./processes.mjs";

export const SERVICES_SCHEMA = "algorover-services-v1";
const MANAGED_MODES = { darwin: "launchd", linux: "systemd", win32: "schtasks" };
// Environment the services keep from the installing session; everything else is dropped.
// The Host passes these on when it runs bootstrap, which rewrites the launcher from them.
const CAPTURED = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "ALGOROVER_PROXY_URL", "ALGOROVER_PROXY_MODE",
  "XDG_RUNTIME_DIR", "TMPDIR", "LANG", "LC_ALL", "ALGOROVER_LIVE_DASHBOARD_PORT",
  "ALGOROVER_SERVICE_MODE", "ALGOROVER_RUNTIME_PLACEMENT"];
// Remote mode (Runtime on the user's VPS, plugin on their computer): the Host reports it so
// the Dashboard can say where it runs. Only "remote" is kept; local launchers stay unchanged,
// so the name is never part of their unset line either.
const PLACEMENT = "ALGOROVER_RUNTIME_PLACEMENT";
const PLACEMENTS = ["local", "remote"];
const LAUNCHD_PREFIX = "ai.algorover.";
// Detached restart loop of the POSIX launcher: wait 2 s after a failed exit, doubling up to
// 60 s; a run that lasted 60 s starts over at 2 s. (The Windows launcher always waits 60 s.)
const KEEP_FIRST_DELAY_SECONDS = 2;
const KEEP_MAX_DELAY_SECONDS = 60;
const KEEP_STABLE_SECONDS = 60;

function failure(code) { return Object.assign(new Error(code), { code }); }

export function serviceNames(product, environment) {
  const prefix = environment === "local" ? "algorover-local-" : "algorover-";
  return { host: `${prefix}host-${product}`, tradingd: `${prefix}tradingd` };
}

export function launcherPath(home, platform = process.platform) {
  return join(home, "bin", platform === "win32" ? "algorover-launch.vbs" : "algorover-launch");
}

export function resolvedPlacement(source, recorded) {
  const stated = Object.entries(source).filter(([key]) => key.toUpperCase() === PLACEMENT).map(([, value]) => value);
  const chosen = stated.find((value) => PLACEMENTS.includes(value)) ?? recorded;
  return chosen === "remote" ? "remote" : "local";
}

export function capturedEnvironment(source = process.env, placement = undefined) {
  if (placement !== undefined) {
    source = { ...Object.fromEntries(Object.entries(source).filter(([key]) => key.toUpperCase() !== PLACEMENT)), [PLACEMENT]: placement };
  }
  const result = {};
  for (const [key, value] of Object.entries(source)) {
    const name = key.toUpperCase();
    if (CAPTURED.includes(name) && typeof value === "string" && value && !/[\0\r\n]/u.test(value)) result[name] = value;
  }
  if (result[PLACEMENT] !== undefined && result[PLACEMENT] !== "remote") delete result[PLACEMENT];
  // NO_PROXY is only a fallback for an explicit proxy: Dashboard is on 127.0.0.1, so a
  // proxy variable with no loopback bypass would make it unreachable. Other bypass
  // entries stay. The operating system's own exception list is merged when the Host
  // and the trading service adopt the system proxy.
  if (explicitProxyConfigured(result)) ensureLoopbackBypass(result);
  return result;
}

const EXPLICIT_PROXY = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "ALGOROVER_PROXY_URL"];

function explicitProxyConfigured(environment) {
  return Object.entries(environment).some(([key, value]) => EXPLICIT_PROXY.includes(key.toUpperCase()) && value);
}

function ensureLoopbackBypass(environment) {
  const names = Object.keys(environment).filter((key) => key.toUpperCase() === "NO_PROXY");
  if (names.length === 0) {
    environment.NO_PROXY = "127.0.0.1";
    return;
  }
  for (const name of names) {
    const tokens = String(environment[name] ?? "").split(",").map((item) => item.trim()).filter(Boolean);
    if (!tokens.some((item) => item.toLowerCase() === "127.0.0.1")) environment[name] = ["127.0.0.1", ...tokens].join(",");
  }
}

const shellQuote = (value) => `'${String(value).replaceAll("'", "'\\''")}'`;
const vbsString = (value) => `"${String(value).replaceAll('"', '""')}"`;
const windowsArgument = (value) => /[\s"]/u.test(value) ? `"${String(value).replaceAll('"', '\\"')}"` : String(value);

export function renderLauncher(spec, platform = process.platform) {
  const base = { PYTHONDONTWRITEBYTECODE: "1", PYTHONNOUSERSITE: "1", PYTHONUTF8: "1", ...spec.environment };
  const tradingd = ["-I", "-B", "-m", "algorover.tradingd", "--environment", spec.tradingd.environment];
  const tradingdEnvironment = { ALGOROVER_HOME: spec.tradingd.stateRoot, ALGOROVER_RUNTIME_ID: spec.runtimeId };
  if (platform === "win32") {
    const command = (args) => vbsString([`"${spec.python}"`, ...args.map(windowsArgument)].join(" "));
    const set = (values) => Object.entries(values).map(([key, value]) => `env(${vbsString(key)}) = ${vbsString(value)}`);
    return [
      `' Generated by AlgoRover bootstrap for Runtime ${spec.runtimeId}; rewritten when the Runtime changes.`,
      "' Runs the Host or the trading service hidden; reruns it after a non-zero exit (D40).",
      "Option Explicit",
      "Dim shell, env, command, code",
      "Set shell = CreateObject(\"WScript.Shell\")",
      "Set env = shell.Environment(\"Process\")",
      ...set(base),
      "If WScript.Arguments.Count < 1 Then WScript.Quit 2",
      "Select Case WScript.Arguments(0)",
      `  Case "host": command = ${command(["-I", "-B", "-m", "algorover_runtime_host.host_main", ...spec.host])}`,
      `  Case "tradingd"`, ...set(tradingdEnvironment).map((line) => `    ${line}`), `    command = ${command(tradingd)}`,
      "  Case Else: WScript.Quit 2",
      "End Select",
      "Do",
      "  code = shell.Run(command, 0, True)",
      "  If code = 0 Then Exit Do",
      "  WScript.Sleep 60000",
      "Loop",
      "WScript.Quit code",
      "",
    ].join("\r\n");
  }
  const exports = (values) => Object.entries(values).map(([key, value]) => `export ${key}=${shellQuote(value)}`);
  const unset = CAPTURED.filter((name) => name !== PLACEMENT && !(name in base));
  return [
    "#!/bin/sh",
    `# Generated by AlgoRover bootstrap for Runtime ${spec.runtimeId}; rewritten when the Runtime changes.`,
    ...(unset.length ? [`unset ${unset.join(" ")}`] : []),
    ...exports(base),
    "command=\"$1\"",
    "[ $# -gt 0 ] && shift",
    "case \"$command\" in",
    `  host) exec ${[spec.python, "-I", "-B", "-m", "algorover_runtime_host.host_main", ...spec.host].map(shellQuote).join(" ")} "$@" ;;`,
    `  tradingd) ${exports(tradingdEnvironment).join("; ")}; exec ${[spec.python, ...tradingd].map(shellQuote).join(" ")} "$@" ;;`,
    // Detached mode only (no service manager): rerun the service after a failed exit, as the
    // service manager would. Exit code 0 is a deliberate stop or "already running". Each run
    // reads this file again, so an upgrade is followed; a removed launcher ends the loop.
    "  keep)",
    "    case \"$1\" in host|tradingd) ;; *) exit 2 ;; esac",
    // Bootstrap may run with no PATH; the lookup default is not exported to the service.
    "    [ -n \"${PATH:-}\" ] || PATH=/usr/bin:/bin",
    `    delay=${KEEP_FIRST_DELAY_SECONDS}`,
    "    while [ -f \"$0\" ]; do",
    "      started=$(date +%s)",
    "      /bin/sh \"$0\" \"$1\" && exit 0",
    `      [ $(( $(date +%s) - started )) -ge ${KEEP_STABLE_SECONDS} ] && delay=${KEEP_FIRST_DELAY_SECONDS}`,
    "      sleep \"$delay\"",
    `      delay=$(( delay * 2 )); [ "$delay" -gt ${KEEP_MAX_DELAY_SECONDS} ] && delay=${KEEP_MAX_DELAY_SECONDS}`,
    "    done ;;",
    "  *) echo 'usage: algorover-launch host|tradingd' >&2; exit 2 ;;",
    "esac",
    "",
  ].join("\n");
}

function atomicWrite(path, content, mode) {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  if (existsSync(path) && lstatSync(path).isSymbolicLink()) throw failure("service_state_invalid");
  const temporary = join(dirname(path), `.${randomUUID()}.tmp`);
  try {
    writeFileSync(temporary, content, { flag: "wx", mode });
    if (process.platform !== "win32") chmodSync(temporary, mode);
    renameSync(temporary, path);
  } finally { rmSync(temporary, { force: true }); }
}

function currentContent(path, encoding) {
  try { return lstatSync(path).isFile() ? readFileSync(path, encoding) : null; } catch { return null; }
}

export function writeLauncher(home, spec, platform = process.platform) {
  const path = launcherPath(home, platform);
  const content = renderLauncher(spec, platform);
  // wscript reads UTF-16LE with a byte order mark, so user paths may be non-ASCII.
  const bytes = platform === "win32" ? Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(content, "utf16le")]) : Buffer.from(content, "utf8");
  const current = currentContent(path, null);
  if (current !== null && Buffer.compare(current, bytes) === 0) return false;
  atomicWrite(path, bytes, 0o700);
  return true;
}

const xml = (value) => String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");

function sameLauncher(installed, expected, platform) {
  if (platform === "win32") return installed.replaceAll("/", "\\").toLowerCase() === expected.replaceAll("/", "\\").toLowerCase();
  return installed === expected;
}

export function launcherFromTaskXml(xmlText) {
  const text = String(xmlText).replaceAll("\u0000", "").replace(/^\uFEFF/u, "");
  const match = text.match(/<Arguments>([^<]*)<\/Arguments>/u);
  if (!match) return null;
  const decoded = match[1].replaceAll("&quot;", "\"").replaceAll("&amp;", "&").replaceAll("&lt;", "<").replaceAll("&gt;", ">");
  return decoded.match(/"([^"]+)"/u)?.[1] ?? null;
}

function launcherFromDefinition(platform, content) {
  if (platform === "darwin") {
    const array = content.match(/<key>ProgramArguments<\/key>\s*<array>([\s\S]*?)<\/array>/u);
    if (!array) return null;
    const strings = [...array[1].matchAll(/<string>([^<]*)<\/string>/gu)].map((item) => item[1]);
    return strings[1] ?? null;
  }
  if (platform === "linux") {
    const match = content.match(/^ExecStart=\/bin\/sh (?:"((?:\\.|[^"])*)"|(\S+)) /mu);
    if (!match) return null;
    return (match[1] ?? match[2]).replaceAll("\\\\", "\\").replaceAll('\\"', '"');
  }
  return null;
}
const systemdQuote = (value) => `"${String(value).replaceAll("\\", "\\\\").replaceAll('"', '\\"').replaceAll("%", "%%").replaceAll("$", "$$$$")}"`;

export function renderDefinition({ platform, home, name, kind, product, environment, launcher, user = null, configHome = homedir() }) {
  const description = `AlgoRover ${kind === "host" ? `${product} Host` : "trading service"} (${environment})`;
  const log = join(home, "runtime", "logs", `${kind}.log`);
  if (platform === "darwin") {
    const argumentsXml = ["/bin/sh", launcher, kind].map((item) => `    <string>${xml(item)}</string>`).join("\n");
    return { path: join(configHome, "Library", "LaunchAgents", `${LAUNCHD_PREFIX}${name}.plist`), encoding: "utf8", content: [
      '<?xml version="1.0" encoding="UTF-8"?>',
      '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
      '<plist version="1.0">', "<dict>",
      `  <key>Label</key><string>${xml(LAUNCHD_PREFIX + name)}</string>`,
      "  <key>ProgramArguments</key>", "  <array>", argumentsXml, "  </array>",
      "  <key>RunAtLoad</key><true/>",
      "  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>",
      "  <key>ProcessType</key><string>Interactive</string>",
      // Engines must survive a supervisor exit or crash (07 section 2).
      ...(kind === "tradingd" ? ["  <key>AbandonProcessGroup</key><true/>"] : []),
      `  <key>StandardOutPath</key><string>${xml(log)}</string>`,
      `  <key>StandardErrorPath</key><string>${xml(log)}</string>`,
      "</dict>", "</plist>", "",
    ].join("\n") };
  }
  if (platform === "linux") {
    return { path: join(configHome, ".config", "systemd", "user", `${name}.service`), encoding: "utf8", content: [
      "[Unit]", `Description=${description}`, "",
      "[Service]", "Type=simple",
      `ExecStart=/bin/sh ${systemdQuote(launcher)} ${kind}`,
      `StandardOutput=append:${log}`, "StandardError=inherit",
      "Restart=on-failure", "RestartSec=2",
      // KillMode=process keeps the engines; an explicit stop drains them first (11 section 1.1).
      ...(kind === "tradingd" ? ["KillMode=process", `ExecStop=/bin/sh ${systemdQuote(launcher)} tradingd --drain`, "TimeoutStopSec=180"] : []),
      "", "[Install]", "WantedBy=default.target", "",
    ].join("\n") };
  }
  if (platform === "win32") {
    const wscript = join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "wscript.exe");
    return { path: join(home, "runtime", "services", `${name}.xml`), encoding: "utf16le", content: [
      '<?xml version="1.0" encoding="UTF-16"?>',
      '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">',
      `  <RegistrationInfo><Description>${xml(description)}</Description></RegistrationInfo>`,
      `  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>${xml(user)}</UserId></LogonTrigger></Triggers>`,
      `  <Principals><Principal id="Author"><UserId>${xml(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>`,
      "  <Settings>",
      "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>",
      "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
      "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>",
      "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>",
      "    <Hidden>true</Hidden>",
      "    <StartWhenAvailable>true</StartWhenAvailable>",
      "    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>",
      "  </Settings>",
      `  <Actions Context="Author"><Exec><Command>${xml(wscript)}</Command><Arguments>${xml(`//B //Nologo "${launcher}" ${kind}`)}</Arguments></Exec></Actions>`,
      "</Task>", "",
    ].join("\r\n") };
  }
  throw failure("platform_unsupported");
}

function systemCommand(command) {
  if (command === "launchctl") return "/bin/launchctl";
  if (command === "systemctl") return ["/usr/bin/systemctl", "/bin/systemctl"].find((path) => existsSync(path)) ?? "/usr/bin/systemctl";
  if (command === "schtasks") return join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "schtasks.exe");
  throw failure("service_command_invalid");
}

function defaultRun(command, args) {
  const result = spawnSync(systemCommand(command), args, { encoding: "utf8", timeout: 60_000, windowsHide: true });
  return { status: result.error ? null : result.status, stdout: result.stdout ?? "", stderr: result.stderr ?? "" };
}

export class ServiceManager {
  constructor({ home, product, environment, platform = process.platform, run = defaultRun, configHome = homedir(),
    uid = typeof process.getuid === "function" ? process.getuid() : null,
    user = process.env.USERDOMAIN && process.env.USERNAME ? `${process.env.USERDOMAIN}\\${process.env.USERNAME}` : process.env.USERNAME ?? null,
    spawnDetached = defaultSpawnDetached, managed = process.env.ALGOROVER_SERVICE_MODE !== "detached",
    keepers = launcherKeepers, signal = (pid) => process.kill(pid, "SIGTERM") }) {
    // ALGOROVER_SERVICE_MODE=detached: never touch the service manager (tests, managed desktops).
    Object.assign(this, { home, product, environment, platform, run, configHome, uid, user, spawnDetached, managed, keepers, signal });
    this.names = serviceNames(product, environment);
    this.launcher = launcherPath(home, platform);
    this.mode = null;
    // Why the last ``ensureRunning`` started detached, or null when the manager runs the service.
    this.fallback = null;
    this.#failed = null;
  }

  #failed;

  kinds() { return ["host", "tradingd"]; }

  #definition(kind) {
    return renderDefinition({ platform: this.platform, home: this.home, name: this.names[kind], kind, product: this.product,
      environment: this.environment, launcher: this.launcher, user: this.user, configHome: this.configHome });
  }

  #label(kind) { return `gui/${this.uid}/${LAUNCHD_PREFIX}${this.names[kind]}`; }
  #task(kind) { return `AlgoRover\\${this.names[kind]}`; }
  #ok(command, args) { return this.run(command, args).status === 0; }
  #must(command, args) {
    const result = this.run(command, args);
    if (result.status === 0) return true;
    const detail = String(result.stderr || result.stdout || "").split("\n").map((line) => line.trim()).find(Boolean) ?? "";
    this.#failed = { command: [command, ...args].join(" ").slice(0, 300), status: result.status, detail: detail.slice(0, 300) };
    return false;
  }

  registered(kind) {
    if (!this.managed) return false;
    if (this.platform === "darwin") return this.#ok("launchctl", ["print", this.#label(kind)]);
    if (this.platform === "linux") return this.#ok("systemctl", ["--user", "is-enabled", "--quiet", `${this.names[kind]}.service`]);
    return this.#ok("schtasks", ["/Query", "/TN", this.#task(kind)]);
  }

  active(kind) {
    if (!this.managed) return false;
    if (this.platform === "darwin") return /\bstate = running\b/u.test(this.run("launchctl", ["print", this.#label(kind)]).stdout);
    if (this.platform === "linux") return this.#ok("systemctl", ["--user", "is-active", "--quiet", `${this.names[kind]}.service`]);
    return /"Running"/u.test(this.run("schtasks", ["/Query", "/TN", this.#task(kind), "/FO", "CSV", "/NH"]).stdout);
  }

  #registeredLauncher(kind) {
    if (this.platform === "win32") {
      const result = this.run("schtasks", ["/Query", "/TN", this.#task(kind), "/XML"]);
      return result.status === 0 ? launcherFromTaskXml(result.stdout) : null;
    }
    const definition = this.#definition(kind);
    const bytes = currentContent(definition.path, null);
    if (bytes === null) return null;
    const content = definition.encoding === "utf16le" ? bytes.subarray(bytes[0] === 0xff && bytes[1] === 0xfe ? 2 : 0).toString("utf16le") : bytes.toString("utf8");
    return launcherFromDefinition(this.platform, content);
  }

  recoveryPid(kind) {
    if (!this.managed || this.platform !== "darwin") throw failure("runtime_process_identity_unverified");
    const result = this.run("launchctl", ["print", this.#label(kind)]);
    if (result.status !== 0 || !/\bstate = running\b/u.test(result.stdout)) return null;
    const arguments_ = /\n\s*arguments = \{\n([\s\S]*?)\n\s*\}/u.exec(result.stdout)?.[1]
      .split("\n").map(line => line.trim()).filter(Boolean);
    const pid = Number(/\n\s*pid = (\d+)\s*\n/u.exec(result.stdout)?.[1]);
    if (JSON.stringify(arguments_) !== JSON.stringify(["/bin/sh", this.launcher, kind])
        || !Number.isSafeInteger(pid) || pid <= 0) throw failure("runtime_process_identity_unverified");
    return pid;
  }

  register(kind, { reloadLoaded = kind !== "tradingd" } = {}) {
    const definition = this.#definition(kind);
    const bytes = definition.encoding === "utf16le"
      ? Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(definition.content, "utf16le")]) : Buffer.from(definition.content, "utf8");
    const current = currentContent(definition.path, null);
    const changed = current === null || Buffer.compare(current, bytes) !== 0;
    const loaded = this.registered(kind);
    const installed = loaded ? this.#registeredLauncher(kind) : null;
    const launcherMoved = installed !== null && !sameLauncher(installed, this.launcher, this.platform);
    if (launcherMoved) {
      this.stop(kind);
      this.unregister(kind);
    } else if (loaded && (!changed || !reloadLoaded)) return true;
    try { atomicWrite(definition.path, bytes, 0o600); } catch {
      this.#failed = { command: null, status: null, detail: "service_definition_write_failed" };
      return false;
    }
    if (this.platform === "darwin") {
      if (loaded) this.run("launchctl", ["bootout", this.#label(kind)]);
      return this.#must("launchctl", ["bootstrap", `gui/${this.uid}`, definition.path]);
    }
    if (this.platform === "linux") {
      return this.#must("systemctl", ["--user", "daemon-reload"]) && this.#must("systemctl", ["--user", "enable", `${this.names[kind]}.service`]);
    }
    return this.#must("schtasks", ["/Create", "/TN", this.#task(kind), "/XML", definition.path, "/F"]);
  }

  start(kind) {
    if (this.platform === "darwin") return this.#must("launchctl", ["kickstart", this.#label(kind)]);
    if (this.platform === "linux") return this.#must("systemctl", ["--user", "start", `${this.names[kind]}.service`]);
    return this.#must("schtasks", ["/Run", "/TN", this.#task(kind)]);
  }

  stopKeeper(kind) {
    if (readServicesRecord(this.home)?.mode !== "detached") return;
    for (const pid of this.keepers({ launcher: this.launcher, kind, platform: this.platform })) {
      try { this.signal(pid); } catch (error) { if (error.code !== "ESRCH") throw failure("runtime_process_stop_failed"); }
    }
  }

  stop(kind) {
    this.stopKeeper(kind);
    if (!this.managed) return;
    if (this.platform === "darwin") this.run("launchctl", ["bootout", this.#label(kind)]);
    else if (this.platform === "linux") this.run("systemctl", ["--user", "stop", `${this.names[kind]}.service`]);
    else this.run("schtasks", ["/End", "/TN", this.#task(kind)]);
  }

  unregister(kind) {
    this.stopKeeper(kind);
    if (!this.managed) return;
    const definition = this.#definition(kind);
    if (this.platform === "darwin") this.run("launchctl", ["bootout", this.#label(kind)]);
    else if (this.platform === "linux") this.run("systemctl", ["--user", "disable", `${this.names[kind]}.service`]);
    else this.run("schtasks", ["/Delete", "/TN", this.#task(kind), "/F"]);
    rmSync(definition.path, { force: true });
    if (this.platform === "linux") this.run("systemctl", ["--user", "daemon-reload"]);
  }

  ensureRunning(kind) {
    if (!(this.platform in MANAGED_MODES)) throw failure("platform_unsupported");
    this.#failed = null;
    if (this.managed && this.register(kind) && this.start(kind)) {
      this.mode = MANAGED_MODES[this.platform];
      this.fallback = null;
      return this.mode;
    }
    this.fallback = this.managed
      ? { reason: "manager_unavailable", service: kind, command: null, status: null, detail: "", ...this.#failed }
      : { reason: "forced", service: kind };
    this.spawnDetached({ platform: this.platform, launcher: this.launcher, kind, log: join(this.home, "runtime", "logs", `${kind}.log`) });
    this.mode = "detached";
    return this.mode;
  }
}

function defaultSpawnDetached({ platform, launcher, kind, log }) {
  mkdirSync(dirname(log), { recursive: true, mode: 0o700 });
  const output = openSync(log, constants.O_WRONLY | constants.O_CREAT | constants.O_APPEND, 0o600);
  try {
    const [command, args] = platform === "win32"
      ? [join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "wscript.exe"), ["//B", "//Nologo", launcher, kind]]
      : ["/bin/sh", [launcher, "keep", kind]];
    const child = spawn(command, args, { detached: true, stdio: ["ignore", output, output], windowsHide: true });
    child.unref();
  } finally { closeSync(output); }
}

export function writeServicesRecord(home, value) {
  atomicWrite(join(home, "runtime", "services.json"), `${JSON.stringify({ schema: SERVICES_SCHEMA, ...value }, null, 2)}\n`, 0o600);
}

export function readServicesRecord(home) {
  const path = join(home, "runtime", "services.json");
  try {
    if (!lstatSync(path).isFile() || lstatSync(path).size > 64 * 1024) return null;
    const value = JSON.parse(readFileSync(path, "utf8"));
    return value?.schema === SERVICES_SCHEMA ? value : null;
  } catch { return null; }
}
