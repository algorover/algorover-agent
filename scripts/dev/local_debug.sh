#!/usr/bin/env bash
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
# The Marketplace Server lives in its own repository; default to the sibling checkout.
SERVER_ROOT="${ALGOROVER_SERVER_ROOT:-$ROOT/../algorover-server}"
source "$ROOT/scripts/dev/local_debug_proxy_env.sh"
collect_local_debug_proxy_env
if [[ ${#LOCAL_DEBUG_PROXY_ENV[@]} -gt 0 ]]; then
  export "${LOCAL_DEBUG_PROXY_ENV[@]}"
fi
DELIVERY_ROOT="${1:-$ROOT/.local/algorover-delivery}"
LIVE_DELIVERY="$DELIVERY_ROOT/live"
DEBUG_ROOT="$ROOT/.local/algorover/local"
LIVE_RUNTIME_ROOT="$LIVE_DELIVERY/.installed-runtime"
LIVE_STATE_ROOT="$DEBUG_ROOT/state/live"
SERVER_ORIGIN="http://127.0.0.1:18080"
LIVE_URL="http://127.0.0.1:19797"
PIDS=()
LOCAL_SERVER_ENV=""
KEEP_LIVE_RUNTIME=0
REUSE_LIVE_DASHBOARD=0

[[ -x "$ROOT/.venv/bin/python" ]] || { echo "Run the repository test environment setup first." >&2; exit 1; }
[[ -f "$SERVER_ROOT/env.dev" ]] || { echo "Server env.dev is required at $SERVER_ROOT (set ALGOROVER_SERVER_ROOT)." >&2; exit 1; }
SERVER_ROOT="$(CDPATH= cd -- "$SERVER_ROOT" && pwd)"
[[ -f "$LIVE_DELIVERY/build-report.json" ]] || { echo "Local Live delivery is missing; run ./build.sh local." >&2; exit 1; }

LIVE_CHANNEL_URL="$($ROOT/.venv/bin/python -c 'import json,sys;print(json.load(open(sys.argv[1]))["channel_url"])' "$LIVE_DELIVERY/build-report.json")"
LIVE_CHANNEL_PORT="$($ROOT/.venv/bin/python -c 'import sys,urllib.parse;print(urllib.parse.urlsplit(sys.argv[1]).port)' "$LIVE_CHANNEL_URL")"
LIVE_VERSION="$($ROOT/.venv/bin/python -c 'import json,sys;print(json.load(open(sys.argv[1]))["release_version"])' "$LIVE_DELIVERY/build-report.json")"
LIVE_BOOTSTRAP="$LIVE_DELIVERY/marketplace/plugins/algorover-live/bootstrap.mjs"
LIVE_RESOLVER="$LIVE_DELIVERY/marketplace/plugins/algorover-live/resolver.mjs"
LIVE_RUNTIME_ID="$($ROOT/.venv/bin/python -c 'import json,sys;print(json.load(open(sys.argv[1]))["runtime_id"])' "$LIVE_DELIVERY/build-report.json")"

runtime_control() {
  env ALGOROVER_ENV=local ALGOROVER_LIVE_DASHBOARD_PORT=19797 \
    node "$LIVE_BOOTSTRAP" "$@" --product live --environment local --runtime-home "$LIVE_RUNTIME_ROOT" \
      --live-state-root "$LIVE_STATE_ROOT" --marketplace-origin "$SERVER_ORIGIN"
}

cleanup() {
  local status=$?
  trap '' INT TERM HUP
  trap - EXIT
  if [[ ${#PIDS[@]} -gt 0 ]]; then
    for pid in "${PIDS[@]}"; do kill -TERM -- "-$pid" 2>/dev/null || true; done
  fi
  mkdir -p "$DEBUG_ROOT"
  if [[ "$KEEP_LIVE_RUNTIME" != 1 && ( -f "$LIVE_RUNTIME_ROOT/runtime/current.json" || -f "$LIVE_RUNTIME_ROOT/runtime/lifecycle.json" ) ]]; then
    if ! runtime_control stop >"$DEBUG_ROOT/live-stop.log" 2>&1; then
      echo "Local live stop failed; retained Runtime state. Details:" >&2
      cat "$DEBUG_ROOT/live-stop.log" >&2
      [[ $status -ne 0 ]] || status=1
    else
      # The trading service is its own user-level service; drain it too.
      if ! runtime_control service stop --service tradingd >"$DEBUG_ROOT/live-tradingd-stop.log" 2>&1; then
        echo "Local trading service did not drain. Details:" >&2
        cat "$DEBUG_ROOT/live-tradingd-stop.log" >&2
        [[ $status -ne 0 ]] || status=1
      fi
      if ! runtime_control gc --maximum-releases 1 --maximum-bytes 2147483648 >"$DEBUG_ROOT/live-gc.log" 2>&1; then
        echo "Local live Runtime cleanup remains pending. Details:" >&2
        cat "$DEBUG_ROOT/live-gc.log" >&2
        [[ $status -ne 0 ]] || status=1
      fi
    fi
  fi
  if [[ ${#PIDS[@]} -gt 0 ]]; then
    wait "${PIDS[@]}" 2>/dev/null || true
  fi
  [[ -z "$LOCAL_SERVER_ENV" ]] || rm -f -- "$LOCAL_SERVER_ENV"
  return "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

start_group() {
  local cwd=$1; shift
  "$ROOT/.venv/bin/python" -c 'import os,sys;os.chdir(sys.argv[1]);os.setsid();os.execvp(sys.argv[2],sys.argv[2:])' "$cwd" "$@" &
  PIDS+=("$!")
}

wait_http() {
  local name=$1 url=$2 pid=${3:-}
  for _ in {1..80}; do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then echo "$name process exited before readiness." >&2; exit 1; fi
    curl --fail --silent "$url" >/dev/null 2>&1 && { echo "$name ready: $url"; return; }
    sleep .25
  done
  echo "$name failed: $url" >&2; exit 1
}

# Prints the resolver's MCP responses; the result carries a one-time launch link.
open_dashboard() {
  printf '%s\n%s\n' \
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
    '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"algorover_dashboard_open","arguments":{}}}' | \
    env ALGOROVER_ENV=local ALGOROVER_MARKETPLACE_ORIGIN="$SERVER_ORIGIN" \
      ALGOROVER_PLUGIN_STATE_ROOT="$LIVE_RUNTIME_ROOT/plugins" ALGOROVER_BOOTSTRAP_PATH="$LIVE_BOOTSTRAP" \
      node "$LIVE_RESOLVER" live
}

runtime_matches_expected() {
  local result
  result="$(runtime_control status 2>/dev/null)" || return 1
  [[ "$result" == *"\"running\":true"* && "$result" == *"\"runtime_id\":\"$LIVE_RUNTIME_ID\""* ]]
}

dashboard_is_healthy() {
  local port=$1 path=$2
  curl --fail --silent --max-time 1 "http://127.0.0.1:$port$path" >/dev/null 2>&1
}

# Keep a compatible Host alive when one already owns the product state. The
# bootstrap lifecycle command will stop a stale/mismatched Host itself during
# update; cleanup only retires Hosts started by this invocation.
if runtime_matches_expected; then
  KEEP_LIVE_RUNTIME=1
  if dashboard_is_healthy 19797 /app/api/health; then REUSE_LIVE_DASHBOARD=1; fi
  echo "Reusing compatible Live Runtime Host: $LIVE_RUNTIME_ID"
fi

# Dashboard ports are owned and validated by the Runtime Host lifecycle. Keep
# the repository and Marketplace ports fail-fast because this script owns
# those processes directly.
for port in "$LIVE_CHANNEL_PORT" 18080; do
  "$ROOT/.venv/bin/python" -c 'import socket,sys;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);s.bind(("127.0.0.1",int(sys.argv[1])));s.close()' "$port" || {
    echo "Local debug port is already occupied: $port" >&2; exit 1;
  }
done

mkdir -p "$DEBUG_ROOT" "$LIVE_STATE_ROOT" "$DEBUG_ROOT/runtime-live"

umask 077
LOCAL_SERVER_ENV="$(mktemp "$DEBUG_ROOT/server-env.XXXXXX")"
"$ROOT/.venv/bin/python" "$ROOT/scripts/dev/prepare_local_server_env.py" "$SERVER_ROOT/env.dev" "$LOCAL_SERVER_ENV"
"$ROOT/.venv/bin/python" "$ROOT/scripts/dev/ensure_server_dependencies.py" "$SERVER_ROOT"
(cd "$SERVER_ROOT" && node --env-file="$LOCAL_SERVER_ENV" --import tsx src/scripts/prepare-local-db.ts && node --env-file="$LOCAL_SERVER_ENV" --import tsx src/scripts/init-db.ts)

start_group "$LIVE_DELIVERY/repository" "$ROOT/.venv/bin/python" -m http.server "$LIVE_CHANNEL_PORT" --bind 127.0.0.1
start_group "$SERVER_ROOT" node --env-file="$LOCAL_SERVER_ENV" --import tsx src/server.ts

wait_http "Live download repository" "$LIVE_CHANNEL_URL" "${PIDS[0]}"
wait_http "Marketplace Server" "$SERVER_ORIGIN/health" "${PIDS[1]}"

start_dashboard() {
  if [[ "$REUSE_LIVE_DASHBOARD" == 1 ]]; then
    echo "Reusing healthy Live Dashboard and Runtime Host."
    return
  fi
  env ALGOROVER_ENV=local ALGOROVER_LIVE_DASHBOARD_PORT=19797 \
    node "$LIVE_BOOTSTRAP" update --product live --environment local --marketplace-origin "$SERVER_ORIGIN" --runtime-home "$LIVE_RUNTIME_ROOT" --channel-url "$LIVE_CHANNEL_URL" \
      --expected-product-version "$LIVE_VERSION" --expected-runtime-id "$LIVE_RUNTIME_ID" \
      --live-state-root "$LIVE_STATE_ROOT"
  open_dashboard >/dev/null
}

# Bootstrap update starts the Runtime Host, which owns the Dashboard port.
start_dashboard

wait_http "Live Dashboard" "$LIVE_URL/app/api/health"
curl --fail --silent -X POST -H 'content-type: application/json' -d '{}' "$SERVER_ORIGIN/api/auth/dashboard/start" >/dev/null

# The Live front end reaches the product only through the Host gateway with its page token
# (CSRF token); dashboard.open must answer the gateway's address.
LIVE_OPENED="$(open_dashboard)"
[[ "$LIVE_OPENED" == *"$LIVE_URL/"* ]] || { echo "Live dashboard.open returned no Dashboard link" >&2; exit 1; }
CSRF="$(curl --fail --silent -X POST -H "Origin: $LIVE_URL" -H 'content-type: application/json' \
  -d '{}' "$LIVE_URL/app/api/session" | "$ROOT/.venv/bin/python" -c 'import json,sys;print(json.load(sys.stdin)["csrf"])')"
live_operation() {
  curl --fail --silent -X POST -H "Origin: $LIVE_URL" -H "X-AlgoRover-CSRF: $CSRF" \
    -H 'content-type: application/json' -d "$2" "$LIVE_URL/app/api/operations/$1"
}
live_operation credentials.list '{}' | "$ROOT/.venv/bin/python" -c \
  'import json,sys; value=json.load(sys.stdin); assert (value["status"]=="completed" and isinstance(value["output"]["credentials"],list)) or value["failure"]["code"]=="account_required", value'
live_operation catalog.strategy.browse '{"page":1,"page_size":15,"sort":"published"}' | "$ROOT/.venv/bin/python" -c \
  'import json,sys; value=json.load(sys.stdin); assert value["status"]=="completed" and isinstance(value["output"].get("strategies"),list), value'
live_operation credentials.save '{"venue":"BINANCE","mode":"demo","values":{}}' | "$ROOT/.venv/bin/python" -c \
  'import json,sys; value=json.load(sys.stdin); assert value["status"]=="failed" and value["failure"]["code"] in {"account_required","credential_value_invalid"}, value'
LOGIN_ID="$(live_operation identity.login.start '{}' | "$ROOT/.venv/bin/python" -c 'import json,sys;print(json.load(sys.stdin)["output"]["login_id"])')"
live_operation identity.login.cancel "{\"login_id\":\"$LOGIN_ID\"}" >/dev/null

echo "Local AlgoRover development stack is ready. Press Ctrl-C to stop."
while true; do
  for pid in "${PIDS[@]}"; do
    kill -0 "$pid" 2>/dev/null || { echo "A local debug service exited." >&2; exit 1; }
  done
  sleep 1
done
