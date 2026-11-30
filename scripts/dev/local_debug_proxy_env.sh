#!/usr/bin/env bash

# Collects proxy environment variables for scripts/dev/local_debug.sh; this file only reads
# variables already supplied by the developer and never chooses a proxy.

LOCAL_DEBUG_PROXY_ENV=()
LOCAL_DEBUG_SERVER_PROXY_ENV=()
LOCAL_DEBUG_HAS_HTTP_PROXY=0

add_local_debug_proxy_pair() {
  local lower_name=$1
  local upper_name=$2
  local value="${!lower_name:-}"
  [[ -n "$value" ]] || value="${!upper_name:-}"
  if [[ -n "$value" ]]; then
    LOCAL_DEBUG_PROXY_ENV+=("$lower_name=$value" "$upper_name=$value")
    if [[ "$lower_name" == "http_proxy" || "$lower_name" == "https_proxy" ]]; then
      LOCAL_DEBUG_HAS_HTTP_PROXY=1
    fi
  fi
}

collect_local_debug_proxy_env() {
  local bypass="127.0.0.1,localhost,::1"
  LOCAL_DEBUG_PROXY_ENV=()
  LOCAL_DEBUG_SERVER_PROXY_ENV=()
  LOCAL_DEBUG_HAS_HTTP_PROXY=0

  add_local_debug_proxy_pair https_proxy HTTPS_PROXY
  add_local_debug_proxy_pair http_proxy HTTP_PROXY
  add_local_debug_proxy_pair all_proxy ALL_PROXY
  [[ -z "${no_proxy:-}" ]] || bypass="$bypass,$no_proxy"
  [[ -z "${NO_PROXY:-}" || "${NO_PROXY:-}" == "${no_proxy:-}" ]] || bypass="$bypass,$NO_PROXY"
  LOCAL_DEBUG_PROXY_ENV+=("no_proxy=$bypass" "NO_PROXY=$bypass")

  if [[ "$LOCAL_DEBUG_HAS_HTTP_PROXY" -eq 1 ]]; then
    LOCAL_DEBUG_SERVER_PROXY_ENV=("${LOCAL_DEBUG_PROXY_ENV[@]}" "NODE_USE_ENV_PROXY=1")
  fi
}
