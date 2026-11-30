"""Start the already-built Local stack with native Windows processes."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
# Import by directory: the PyPI ``packaging`` distribution in .venv shadows the
# repository's ``packaging/`` namespace package.
sys.path.insert(0, str(ROOT / "packaging"))
from local_runtime_home import local_runtime_home  # noqa: E402

DEBUG = ROOT / ".local" / "algorover" / "local"
LIVE_DELIVERY = ROOT / ".local" / "algorover-delivery" / "live"
CHANNEL_PORT = 8765
DASHBOARD_PORT = 19797
_DELIVERY_ARGUMENT = re.compile(r"build_delivery\.py['\"]?\s+local(?:\s|$)")
_session_ancestors: list[tuple[int, int]] = []
_session_job: int | None = None


def report() -> dict:
    return json.loads((LIVE_DELIVERY / "build-report.json").read_text(encoding="utf-8"))


def wait_http(name: str, url: str, process: subprocess.Popen[bytes] | None = None) -> None:
    for _ in range(80):
        ensure_session_attached()
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"{name} 进程提前退出，退出码 {process.returncode}")
        try:
            with urlopen(url, timeout=1):
                print(f"{name} 已就绪: {url}", flush=True)
                return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{name} 启动超时: {url}")


def http_healthy(url: str) -> bool:
    try:
        with urlopen(url, timeout=1) as response:
            return 200 <= response.status < 300
    except Exception:
        return False


def start(command: list[str], cwd: Path, env: dict[str, str], log: Path) -> subprocess.Popen[bytes]:
    handle = log.open("ab")
    return subprocess.Popen(command, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT,
                            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)


def normalize_command(command: str) -> str:
    return command.replace("/", "\\").lower()


def previous_session_pids(processes: list[dict], root: str, keep: set[int], *, include_delivery: bool) -> list[int]:
    """Select an earlier local session for this checkout.

    ``keep`` is the current process and its ancestors. ``build_delivery.py local``
    is included only when that chain is known, so a failed ancestor lookup cannot
    kill the build that invoked this stop.
    """
    root_text = normalize_command(root)
    selected: list[int] = []
    for process in processes:
        try:
            pid = int(process["pid"])
        except (KeyError, TypeError, ValueError):
            continue
        if pid in keep:
            continue
        command = normalize_command(str(process.get("command") or ""))
        if root_text not in command:
            continue
        if "local_debug_windows.py" in command or "local_repository_server.mjs" in command or "server-env.windows" in command:
            selected.append(pid)
            continue
        if include_delivery and "build_delivery.py" in command and _DELIVERY_ARGUMENT.search(command):
            selected.append(pid)
    return selected


def ancestors_disconnected(expected: list[tuple[int, int]], identity) -> bool:
    """A recorded ancestor exited when its pid is gone or was reused."""
    if not expected:
        return False
    return any(identity(pid) != (pid, created) for pid, created in expected)


def windows_process_table() -> list[dict]:
    query = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    try:
        processes = json.loads(query.stdout) if query.stdout.strip() else []
    except json.JSONDecodeError:
        return []
    if isinstance(processes, dict):
        processes = [processes]
    table = []
    for process in processes:
        if not isinstance(process, dict):
            continue
        table.append({"pid": process.get("ProcessId"), "command": process.get("CommandLine")})
    return table


def _parent_map() -> dict[int, int]:
    if os.name != "nt":
        return {}
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snapshot == wintypes.HANDLE(-1).value:
        raise OSError("process snapshot failed")
    entry = ProcessEntry()
    entry.dwSize = ctypes.sizeof(ProcessEntry)
    parents: dict[int, int] = {}
    try:
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise OSError("process snapshot was empty")
        while True:
            parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return parents


def ancestor_pids(pid: int | None = None) -> set[int] | None:
    """Return living ancestor pids, or None when the process tree cannot be read."""
    if os.name != "nt":
        return set()
    try:
        parents = _parent_map()
    except OSError:
        return None
    current = parents.get(os.getpid() if pid is None else pid, 0)
    found: set[int] = set()
    while current > 4 and current not in found:
        found.add(current)
        current = parents.get(current, 0)
    return found


def process_identity(pid: int) -> tuple[int, int] | None:
    """Return ``(pid, creation)`` so a recycled pid is not treated as the same process."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(FileTime), ctypes.POINTER(FileTime), ctypes.POINTER(FileTime), ctypes.POINTER(FileTime)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    created = FileTime()
    exited = FileTime()
    kernel = FileTime()
    user = FileTime()
    try:
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (pid, (created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def ancestor_identities(pid: int | None = None) -> list[tuple[int, int]]:
    ancestors = ancestor_pids(pid)
    if not ancestors:
        return []
    identities = []
    for ancestor in ancestors:
        identity = process_identity(ancestor)
        if identity is not None:
            identities.append(identity)
    return identities


def ensure_session_attached() -> None:
    if ancestors_disconnected(_session_ancestors, process_identity):
        print("本地终端已关闭，正在停止本地会话。", flush=True)
        raise SystemExit(130)


def contain_process_tree() -> bool:
    """Kill child processes when this process exits, including a hard terminate.

    Node listeners are started in a new process group, so they ignore Ctrl+C.
    Closing the job handle is what stops them if this interpreter never reaches
    ``finally``.
    """
    global _session_job
    if os.name != "nt" or _session_job:
        return _session_job is not None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimit),
            ("IoInfo", ctypes.c_ulonglong * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return False
    info = ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = 0x00002000
    if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        kernel32.CloseHandle(job)
        return False
    if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
        kernel32.CloseHandle(job)
        return False
    _session_job = job
    return True


def stop_previous_local_session() -> list[int]:
    """Stop a local session left behind by a previous ``build.sh local`` or ``dev``."""
    keep = {os.getpid()}
    ancestors = ancestor_pids()
    if ancestors is not None:
        keep.update(ancestors)
    pids = previous_session_pids(
        windows_process_table(), str(ROOT), keep, include_delivery=ancestors is not None,
    )
    for pid in pids:
        print(f"停止上次本地会话进程 {pid}", flush=True)
        subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)
    return pids


def stop_checkout_process_trees() -> None:
    """Remove descendants that escaped a Windows CTRL_BREAK process group."""
    pattern = normalize_command(str(ROOT))
    keep = {os.getpid()}
    ancestors = ancestor_pids()
    if ancestors is not None:
        keep.update(ancestors)
    for process in windows_process_table():
        command = normalize_command(str(process.get("command") or ""))
        if pattern not in command or not any(marker in command for marker in (
            "algorover", "resolver.mjs", "local_repository_server.mjs", "http.server", "local_debug",
        )):
            continue
        try:
            pid = int(process["pid"])
        except (TypeError, ValueError):
            continue
        if pid not in keep:
            subprocess.run(["taskkill.exe", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)


def repository_python() -> Path:
    """Use the checkout test environment when it exists, otherwise this interpreter.

    ``build.sh local`` can finish with the system Python when ``.venv`` has not
    been created. The scripts launched here use only the standard library.
    """
    candidate = ROOT / ".venv" / "Scripts" / "python.exe"
    if candidate.is_file():
        return candidate
    current = Path(sys.executable)
    if current.is_file():
        return current
    raise SystemExit(f"仓库 Python 不存在: {candidate}")


def main(argv: list[str] | None = None) -> int:
    global _session_ancestors
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--stop-previous"]:
        stop_previous_local_session()
        return 0
    if args:
        raise SystemExit(f"未知参数: {' '.join(args)}")
    python = repository_python()
    if not (LIVE_DELIVERY / "build-report.json").is_file():
        raise SystemExit("缺少 live Local delivery；请先运行 build.cmd local")
    # Drop a session whose terminal is already gone before binding 8765.
    stop_previous_local_session()
    contain_process_tree()
    _session_ancestors = ancestor_identities()

    DEBUG.mkdir(parents=True, exist_ok=True)
    server_env = os.environ.copy()
    env_file: Path | None = None
    processes: list[subprocess.Popen[bytes]] = []
    try:
        server_url = "http://127.0.0.1:18080/health"
        if http_healthy(server_url):
            print(f"复用已运行的 Marketplace Server: {server_url}", flush=True)
        else:
            # The Marketplace Server lives in its own repository; default to the sibling checkout.
            server_dir = Path(os.environ.get("ALGOROVER_SERVER_ROOT") or ROOT.parent / "algorover-server").resolve()
            source_env = server_dir / "env.dev"
            if not source_env.is_file():
                raise SystemExit(
                    f"127.0.0.1:18080 没有健康的 Marketplace Server，{server_dir} 下也缺少 env.dev（可用 ALGOROVER_SERVER_ROOT 指定）"
                )
            env_file = DEBUG / "server-env.windows"
            subprocess.run([str(python), str(ROOT / "scripts/dev/prepare_local_server_env.py"),
                            str(source_env), str(env_file)], check=True)
            subprocess.run([str(python), str(ROOT / "scripts/dev/ensure_server_dependencies.py"), str(server_dir)], check=True)
            for line in env_file.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    server_env[key.strip()] = value.strip().strip('"')
            subprocess.run(["node", "--env-file=" + str(env_file), "--import", "tsx",
                            "src/scripts/prepare-local-db.ts"], cwd=server_dir, env=server_env, check=True)
            subprocess.run(["node", "--env-file=" + str(env_file), "--import", "tsx",
                            "src/scripts/init-db.ts"], cwd=server_dir, env=server_env, check=True)
            processes.append(start(["node", "--env-file=" + str(env_file), "--import", "tsx", "src/server.ts"],
                                   server_dir, server_env, DEBUG / "server.log"))
        processes.append(start(["node", str(ROOT / "scripts/dev/local_repository_server.mjs"),
                                str(LIVE_DELIVERY / "repository"), str(CHANNEL_PORT)],
                               ROOT, server_env, DEBUG / "live-repository.log"))
        wait_http("Marketplace Server", server_url)
        data = report()
        # Same owner as build/install/verify/GC so the plugin MCP, Host and
        # Dashboard all use one Runtime installation.
        runtime = local_runtime_home("live", LIVE_DELIVERY)
        bootstrap = LIVE_DELIVERY / "marketplace" / "plugins" / "algorover-live" / "bootstrap.mjs"
        command = ["node", str(bootstrap), "update", "--product", "live", "--environment", "local",
                   "--runtime-home", str(runtime), "--channel-url", data["channel_url"],
                   "--expected-product-version", data["release_version"], "--expected-runtime-id", data["runtime_id"],
                   "--live-state-root", str(DEBUG / "state/live"), "--marketplace-origin", "http://127.0.0.1:18080"]
        subprocess.run(command, cwd=ROOT, env={**server_env, "ALGOROVER_ENV": "local",
                        "ALGOROVER_LIVE_DASHBOARD_PORT": str(DASHBOARD_PORT)}, check=True)
        # The Host gateway serves the page.
        wait_http("live Dashboard", f"http://127.0.0.1:{DASHBOARD_PORT}/app/api/health")
        print("Local AlgoRover 开发环境已就绪。按 Ctrl+C 停止。", flush=True)
        while True:
            ensure_session_attached()
            if any(process.poll() is not None for process in processes):
                raise RuntimeError("本地服务进程已退出，请查看 .local/algorover/local/*.log")
            time.sleep(1)
    except KeyboardInterrupt:
        return 130
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
        if env_file is not None:
            env_file.unlink(missing_ok=True)
        stop_checkout_process_trees()


if __name__ == "__main__":
    raise SystemExit(main())
