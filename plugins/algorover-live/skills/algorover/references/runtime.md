# Runtime and Dashboard

The Runtime runs strategies and backtests. The Dashboard is where the user signs in, changes
settings and inspects results. Use only the target plugin's lifecycle tools
(`algorover_runtime_status`, `algorover_runtime_start`, `algorover_runtime_update`,
`algorover_runtime_repair`, `algorover_runtime_diagnose`); see **Confirm the target plugin
first** in the [router](../SKILL.md).

## Opening the Dashboard

For “open”, “start” or “launch AlgoRover”, ensure the Runtime is ready, then open the
Dashboard; never spawn a legacy Dashboard directly.

1. Call `algorover_runtime_status`. When the bound target needs starting, installation, an
   update or recovery, follow **Starting the Runtime** below.
2. Only after `state=ready` with `connection_ready=true` for the target plugin and environment,
   call `algorover_dashboard_open` once. Check `structuredContent.identity`; with
   `message=environment_mismatch` the link must not be used.
3. Present the URL as a link ([Dashboard links](../SKILL.md#dashboard-links)) and report the
   environment, the Runtime version and where it runs ([Runtime location](runtime-location.md)).

A general open request opens only the Dashboard. Pass the `target` when the user asks for a
particular strategy, custom strategy, account or job. A request for the status alone reports
the plugin identity, version, location and state (with the phase, download progress or last
error when there is one) and starts nothing. For an explicit update or repair request use
`algorover_runtime_update` or `algorover_runtime_repair`.

## Starting the Runtime

Call `algorover_runtime_status`, then `algorover_runtime_start` when the bound target
needs starting, installation or recovery. Let the script decide whether to reuse,
start, prepare or resume; do not infer process liveness from stored job states or
historical lifecycle phases and do not assemble alternative shell recovery commands.
Before a call that installs for the first time (`state=not_installed`), tell the user in one
sentence that it downloads a few hundred MB and can take several minutes with nothing
appearing in the chat meanwhile.
Wait for the original call's final result; yielded/running is not completed. If the
script reports `runtime_operation_pending`, wait on that call or query status with
bounded backoff, without parallel open calls or duplicate installations. Status text
includes the current state, required action, phase, download progress, last error and recent log lines.
When `state=update_required`, call `algorover_runtime_start`; that start upgrades to the
plugin-bound release. `previous_lifecycle`, including an earlier `host_start_timeout`, belongs
to the previous release. Do not diagnose or restart that old Host before this start.
When `state=awaiting_confirmation`, show `switch.jobs` and ask once: “暂不切换”
(`defer`) or “暂停并继续升级” (`stop_and_continue`), translated into the user's
language. A `kind: "trading"` entry means running strategies pause during the switch
(positions and orders stay as they are) and resume automatically once the new version
is ready. Other entries are trading tasks of the previous version; they are stopped
keeping their positions, which does not cancel orders or close positions, and the new
version lists what it finds on the exchange for the user to take over or close.
Submit the chosen action to the same lifecycle tool with the returned `operation_id`
and `snapshot_digest`; never invent or reuse a changed snapshot. This choice
authorizes only the listed pause or stop, not an orders/positions review. A refreshed
snapshot requires a fresh choice. On `deferred`, end this target
startup request and leave the old environment alone; do not open old onboarding as
target success. Report other failures and their script-provided recovery action.
For `stale_session`, reload the plugin session. A lower version number is not stale: `algorover_runtime_start` installs this plugin's bound release.
If its message is `runtime_platform_unsupported`, this plugin release has no Runtime for the user's operating system and CPU yet: say so, do not retry, repair or reload, and suggest updating the plugin after a release for that platform.
For `host_start_timeout`, tell the user that reloading or restarting Codex does not
restart the Host. The Host is a separate sign-in task. Do not invent a shell command
to end it, and do not ask the user to end it in Task Scheduler. Call
`algorover_runtime_start` again: that start ends a Host task that is still occupying
the slot, then starts the current Runtime. If the same timeout returns, report it.

## Upgrade recovery

This plugin's bound release replaces the installed Runtime even when its version number is lower. An interrupted switch of that same release still resumes forward. Trading runs in the separate local trading service, which
the upgrade drains (instances keep their desired state and resume after the upgrade). Never
edit or delete trading service files, and never recommend repeated repair to clear a
failure; inspect `trading.service.status` and the diagnostics operations instead.

## Install and startup failures

`node_version_unsupported`, `channel_unavailable`, `windows_long_paths_blocked`,
`windows_long_paths_denied` and other install, update or startup problems are explained in
step 1 of [Failure diagnosis](diagnostics.md), from `algorover_runtime_diagnose`.

A start that fails twice with the same message will fail a third time. Stop, explain the
message, and tell the user the one thing they have to do; “continue” from the user without
that step done is not a reason to call the tool again. Never work around a failed start by
running the plugin's scripts from a shell, editing the assistant's plugin or settings files,
or installing the plugin into another assistant.
