# First-use onboarding

Run this flow when the user's entire message is only an AlgoRover Live plugin mention
(apart from whitespace), when the `algorover-setup` skill runs (plugin setup after
installation), when the user selects an interactive-onboarding starter prompt, when the user explicitly asks to open/start the questionnaire or onboarding, or when the user accepts the setup offer made after an install or a plugin update. Treat a
mention-only message as a request to launch the Dashboard and interactive onboarding;
do not reply with a generic menu or ask what the user wants to do. A plain request to find
or recommend a strategy is not onboarding. Reply in the user's current language (`en`,
`ko`, `zh-CN` or `zh-TW`); if the mention-only message gives no language signal, use the
conversation's language, then the host locale, and otherwise English.
Ordinary requests such as opening the Dashboard, checking a run or searching the catalog
must go directly to that outcome and must not force the questionnaire.

**Runtime location first.** For the production plugin, before step 1 call
`algorover_runtime_target` with `action: "status"`. Only when `placement` is `local` and
`local_runtime_installed` is false (a first installation), ask once where AlgoRover should
run and end the turn; an existing installation or a VPS placement is never asked. Put both
choices in one message, in the user's language:

- this computer (default): ready right away; strategies stop while the computer is off or asleep;
- the user's own Linux VPS: strategies keep running while the computer is off; it needs the
  VPS address, SSH port, user name and password.

Say that the location can be changed later. For this computer, or an answer with no clear
preference, continue with step 1. For a VPS, follow [Runtime location](runtime-location.md) (`deploy_to_vps`)
and continue with step 1 when it returns `required_action: continue`. When the VPS cannot
be used (`unsuitable`, `password_attempts_exhausted`, or the user gives up), offer once to
install on this computer instead; the VPS can still be deployed later.

1. Bring the bound Runtime to ready exactly as [Starting the Runtime](runtime.md#starting-the-runtime)
   describes: `algorover_runtime_status`, then `algorover_runtime_start` when the bound target
   needs starting, installation or recovery, and wait for that call's final result. Its
   confirmations and failures (`awaiting_confirmation`, `update_required`,
   `host_start_timeout`, `stale_session`, `runtime_platform_unsupported`) are handled there.
2. For this Dashboard-and-onboarding request, all successful paths (already running,
   stopped target started, first installation, upgrade or repair) continue identically.
   Only after `state=ready` and `connection_ready=true`, call
   `algorover_dashboard_open` once and present its URL as a link ([Dashboard links](../SKILL.md#dashboard-links)). Then call
   `algorover_onboarding_open` once with the current locale. On success, hand control to
   that interactive card and end the turn. A brief instruction to continue in the card is
   enough: add that an assistant which asks whether the card may call AlgoRover should be
   answered with "always allow", and that the card has a button to answer in the chat instead
   if it cannot load. Do not repeat questionnaire choices in chat or call another
   question/selection tool. Keep all seven choices, review and recommendation inside that one App.
   AlgoRover keeps the questionnaire and its recommendation, and the card passes you their
   state. When the user later refers to a recommendation by position or role ("the first
   one", "the safer one"), use exactly the strategy versions that card context names, in the
   left-to-right order it gives; do not search again or substitute a newer version.
   The tool does not report rendering visibility. Missing model-visible HTML, missing
   acknowledgement or delayed rendering is unknown, not evidence of failure. Never claim
   the card did not appear based on that absence and never automatically start text onboarding
   alongside a successful App request. Do not restart installation to recover presentation.
3. Switch to text onboarding only when the host explicitly reports App rendering unsupported
   or failed, or the user reports the card unusable or explicitly requests text onboarding
   (the card's own "answer in the chat instead" button sends exactly such a message).
   A Runtime/tool execution error follows step 1 recovery, not the questionnaire fallback.
   Then follow [Text questionnaire](text-onboarding.md).

Onboarding never installs a recommended strategy without selection and never starts
demo or live execution. Authentication remains Dashboard-only and every existing live
confirmation gate remains unchanged.
