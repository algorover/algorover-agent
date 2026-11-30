# Failure diagnosis

Use this when the user asks why something failed, pastes an error, a `job_`, `req_` or
`diag_` reference or a run ID, or reports that a strategy stopped or places no orders.
Diagnosis is read-only: never start, stop, retry, repair, cancel orders or close positions
as part of it.

1. Install, update or startup problems, or Host tools unavailable: call
   `algorover_runtime_diagnose` (works without a running Runtime). Its text includes the
   current phase, download progress, last error and recent redacted log lines; while an
   install is still pending, `algorover_runtime_status` text has the same progress.
   These install/startup failures have a fixed explanation; name the matching one before
   anything else, quoting `cause` and `step` exactly as the diagnostics text gives them:
   - `message=node_version_unsupported`: the Node that runs this plugin is too old
     (`node_version` versus `node_required`). Ask the user to install the current Node.js
     LTS (18 or newer) from nodejs.org and restart Codex; nothing else works until then.
   - `channel_unavailable` whose `detail:` line has a certificate `cause`
     (`DEPTH_ZERO_SELF_SIGNED_CERT`, `SELF_SIGNED_CERT_IN_CHAIN`, `UNABLE_TO_VERIFY_LEAF_SIGNATURE`,
     `UNABLE_TO_GET_ISSUER_CERT_LOCALLY`, `CERT_HAS_EXPIRED`, `ERR_SSL_WRONG_VERSION_NUMBER`):
     security software or a corporate gateway intercepts HTTPS. Ask the user to turn off its
     HTTPS scanning or allow-list the download host, then retry.
   - `channel_unavailable` with any other `cause` (`UND_ERR_CONNECT_TIMEOUT`, `ECONNRESET`,
     `ENOTFOUND`, `ECONNREFUSED`, `REDIRECT`): the installer could not reach the download
     source directly. It never uses a system proxy, so with `system_proxy=enabled` ask the
     user to switch the proxy/VPN to TUN or global mode and retry; otherwise ask them to
     change network or turn on a VPN in TUN/global mode. Without a `detail:` line, ask for
     `algorover_runtime_diagnose` output before guessing.
   - `windows_long_paths_blocked`: Windows long path support is off, and the program that
     turns it on (`reg.exe`) was not allowed to start: security software or this
     assistant's own command restrictions block it. Calling the tool again cannot
     succeed, so do not retry, and do not look for another way to edit the registry. Ask
     the user to do one of these, then call `algorover_runtime_start` once:
     open an administrator terminal themselves (outside the assistant) and run the
     `reg add … LongPathsEnabled … /d 1 /f` command exactly as the diagnostics text prints
     it; or allow `reg.exe` in the security settings that blocked it.
   - `windows_long_paths_denied`: the Windows administrator prompt for long path support
     was cancelled or did not appear. Ask the user to start again and choose OK, then Yes;
     one retry after they agree, not repeated attempts.
   None of these come from an older installation or a previous product name; do not send
   the user to delete old directories.
2. Everything else: search the `diagnostics` toolkit and execute
   `diagnostics.failure.explain` with the reference. Without one, execute
   `diagnostics.failure.list` first and let the user pick if several failures match.
3. Report, in the user's language:
   - **Where it failed**: kind, phase and time from `subject`.
   - **Cause**: `matches` with `owner_classified` confidence are established by the owner;
     `pattern_match` is a likely cause from log text. Quote at most two evidence lines.
     With no match, state `unclassified` and summarize the strongest evidence lines
     yourself, labelled as your inference.
   - **Trading effect**: repeat `effect_guidance`. For `unknown`, tell the user to check
     orders, fills and positions on the exchange before any new action.
   - **What to do** and **how to verify**: the match `actions` and `verify`.
   - **Missing evidence**: translate `gaps` (for example `diagnostic_id_not_written_to_log`
     means the error ID has no log entry yet; `unclassified` means no known signature).
4. When the cause may be the exchange API key (a trading state offers `test_credentials`,
   or the failure is a connection, authentication or starting-capital error), execute
   `credentials.test` with that account's `venue` and `mode`. It only reads the account and
   logs in to the private stream; report its `result`, the failed step's `venue_code` and
   what to change. A `result` of `ok` with `warnings` means the exchange answered but the
   account cannot start a strategy yet: report the warnings, do not call the credentials
   fine. On Hyperliquid the address must be the main account, not an agent wallet's. Never
   ask the user to paste keys to test them.
5. Never present a guess as the cause, never ask for API keys or tokens, and never tell the
   user to edit or delete AlgoRover state files. If the user wants support, give them the
   reference IDs and the evidence lines, which are already redacted.

The `incident` card shows one failure or the recent ones ([In-chat cards](chat-cards.md)).
Retrying a job, changing credentials, restarting an engine, cancelling orders, stopping a
strategy or closing a position is a separate request with its own confirmation:
[Runtime and Dashboard](runtime.md) · [Accounts](accounts.md) ·
[Trading actions](trading-actions.md).
