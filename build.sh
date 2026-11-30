#!/usr/bin/env bash
# Canonical Runtime/plugin delivery entry; implementation is owned by packaging/.
set -euo pipefail

REPO_ROOT="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# uv's Windows installer defaults to ~/.local/bin; include it for Git Bash
# sessions that were started before the installer updated the user PATH.
if [[ -d "${HOME:-}/.local/bin" ]]; then
  export PATH="$PATH:$HOME/.local/bin"
fi
if [[ "${1:-}" == "dev" ]]; then
  shift
  # `dev` starts the already-built local services only. Repository compare/sync
  # is an explicit part of `build.sh local`, not every development restart;
  # local_debug.sh intentionally keeps this quiet on each restart.
  if [[ "${OS:-}" == "Windows_NT" ]]; then
    exec cmd.exe //d //c "$(cygpath -w "$REPO_ROOT/build.cmd")" dev "$@"
  fi
  exec "$REPO_ROOT/scripts/dev/local_debug.sh" "$@"
fi
# Prefer the repository test environment so its compatible Python and
# development dependencies are used even when the caller did not prepend
# `.venv/bin` to PATH. Keep the fallback for native Windows shells (Git Bash
# commonly exposes `python` or the Windows launcher, but not `python3`).
if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
  python_command=("$REPO_ROOT/.venv/bin/python")
elif command -v python3 >/dev/null 2>&1; then
  python_command=("$(command -v python3)")
elif command -v python >/dev/null 2>&1; then
  python_command=("$(command -v python)")
elif command -v py >/dev/null 2>&1; then
  python_command=("$(command -v py)" "-3")
else
  echo "AlgoRover requires Python 3 (python3, python, or py -3)" >&2
  exit 127
fi
if [[ "${OS:-}" == "Windows_NT" ]]; then
  # Native Python does not replace this MSYS process, and closing the terminal
  # does not deliver Ctrl+C to it. Keep the Windows pid so this shell can stop
  # the delivery tree on INT, TERM, or HUP.
  "${python_command[@]}" "$REPO_ROOT/packaging/build_delivery.py" "$@" &
  child=$!
  winpid=$child
  if [[ -r /proc/$child/winpid ]]; then
    winpid=$(cat "/proc/$child/winpid")
  fi
  stop_windows_delivery() {
    taskkill //F //T //PID "$winpid" >/dev/null 2>&1 || true
  }
  trap 'stop_windows_delivery; exit 130' INT TERM HUP
  set +e
  wait "$child"
  status=$?
  set -e
  trap - INT TERM HUP
  exit "$status"
fi
exec "${python_command[@]}" "$REPO_ROOT/packaging/build_delivery.py" "$@"
