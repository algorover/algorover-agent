import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { classifyRuntimeCommand, launcherKeepers, runtimeProcessesByRole, managedTradingProcesses, stopAuthorizedProcesses } from "./processes.mjs";
import { ServiceManager, capturedEnvironment, launcherFromTaskXml, launcherPath, readServicesRecord, renderDefinition, renderLauncher, resolvedPlacement, serviceNames, writeLauncher, writeServicesRecord } from "./services.mjs";
import { serviceCommand, resumeTradingAfterUpgrade } from "./bootstrap.mjs";

const RUNTIME = `sha256:${"a".repeat(64)}`;

function temporary(t) {
  const root = mkdtempSync(join(tmpdir(), "algorover-services-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

function fakePython(root) {
  const path = join(root, "runtime's python");
  writeFileSync(path, `#!${process.execPath}\nprocess.stdout.write(JSON.stringify({ argv: process.argv.slice(2), env: process.env }));\n`);
  chmodSync(path, 0o755);
  return path;
}

const spec = (python, extra = {}) => ({ runtimeId: RUNTIME, python, host: ["--runtime-state-root", "/home/u/rt dir/runtime", "--environment", "production"],
  tradingd: { stateRoot: "/home/u/.algorover", environment: "production" }, environment: capturedEnvironment({ HTTPS_PROXY: "http://proxy:3128", SECRET: "x" }), ...extra });

test("service names separate environments", () => {
  assert.deepEqual(serviceNames("live", "production"), { host: "algorover-host-live", tradingd: "algorover-tradingd" });
  assert.deepEqual(serviceNames("live", "local"), { host: "algorover-local-host-live", tradingd: "algorover-local-tradingd" });
});

test("captured environment keeps proxy variables and fills in a missing loopback bypass", () => {
  assert.deepEqual(capturedEnvironment({ HTTPS_PROXY: "http://p", NO_PROXY: "corp", PATH: "/bin", XDG_RUNTIME_DIR: "/run/user/1", AWS_SECRET_ACCESS_KEY: "k" }),
    { HTTPS_PROXY: "http://p", NO_PROXY: "127.0.0.1,corp", XDG_RUNTIME_DIR: "/run/user/1" });
  assert.deepEqual(capturedEnvironment({ HTTPS_PROXY: "http://p" }), { HTTPS_PROXY: "http://p", NO_PROXY: "127.0.0.1" });
  assert.deepEqual(capturedEnvironment({ NO_PROXY: "corp", PATH: "/bin" }), { NO_PROXY: "corp" });
  assert.deepEqual(capturedEnvironment({ PATH: "/bin" }), {});
});

test("only a remote placement is captured, and a local launcher never mentions it", () => {
  assert.equal(capturedEnvironment({ ALGOROVER_RUNTIME_PLACEMENT: "remote" }).ALGOROVER_RUNTIME_PLACEMENT, "remote");
  for (const value of ["local", "Remote", "vps", ""]) assert.equal(capturedEnvironment({ ALGOROVER_RUNTIME_PLACEMENT: value }).ALGOROVER_RUNTIME_PLACEMENT, undefined, value);
  for (const platform of ["linux", "win32"]) {
    const local = renderLauncher(spec("/rt/python"), platform);
    assert.equal(renderLauncher(spec("/rt/python", { environment: capturedEnvironment({ HTTPS_PROXY: "http://proxy:3128", ALGOROVER_RUNTIME_PLACEMENT: "local" }) }), platform), local);
    assert.doesNotMatch(local, /ALGOROVER_RUNTIME_PLACEMENT/u);
  }
  const remote = spec("C:\\rt\\python.exe", { environment: capturedEnvironment({ ALGOROVER_RUNTIME_PLACEMENT: "remote" }) });
  assert.match(renderLauncher(remote, "win32"), /env\("ALGOROVER_RUNTIME_PLACEMENT"\) = "remote"/u);
});

test("a caller that does not say where the Runtime runs keeps the recorded placement", () => {
  for (const recorded of ["remote", "local", undefined, "vps"]) {
    assert.equal(resolvedPlacement({ ALGOROVER_RUNTIME_PLACEMENT: "remote" }, recorded), "remote");
    assert.equal(resolvedPlacement({ ALGOROVER_RUNTIME_PLACEMENT: "local" }, recorded), "local");
    assert.equal(resolvedPlacement({ algorover_runtime_placement: "remote" }, recorded), "remote", "Windows names are case-insensitive");
  }
  for (const source of [{}, { PATH: "/bin" }, { ALGOROVER_RUNTIME_PLACEMENT: "" }, { ALGOROVER_RUNTIME_PLACEMENT: "Remote" }]) {
    assert.equal(resolvedPlacement(source, "remote"), "remote");
    for (const recorded of ["local", undefined, null, "vps", 1]) assert.equal(resolvedPlacement(source, recorded), "local");
  }
  // The launcher pins the resolved placement whatever the session itself carries.
  assert.equal(capturedEnvironment({ HTTPS_PROXY: "http://p" }, "remote").ALGOROVER_RUNTIME_PLACEMENT, "remote");
  assert.equal(capturedEnvironment({ ALGOROVER_RUNTIME_PLACEMENT: "remote" }, "local").ALGOROVER_RUNTIME_PLACEMENT, undefined);
  assert.equal(capturedEnvironment({ algorover_runtime_placement: "remote" }, "local").ALGOROVER_RUNTIME_PLACEMENT, undefined);
});

test("the POSIX launcher pins a remote placement for the Host and the trading service", { skip: process.platform === "win32" }, (t) => {
  const root = temporary(t);
  const python = fakePython(root);
  writeLauncher(root, spec(python, { environment: capturedEnvironment({ ALGOROVER_RUNTIME_PLACEMENT: "remote" }) }));
  const launcher = launcherPath(root);
  const environment = { PATH: process.env.PATH };
  for (const kind of ["host", "tradingd"])
    assert.equal(JSON.parse(execFileSync("/bin/sh", [launcher, kind], { env: environment, encoding: "utf8" })).env.ALGOROVER_RUNTIME_PLACEMENT, "remote", kind);
  writeLauncher(root, spec(python));
  const host = JSON.parse(execFileSync("/bin/sh", [launcher, "host"], { env: environment, encoding: "utf8" }));
  assert.equal(host.env.ALGOROVER_RUNTIME_PLACEMENT, undefined);
});

test("the POSIX launcher runs the Host and the trading service with one pinned environment", { skip: process.platform === "win32" }, (t) => {
  const root = temporary(t);
  const python = fakePython(root);
  assert.equal(writeLauncher(root, spec(python)), true);
  assert.equal(writeLauncher(root, spec(python)), false, "unchanged content is not rewritten");
  const launcher = launcherPath(root);
  const environment = { PATH: process.env.PATH, XDG_RUNTIME_DIR: "/somewhere/else", TMPDIR: "/tmp/other" };
  const host = JSON.parse(execFileSync("/bin/sh", [launcher, "host"], { env: environment, encoding: "utf8" }));
  assert.deepEqual(host.argv, ["-I", "-B", "-m", "algorover_runtime_host.host_main", "--runtime-state-root", "/home/u/rt dir/runtime", "--environment", "production"]);
  assert.equal(host.env.HTTPS_PROXY, "http://proxy:3128");
  assert.equal(host.env.NO_PROXY, "127.0.0.1");
  assert.equal(host.env.XDG_RUNTIME_DIR, undefined, "an uncaptured socket root is unset so every process agrees");
  assert.equal(host.env.TMPDIR, undefined);
  assert.equal(host.env.SECRET, undefined);
  const tradingd = JSON.parse(execFileSync("/bin/sh", [launcher, "tradingd", "--drain"], { env: environment, encoding: "utf8" }));
  assert.deepEqual(tradingd.argv, ["-I", "-B", "-m", "algorover.tradingd", "--environment", "production", "--drain"]);
  assert.equal(tradingd.env.ALGOROVER_HOME, "/home/u/.algorover");
  assert.equal(tradingd.env.ALGOROVER_RUNTIME_ID, RUNTIME);
  assert.throws(() => execFileSync("/bin/sh", [launcher, "other"], { stdio: "ignore" }), (error) => error.status === 2);
});

test("the Windows launcher is UTF-16 and reruns only after a failure", (t) => {
  const root = temporary(t);
  writeLauncher(root, spec("C:\\Users\\Zoë\\rt\\python.exe"), "win32");
  const bytes = readFileSync(launcherPath(root, "win32"));
  assert.deepEqual([...bytes.subarray(0, 2)], [0xff, 0xfe]);
  const text = bytes.subarray(2).toString("utf16le");
  assert.match(text, /Case "host": command = """C:\\Users\\Zoë\\rt\\python\.exe"" -I -B -m algorover_runtime_host\.host_main/u);
  assert.match(text, /env\("ALGOROVER_HOME"\) = "\/home\/u\/\.algorover"/u);
  assert.match(text, /code = shell\.Run\(command, 0, True\)\r\n  If code = 0 Then Exit Do\r\n  WScript\.Sleep 60000/u);
});

test("service definitions keep engines alive and drain on an explicit stop", () => {
  const common = { home: "/h", product: "live", environment: "production", launcher: "/h/bin/algorover-launch", configHome: "/u", user: "PC\\u" };
  const plist = renderDefinition({ ...common, platform: "darwin", name: "algorover-tradingd", kind: "tradingd" });
  assert.equal(plist.path, "/u/Library/LaunchAgents/ai.algorover.algorover-tradingd.plist");
  assert.match(plist.content, /<key>AbandonProcessGroup<\/key><true\/>/u);
  assert.match(plist.content, /<key>KeepAlive<\/key><dict><key>SuccessfulExit<\/key><false\/><\/dict>/u);
  assert.match(plist.content, /<string>\/h\/runtime\/logs\/tradingd\.log<\/string>/u);
  assert.doesNotMatch(renderDefinition({ ...common, platform: "darwin", name: "algorover-host-live", kind: "host" }).content, /AbandonProcessGroup/u);
  const unit = renderDefinition({ ...common, platform: "linux", name: "algorover-tradingd", kind: "tradingd" });
  assert.equal(unit.path, "/u/.config/systemd/user/algorover-tradingd.service");
  for (const line of ["KillMode=process", 'ExecStop=/bin/sh "/h/bin/algorover-launch" tradingd --drain', "Restart=on-failure", "WantedBy=default.target"])
    assert.ok(unit.content.split("\n").includes(line), line);
  assert.doesNotMatch(renderDefinition({ ...common, platform: "linux", name: "algorover-host-live", kind: "host" }).content, /KillMode|ExecStop/u);
  const task = renderDefinition({ ...common, platform: "win32", name: "algorover-host-live", kind: "host" });
  assert.equal(task.encoding, "utf16le");
  assert.match(task.content, /<MultipleInstancesPolicy>IgnoreNew<\/MultipleInstancesPolicy>/u);
  assert.match(task.content, /<LogonTrigger><Enabled>true<\/Enabled><UserId>PC\\u<\/UserId><\/LogonTrigger>/u);
  assert.match(task.content, /<Arguments>\/\/B \/\/Nologo &quot;\/h\/bin\/algorover-launch&quot; host<\/Arguments>/u);
});

function recordingRunner(answers = {}) {
  const calls = [];
  const run = (command, args) => {
    const text = [command, ...args].join(" ");
    calls.push(text);
    const key = Object.keys(answers).filter((prefix) => text.startsWith(prefix)).sort((left, right) => right.length - left.length)[0];
    return key === undefined ? { status: 0, stdout: "", stderr: "" } : answers[key];
  };
  return { calls, run };
}

test("systemd registration writes, reloads and enables once; a loaded trading service is not reloaded", (t) => {
  const root = temporary(t);
  const missing = { status: 1, stdout: "", stderr: "" };
  const first = recordingRunner({ "systemctl --user is-enabled": missing });
  const manager = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: first.run, configHome: root, managed: true });
  assert.equal(manager.ensureRunning("tradingd"), "systemd");
  assert.deepEqual(first.calls, ["systemctl --user is-enabled --quiet algorover-tradingd.service", "systemctl --user daemon-reload",
    "systemctl --user enable algorover-tradingd.service", "systemctl --user start algorover-tradingd.service"]);
  assert.ok(existsSync(join(root, ".config/systemd/user/algorover-tradingd.service")));
  // A newer definition while the service is loaded: written later, never reloaded here.
  writeFileSync(join(root, ".config/systemd/user/algorover-tradingd.service"), "old");
  const second = recordingRunner();
  const again = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: second.run, configHome: root, managed: true });
  assert.equal(again.register("tradingd"), true);
  assert.deepEqual(second.calls, ["systemctl --user is-enabled --quiet algorover-tradingd.service"]);
  assert.equal(readFileSync(join(root, ".config/systemd/user/algorover-tradingd.service"), "utf8"), "old");
});

test("launchd bootstraps the agent in the user's GUI domain", (t) => {
  const root = temporary(t);
  const runner = recordingRunner({ "launchctl print": { status: 113, stdout: "", stderr: "" } });
  const manager = new ServiceManager({ home: root, product: "live", environment: "local", platform: "darwin", run: runner.run, configHome: root, uid: 501, managed: true });
  assert.equal(manager.ensureRunning("host"), "launchd");
  const plist = join(root, "Library/LaunchAgents/ai.algorover.algorover-local-host-live.plist");
  assert.deepEqual(runner.calls, ["launchctl print gui/501/ai.algorover.algorover-local-host-live", `launchctl bootstrap gui/501 ${plist}`,
    "launchctl kickstart gui/501/ai.algorover.algorover-local-host-live"]);
});

test("an unavailable service manager falls back to a detached start", (t) => {
  const root = temporary(t);
  const started = [];
  const noBus = recordingRunner({ "systemctl": { status: 1, stdout: "", stderr: "Failed to connect to bus" } });
  const manager = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: noBus.run, configHome: root,
    managed: true, spawnDetached: (request) => started.push(request) });
  assert.equal(manager.ensureRunning("host"), "detached");
  assert.deepEqual(started, [{ platform: "linux", launcher: join(root, "bin", "algorover-launch"), kind: "host", log: join(root, "runtime", "logs", "host.log") }]);
  assert.deepEqual(manager.fallback, { reason: "manager_unavailable", service: "host", command: "systemctl --user daemon-reload", status: 1, detail: "Failed to connect to bus" },
    "the failed manager command is what the record and the status report");
  const forced = recordingRunner();
  const detached = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: forced.run, configHome: root,
    managed: false, spawnDetached: () => {} });
  assert.equal(detached.ensureRunning("tradingd"), "detached");
  assert.deepEqual(detached.fallback, { reason: "forced", service: "tradingd" });
  assert.deepEqual(forced.calls, [], "ALGOROVER_SERVICE_MODE=detached never touches the manager");
});

test("a service the manager runs reports no fallback", (t) => {
  const root = temporary(t);
  const runner = recordingRunner({ "systemctl --user is-enabled": { status: 1, stdout: "", stderr: "not enabled" } });
  const manager = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: runner.run, configHome: root,
    managed: true, spawnDetached: () => assert.fail("must not start detached") });
  assert.equal(manager.ensureRunning("host"), "systemd");
  assert.equal(manager.fallback, null, "a failed probe is not a failed start");
});

function flakyPython(root, succeedAt, extra = "") {
  const path = join(root, "python"), counter = join(root, "runs");
  writeFileSync(path, `#!/bin/sh\necho run >> '${counter}'\n${extra}\n[ "$(wc -l < '${counter}')" -ge ${succeedAt} ] && exit 0\nexit 1\n`);
  chmodSync(path, 0o755);
  return { path, runs: () => readFileSync(counter, "utf8").trim().split("\n").length };
}

function fakeSleep(root) {
  const bin = join(root, "fakebin"), log = join(root, "sleeps");
  mkdirSync(bin);
  writeFileSync(join(bin, "sleep"), `#!/bin/sh\necho "$1" >> '${log}'\n`);
  chmodSync(join(bin, "sleep"), 0o755);
  return { path: `${bin}:/usr/bin:/bin`, sleeps: () => existsSync(log) ? readFileSync(log, "utf8").trim().split("\n") : [] };
}

test("the detached restart loop reruns a failed service and ends on a clean exit", { skip: process.platform === "win32" }, (t) => {
  const root = temporary(t);
  const python = flakyPython(root, 3), sleep = fakeSleep(root);
  writeLauncher(root, spec(python.path), "linux");
  const launcher = launcherPath(root, "linux");
  const result = spawnSync("/bin/sh", [launcher, "keep", "tradingd"], { env: { PATH: sleep.path }, timeout: 20_000 });
  assert.equal(result.status, 0, "exit code 0 (drained, or another instance already runs) ends the loop");
  assert.equal(python.runs(), 3);
  assert.deepEqual(sleep.sleeps(), ["2", "4"], "the wait doubles between failed runs");
  assert.equal(spawnSync("/bin/sh", [launcher, "keep", "worker"], { env: { PATH: sleep.path } }).status, 2);
});

test("the detached restart loop ends once the launcher is removed", { skip: process.platform === "win32" }, (t) => {
  const root = temporary(t);
  const launcher = launcherPath(root, "linux");
  const python = flakyPython(root, 99, `rm -f '${launcher}'`), sleep = fakeSleep(root);
  writeLauncher(root, spec(python.path), "linux");
  spawnSync("/bin/sh", [launcher, "keep", "host"], { env: { PATH: sleep.path }, timeout: 20_000 });
  assert.equal(python.runs(), 1, "an uninstalled Runtime is not started again");
});

test("restart loops are found by their exact command line", () => {
  const launcher = "/home/u/rt dir/bin/algorover-launch";
  const inventory = () => [
    { pid: 11, parent: 1, command: `/bin/sh ${launcher} keep tradingd` },
    { pid: 12, parent: 1, command: `/bin/sh ${launcher} keep host` },
    { pid: 13, parent: 1, command: `/bin/sh ${launcher} tradingd` },
    { pid: 14, parent: 1, command: "/bin/sh /other/bin/algorover-launch keep tradingd" },
  ];
  assert.deepEqual(launcherKeepers({ launcher, kind: "tradingd", platform: "linux", inventory }), [11]);
  const vbs = "C:\\Users\\u\\.algorover\\bin\\algorover-launch.vbs";
  const wscript = join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "wscript.exe");
  const windows = () => [
    { pid: 21, parent: 4, command: `${wscript} //B //Nologo ${vbs} tradingd` },
    { pid: 22, parent: 4, command: `"${wscript}" //B //Nologo "${vbs}" tradingd` },
    { pid: 23, parent: 4, command: `${wscript} //B //Nologo ${vbs} host` },
    { pid: 24, parent: 4, command: `${wscript} //B //Nologo C:\\other\\algorover-launch.vbs tradingd` },
  ];
  assert.deepEqual(launcherKeepers({ launcher: vbs, kind: "tradingd", platform: "win32", inventory: windows }), [21, 22]);
});

test("stopping a detached service ends its restart loop first", (t) => {
  const root = temporary(t);
  const signalled = [], asked = [];
  const manager = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: recordingRunner().run, configHome: root,
    managed: false, spawnDetached: () => {}, keepers: (request) => { asked.push(request); return [41, 42]; }, signal: (pid) => signalled.push(pid) });
  manager.stop("host");
  assert.deepEqual(asked, [], "services the manager runs have no restart loop to look for");
  writeServicesRecord(root, { mode: "detached" });
  manager.stop("host");
  manager.stopKeeper("tradingd");
  assert.deepEqual(asked.map((request) => request.kind), ["host", "tradingd"]);
  assert.deepEqual(signalled, [41, 42, 41, 42]);
  manager.signal = () => { throw Object.assign(new Error("gone"), { code: "ESRCH" }); };
  manager.unregister("host");
});

test("the services record round-trips and rejects other schemas", (t) => {
  const root = temporary(t);
  assert.equal(readServicesRecord(root), null);
  writeServicesRecord(root, { mode: "systemd", control: { start_tradingd: ["/node", "/bootstrap.mjs"] } });
  assert.deepEqual(readServicesRecord(root).control.start_tradingd, ["/node", "/bootstrap.mjs"]);
  writeFileSync(join(root, "runtime", "services.json"), JSON.stringify({ schema: "other" }));
  assert.equal(readServicesRecord(root), null);
});

test("a loaded trading service is replaced when its launcher path changed", (t) => {
  const root = temporary(t);
  const task = "AlgoRover\\algorover-local-tradingd";
  const oldLauncher = "C:\\Users\\mugi\\.ar-local-live\\bin\\algorover-launch.vbs";
  const query = `schtasks /Query /TN ${task}`;
  const runner = recordingRunner({
    [`${query} /XML`]: { status: 0, stdout: `<Arguments>//B //Nologo &quot;${oldLauncher}&quot; tradingd</Arguments>`, stderr: "" },
    [query]: { status: 0, stdout: "", stderr: "" },
  });
  const manager = new ServiceManager({ home: root, product: "live", environment: "local", platform: "win32", run: runner.run, user: "PC\\mugi", managed: true });
  assert.equal(manager.ensureRunning("tradingd"), "schtasks");
  const created = runner.calls.find((call) => call.startsWith(`schtasks /Create /TN ${task} /XML `));
  assert.ok(created, runner.calls.join("\n"));
  assert.deepEqual(runner.calls.filter((call) => !call.startsWith("schtasks /Create")), [
    query, `${query} /XML`, `schtasks /End /TN ${task}`, `schtasks /Delete /TN ${task} /F`, `schtasks /Run /TN ${task}`,
  ]);
  const xmlPath = created.slice(`schtasks /Create /TN ${task} /XML `.length).replace(/ \/F$/u, "");
  const text = readFileSync(xmlPath).subarray(2).toString("utf16le");
  assert.ok(text.includes(launcherPath(root, "win32")));
  assert.equal(launcherFromTaskXml(`\uFEFF<Arguments>//B //Nologo &quot;${oldLauncher}&quot; tradingd</Arguments>`), oldLauncher);
});

test("a loaded trading service is replaced when the systemd launcher path changed", (t) => {
  const root = temporary(t);
  const unit = join(root, ".config/systemd/user/algorover-tradingd.service");
  mkdirSync(join(root, ".config/systemd/user"), { recursive: true });
  writeFileSync(unit, 'ExecStart=/bin/sh "/old/bin/algorover-launch" tradingd\n');
  const runner = recordingRunner();
  const manager = new ServiceManager({ home: root, product: "live", environment: "production", platform: "linux", run: runner.run, configHome: root, managed: true });
  assert.equal(manager.register("tradingd"), true);
  assert.ok(runner.calls.includes("systemctl --user stop algorover-tradingd.service"));
  assert.ok(runner.calls.includes("systemctl --user disable algorover-tradingd.service"));
  assert.ok(readFileSync(unit, "utf8").replaceAll("\\\\", "\\").includes(launcherPath(root, "linux")));
});

test("a loaded trading service keeps its registration when the launcher path is unchanged", (t) => {
  const root = temporary(t);
  const launcher = launcherPath(root, "win32");
  const task = "AlgoRover\\algorover-local-tradingd";
  const query = `schtasks /Query /TN ${task}`;
  mkdirSync(join(root, "runtime", "services"), { recursive: true });
  writeFileSync(join(root, "runtime", "services", "algorover-local-tradingd.xml"), "stale");
  const runner = recordingRunner({
    [`${query} /XML`]: { status: 0, stdout: `<Arguments>//B //Nologo &quot;${launcher}&quot; tradingd</Arguments>`, stderr: "" },
    [query]: { status: 0, stdout: "", stderr: "" },
  });
  const manager = new ServiceManager({ home: root, product: "live", environment: "local", platform: "win32", run: runner.run, user: "PC\\mugi", managed: true });
  assert.equal(manager.register("tradingd"), true);
  assert.deepEqual(runner.calls, [query, `${query} /XML`]);
  assert.equal(readFileSync(join(root, "runtime", "services", "algorover-local-tradingd.xml"), "utf8"), "stale");
});

test("unreachable managed recovery verifies the exact user service launcher and pid", () => {
  const launcher = "/runtime home/bin/algorover-launch";
  const output = (path = launcher, pid = "51") => `gui/503/ai.algorover.algorover-local-tradingd = {\n state = running\n arguments = {\n /bin/sh\n ${path}\n tradingd\n }\n pid = ${pid}\n}`;
  let response = output();
  const calls = [];
  const manager = new ServiceManager({ home: "/runtime home", product: "live", environment: "local", platform: "darwin", uid: 503,
    managed: true, run: (command, args) => { calls.push([command, ...args]); return { status: 0, stdout: response }; } });
  assert.equal(manager.recoveryPid("tradingd"), 51);
  assert.deepEqual(calls[0], ["launchctl", "print", "gui/503/ai.algorover.algorover-local-tradingd"]);
  for (const invalid of [output("/other/home/bin/algorover-launch"), output(launcher, "0"), output(launcher, "invalid")]) {
    response = invalid;
    assert.throws(() => manager.recoveryPid("tradingd"), { code: "runtime_process_identity_unverified" });
  }
  response = "state = waiting";
  assert.equal(manager.recoveryPid("tradingd"), null);
  manager.platform = "linux";
  assert.throws(() => manager.recoveryPid("tradingd"), { code: "runtime_process_identity_unverified" });
});

test("unreachable managed recovery selects only the verified old supervisor and its engines", async () => {
  const python = "/home/runtime/releases/old/python", runtimeId = `sha256:${"b".repeat(64)}`;
  const rows = [
    { pid: 51, parent: 1, command: `${python} -I -B -m algorover.tradingd --environment local` },
    { pid: 52, parent: 51, command: `${python} -B -m algorover.trading_engine --key fixture` },
    { pid: 53, parent: 1, command: `${python} -I -B -m algorover.tradingd --environment production` },
    { pid: 54, parent: 53, command: `${python} -B -m algorover.trading_engine --key another` },
    { pid: 55, parent: 1, command: "/other/home/python -I -B -m algorover.tradingd --environment local" },
  ];
  const options = { pid: 51, runtimes: [{ python, runtimeId }], stateRoot: "/state/local", environment: "local",
    inventory: () => rows, birthOf: pid => `birth-${pid}`,
    environmentOf: () => ({ ALGOROVER_HOME: "/state/local", ALGOROVER_RUNTIME_ID: runtimeId }) };
  const selected = managedTradingProcesses(options);
  assert.deepEqual(selected, [{ pid: 51, birth: "birth-51", role: "tradingd" }, { pid: 52, birth: "birth-52", role: "engine" }]);
  for (const invalid of [
    { pid: 53 }, { pid: 55 }, { stateRoot: "/state/another" }, { environment: "production" },
    { environmentOf: () => ({ ALGOROVER_HOME: "/state/local", ALGOROVER_RUNTIME_ID: "unverified" }) },
    { birthOf: () => null },
  ]) assert.throws(() => managedTradingProcesses({ ...options, ...invalid }), { code: "runtime_process_identity_unverified" });
  let inventoryReads = 0;
  assert.throws(() => managedTradingProcesses({ ...options, inventory: () => {
    inventoryReads += 1;
    return inventoryReads === 1 ? rows : rows.map(row => row.pid === 51
      ? { ...row, command: `${python} -m algorover.backtest` } : row);
  } }), { code: "runtime_process_identity_unverified" });
  // Reuses the existing birth guard against PID reuse: never signal when a new process has taken the PID after the check.
  const signals = [];
  await stopAuthorizedProcesses(selected, { birthOf: () => "reused", exists: () => true, signal: pid => signals.push(pid) });
  assert.deepEqual(signals, []);
});

test("service stop does not mistake unavailable IPC for permission to retire a live supervisor", async (t) => {
  const home = temporary(t), calls = [];
  const options = { action: "stop", kind: "tradingd", force: false, home, stateRoot: join(home, "runtime"),
    liveStateRoot: join(home, "live"), product: "live", environmentName: "local",
    services: { active: () => true, registered: () => true, stopKeeper: (kind) => calls.push(`keeper:${kind}`) },
    control: async (_home, args) => args.includes("--drain") ? { result: "not_running" } : { running: false },
    recovery: () => { calls.push("verified"); return [{ pid: 51, birth: "fixture", role: "tradingd" }]; },
    stopProcesses: async rows => { calls.push(rows); } };
  await assert.rejects(serviceCommand(options), { code: "trading_service_drain_timeout" });
  assert.deepEqual(calls, []);
  await serviceCommand({ ...options, force: true });
  assert.deepEqual(calls, ["verified", "keeper:tradingd", [{ pid: 51, birth: "fixture", role: "tradingd" }]],
    "the restart loop ends before the supervisor, or it would start the supervisor again");
  calls.length = 0;
  await serviceCommand({ ...options, services: { active: () => false, registered: () => true } });
  assert.deepEqual(calls, [], "真正没有服务时普通 stop 保持无副作用");
});

test("committed upgrade readiness requires an explicit successful trading owner result", async () => {
  for (const result of [null, { result: "not_running" }, { result: "failed", error: { code: "trading_service_unavailable" } }, {}]) {
    await assert.rejects(resumeTradingAfterUpgrade("/fixture/home", async () => result), { code: "upgrade_trading_not_ready" });
  }
  for (const result of ["resumed", "not_held"]) {
    assert.equal(await resumeTradingAfterUpgrade("/fixture/home", async (_home, args, timeout) => {
      assert.deepEqual(args, ["--resume-after-upgrade", "--wait", "300"]);
      assert.equal(timeout, 330_000);
      return { result };
    }), result);
  }
});

test("trading processes are found by their command line under one Runtime interpreter", () => {
  const python = "/rt/python/bin/python3";
  assert.equal(classifyRuntimeCommand(python, `${python} -I -B -m algorover.tradingd --environment production`), "tradingd");
  assert.equal(classifyRuntimeCommand(python, `${python} -B -m algorover.trading_engine --key ta_x`), "engine");
  assert.equal(classifyRuntimeCommand(python, `/other/python -B -m algorover.trading_engine --key ta_x`), null);
  const inventory = () => [
    { pid: 10, parent: 1, command: `${python} -I -B -m algorover.tradingd --environment production` },
    { pid: 11, parent: 1, command: `${python} -B -m algorover.trading_engine --key ta_x` },
    { pid: 12, parent: 1, command: `${python} -I -B -m algorover_runtime_host.host_main` },
    { pid: 13, parent: 1, command: `${python} -B -m algorover.trading_engine --key ta_gone` },
  ];
  assert.deepEqual(runtimeProcessesByRole({ python, roles: ["tradingd", "engine"], inventory, birthOf: (pid) => pid === 13 ? null : `b${pid}` }),
    [{ pid: 10, birth: "b10", role: "tradingd" }, { pid: 11, birth: "b11", role: "engine" }]);
});
