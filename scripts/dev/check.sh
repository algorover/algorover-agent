#!/usr/bin/env bash
# Internal validation dispatcher; it is not a Runtime/plugin publication command.
set -euo pipefail

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PYTHON="$REPO_ROOT/.venv/bin/python"
SCOPE="${1:-all}"

[[ $# -le 1 ]] || { echo "usage: scripts/dev/check.sh [all|runtime|live|core|dashboards|governance]" >&2; exit 2; }
if [[ "$SCOPE" == "-h" || "$SCOPE" == "--help" ]]; then
  echo "usage: scripts/dev/check.sh [all|runtime|live|core|dashboards|governance]"
  exit 0
fi
[[ -x "$PYTHON" ]] || { echo "required development environment is missing: $PYTHON" >&2; exit 1; }

BACKTEST_CORE_SRC=""
case "$SCOPE" in
  all|runtime|live|core)
    BACKTEST_CORE_ROOT="$(
      cd "$REPO_ROOT"
      python3 -c 'from scripts.dev.setup_test_env import backtest_core_root; print(backtest_core_root())'
    )"
    BACKTEST_CORE_SRC="$BACKTEST_CORE_ROOT/src"
    ;;
esac

run_scope() {
  case "$1" in
    runtime)
      (cd "$REPO_ROOT" && python3 -m unittest packaging.test_build_delivery packaging.test_versioning)
      (cd "$REPO_ROOT/packaging/runtime" && python3 -m unittest test_ci_stage_runtime.py)
      (cd "$REPO_ROOT" && node --test apps/algorover-bootstrap/bootstrap.test.mjs)
      (cd "$REPO_ROOT" && PYTHONPATH="$BACKTEST_CORE_SRC:apps/algorover-host/src:python/algorover-core/src:python/algorover-live/src" "$PYTHON" -m unittest discover --buffer -s apps/algorover-host/tests)
      ;;
    live)
      [[ -d "$REPO_ROOT/python/algorover-live/src" && -d "$REPO_ROOT/python/algorover-core/src" ]] || { echo "required Live source roots are missing" >&2; exit 1; }
      (cd "$REPO_ROOT" && PYTHONPATH="$BACKTEST_CORE_SRC:apps/algorover-host/src:python/algorover-live/src:python/algorover-core/src" "$PYTHON" -m unittest discover --buffer -s python/algorover-live/tests)
      ;;
    core)
      (cd "$REPO_ROOT" && PYTHONPATH="$BACKTEST_CORE_SRC:python/algorover-core/src" "$PYTHON" -m unittest discover --buffer -s python/algorover-core/tests)
      ;;
    dashboards)
      (cd "$REPO_ROOT/apps/live-dashboard" && npm test && npm run lint && npm run build)
      (cd "$REPO_ROOT/apps/mcp-app" && npm run check && npm test && npm run build)
      ;;
    governance)
      (cd "$REPO_ROOT" && python3 -m unittest scripts.dev.test_check_architecture_docs && python3 scripts/dev/check_architecture_docs.py && python3 -m unittest scripts.dev.test_check_product_boundaries && python3 scripts/dev/check_product_boundaries.py && git diff --check)
      ;;
    *)
      echo "unknown check scope: $1" >&2
      exit 2
      ;;
  esac
}

if [[ "$SCOPE" == all ]]; then
  for scope in runtime live core dashboards governance; do
    run_scope "$scope"
  done
else
  run_scope "$SCOPE"
fi
