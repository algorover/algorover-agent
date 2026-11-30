#!/usr/bin/env bash

set -euo pipefail

SCRIPT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_ROOT/local_debug_proxy_env.sh"

unset http_proxy HTTP_PROXY https_proxy HTTPS_PROXY all_proxy ALL_PROXY no_proxy NO_PROXY
collect_local_debug_proxy_env

[[ "${#LOCAL_DEBUG_PROXY_ENV[@]}" -eq 2 ]]
[[ "${#LOCAL_DEBUG_SERVER_PROXY_ENV[@]}" -eq 0 ]]

# Match local_debug.sh's Bash 3.2-compatible optional-array expansion while
# nounset is enabled. An empty server proxy environment must remain valid.
DIRECT_ENV=(
  ${LOCAL_DEBUG_SERVER_PROXY_ENV[@]+"${LOCAL_DEBUG_SERVER_PROXY_ENV[@]}"}
)
[[ "${#DIRECT_ENV[@]}" -eq 0 ]]

https_proxy="http://127.0.0.1:7890"
collect_local_debug_proxy_env

PROXIED_ENV=(
  ${LOCAL_DEBUG_SERVER_PROXY_ENV[@]+"${LOCAL_DEBUG_SERVER_PROXY_ENV[@]}"}
)
[[ " ${PROXIED_ENV[*]} " == *" https_proxy=http://127.0.0.1:7890 "* ]]
[[ " ${PROXIED_ENV[*]} " == *" HTTPS_PROXY=http://127.0.0.1:7890 "* ]]
[[ " ${PROXIED_ENV[*]} " == *" NODE_USE_ENV_PROXY=1 "* ]]

printf 'local debug proxy environment tests passed\n'
