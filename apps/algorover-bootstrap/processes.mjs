// Inventory and stop processes running a verified Runtime interpreter.
import { spawnSync } from "node:child_process";
import { resolve, join } from "node:path";

function processFailure(code) { return Object.assign(new Error(code), { code }); }

export function classifyRuntimeCommand(executable, command) {
  const prefixes = [executable + " ", '"' + executable + '" '];
  const prefix = prefixes.find(value => command.startsWith(value));
  if (!prefix) return null;
  const args = command.slice(prefix.length);
  if (/^(?:-(?:I|B|u)\s+)*-m\s+algorover_runtime_host\.host_main(?:\s|$)/u.test(args)) return "host";
  if (/^(?:-(?:I|B|u)\s+)*-m\s+algorover_worker\.worker_main(?:\s|$)/u.test(args)) return "worker";
  if (/^(?:-(?:I|B|u)\s+)*-m\s+algorover\.tradingd(?:\s|$)/u.test(args)) return "tradingd";
  if (/^(?:-(?:I|B|u)\s+)*-m\s+algorover\.trading_engine(?:\s|$)/u.test(args)) return "engine";
  // Runtimes installed before the Live entry was renamed still run `_serve_unmanaged_for_test`;
  // upgrades must recognize their Dashboards to stop them.
  if (/^(?:-(?:I|B|u)\s+)*-c\s+["']?from algorover\.dashboard\.http import (?:serve|_serve_unmanaged_for_test)(?:\s|;|$)/u.test(args)) return "dashboard";
  return null;
}

function processInventory({ executables = [] } = {}) {
  if (process.platform === "win32") {
    const powershell = join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe");
    const scope = JSON.stringify({ executables }).replaceAll("'", "''");
    const script = `$ErrorActionPreference='Stop';
$scope=ConvertFrom-Json '${scope}';
$me=[System.Security.Principal.WindowsIdentity]::GetCurrent().Name;
@(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
  $line=$_.CommandLine; $exact=$false;
  foreach ($exe in $scope.executables) {
    if ($line -and ($line.StartsWith($exe+' ', [StringComparison]::Ordinal) -or $line.StartsWith('"'+$exe+'" ', [StringComparison]::Ordinal))) {$exact=$true; break}
  };
  $exact
} | ForEach-Object {
  $o=Invoke-CimMethod -InputObject $_ -MethodName GetOwner -ErrorAction Stop;
  if ($o.ReturnValue -ne 0) {throw 'process_owner_unverified'};
  if (($o.Domain+'\\'+$o.User) -eq $me) {$_ | Select-Object ProcessId,ParentProcessId,CommandLine}
}) | ConvertTo-Json -Compress`;
    const result = spawnSync(powershell, ["-NoProfile", "-NonInteractive", "-Command", script], { encoding: "utf8", timeout: 120000, maxBuffer: 4 * 1024 * 1024, windowsHide: true });
    if (result.status !== 0) throw processFailure("runtime_process_inspection_failed");
    try { const value = JSON.parse(result.stdout.trim() || "[]"); return (Array.isArray(value) ? value : [value]).map(item => ({ pid: item.ProcessId, parent: item.ParentProcessId, command: item.CommandLine ?? "" })); }
    catch { throw processFailure("runtime_process_inspection_failed"); }
  }
  const result = spawnSync("/bin/ps", ["-u", String(process.getuid()), "-o", "pid=,ppid=,command="], { encoding: "utf8", timeout: 3000, maxBuffer: 4 * 1024 * 1024 });
  if (result.status !== 0) throw processFailure("runtime_process_inspection_failed");
  return result.stdout.split("\n").flatMap(line => {
    const match = /^\s*(\d+)\s+(\d+)\s+(.+)$/u.exec(line);
    return match ? [{ pid: Number(match[1]), parent: Number(match[2]), command: match[3] }] : [];
  });
}

export function launcherKeepers({ launcher, kind, platform = process.platform, inventory = processInventory }) {
  if (platform === "win32") {
    const wscript = join(process.env.SYSTEMROOT ?? "C:\\Windows", "System32", "wscript.exe");
    const expected = new Set([launcher, `"${launcher}"`].map((item) => `//b //nologo ${item} ${kind}`.toLowerCase()));
    return inventory({ executables: [wscript] }).flatMap((entry) => {
      const prefix = [wscript + " ", '"' + wscript + '" '].find((value) => entry.command.startsWith(value));
      return prefix && expected.has(entry.command.slice(prefix.length).trim().toLowerCase()) && entry.pid !== process.pid ? [entry.pid] : [];
    });
  }
  const command = `/bin/sh ${launcher} keep ${kind}`;
  return inventory().flatMap((entry) => entry.command === command && Number.isSafeInteger(entry.pid) && entry.pid > 0 && entry.pid !== process.pid ? [entry.pid] : []);
}

export function runtimeExecutablesInUse(executables) {
  const entries = processInventory({ executables });
  return new Set(executables.filter(executable => entries.some(entry =>
    entry.command.startsWith(executable + " ") || entry.command.startsWith('"' + executable + '" '))));
}

export function runtimeProcessesByRole({ python, roles, birthOf, inventory = processInventory }) {
  const executable = resolve(python);
  return inventory({ executables: [executable] }).flatMap((entry) => {
    const role = classifyRuntimeCommand(executable, entry.command);
    if (!roles.includes(role) || !Number.isSafeInteger(entry.pid) || entry.pid <= 0 || entry.pid === process.pid) return [];
    const birth = birthOf(entry.pid);
    return birth ? [{ pid: entry.pid, birth, role }] : [];
  });
}

function recoveryEnvironment(pid) {
  const result = spawnSync("/bin/ps", ["eww", "-p", String(pid), "-o", "command="], { encoding: "utf8", timeout: 3000, maxBuffer: 1024 * 1024 });
  if (result.status !== 0) throw processFailure("runtime_process_identity_unverified");
  // Extract only the ownership check fields; the raw process environment is neither returned to the caller nor written to diagnostic logs.
  return Object.fromEntries(["ALGOROVER_HOME", "ALGOROVER_RUNTIME_ID"].map(name =>
    [name, new RegExp(`(?:^| )${name}=(.*?)(?= [A-Za-z_][A-Za-z0-9_]*=|$)`, "su").exec(result.stdout.trim())?.[1]]));
}

export function managedTradingProcesses({ pid, runtimes, stateRoot, environment, birthOf,
  inventory = processInventory, environmentOf = recoveryEnvironment }) {
  const entries = inventory({ executables: runtimes.map(runtime => runtime.python) });
  const supervisor = entries.find(entry => entry.pid === pid);
  const runtime = runtimes.find(item => supervisor && classifyRuntimeCommand(item.python, supervisor.command) === "tradingd");
  if (!runtime || !new RegExp(` -m algorover\\.tradingd --environment ${environment}$`, "u").test(supervisor.command))
    throw processFailure("runtime_process_identity_unverified");
  const selected = [supervisor, ...entries.filter(entry => entry.parent === pid
    && classifyRuntimeCommand(runtime.python, entry.command) === "engine")];
  const births = new Map(selected.map(entry => [entry.pid, birthOf(entry.pid)]));
  // One rescan covers the whole set, so the system process table is not scanned repeatedly as the number of accounts grows.
  const refreshed = new Map(inventory({ executables: [runtime.python] }).map(entry => [entry.pid, entry]));
  return selected.map(entry => {
    const birth = births.get(entry.pid);
    // A PID can also be reused between inventory and birth; re-check the live command and parent process on both sides of birth.
    const current = refreshed.get(entry.pid);
    const scope = environmentOf(entry.pid);
    if (!birth || birthOf(entry.pid) !== birth || scope.ALGOROVER_HOME !== stateRoot
        || scope.ALGOROVER_RUNTIME_ID !== runtime.runtimeId || current?.command !== entry.command
        || current.parent !== entry.parent) throw processFailure("runtime_process_identity_unverified");
    return { pid: entry.pid, birth, role: entry.pid === pid ? "tradingd" : "engine" };
  });
}

export async function stopAuthorizedProcesses(processes, { birthOf, signal = (pid, kind) => process.kill(pid, kind),
  exists = pid => { try { process.kill(pid, 0); return true; } catch (error) { if (error.code === "ESRCH") return false; throw error; } },
  wait = milliseconds => new Promise(accept => setTimeout(accept, milliseconds)), gracefulMs = 5000, forcedMs = 2000 } = {}) {
  const remains = item => {
    if (!exists(item.pid)) return false;
    const birth = birthOf(item.pid);
    if (!birth) {
      if (!exists(item.pid)) return false;
      throw processFailure("runtime_process_identity_unverified");
    }
    return birth === item.birth;
  };
  // Signal children before services, then wait for the whole authorized set.
  const selected = [...processes].sort((a, b) => (a.role === "host") - (b.role === "host"));
  for (const item of selected) if (remains(item)) {
    try { signal(item.pid, "SIGTERM"); } catch (error) { if (error.code !== "ESRCH") throw processFailure("runtime_process_stop_failed"); }
  }
  let deadline = Date.now() + gracefulMs;
  while (selected.some(remains) && Date.now() < deadline) await wait(50);
  for (const item of selected) if (remains(item)) {
    try { signal(item.pid, "SIGKILL"); } catch (error) { if (error.code !== "ESRCH") throw processFailure("runtime_process_stop_failed"); }
  }
  deadline = Date.now() + forcedMs;
  while (selected.some(remains) && Date.now() < deadline) await wait(50);
  if (selected.some(remains)) throw processFailure("runtime_process_stop_failed");
}
