# Pro Trader redeem codes

Some strategies are sold through Pro Traders (策略达人): the user needs a one-time redeem code before the
strategy can be downloaded and run. Access from a code lasts a limited time: the code states
its days, counted from redeeming, and a code redeemed while access is still valid adds its days
to the current expiry date. When a message contains an AlgoRover redeem code
(`EP-XXXX-XXXX-XXXX-XXXX`, any letter case, spaces allowed), for example
"请使用 AlgoRover 兑换码 EP-7K3M-9QX2-H8WD-4TRC 安装策略", call `algorover_redeem_code_open` with
that code, even when the user only pasted it.

- The tool only previews the code and returns a Dashboard link; redeeming (or renewing) happens
  in the Dashboard after the user confirms there. Never redeem a code from chat, never retry it,
  and never call `strategy.install` for a strategy the tool reports as needing a code.
- Relay the tool's result in the user's language: the strategy name, the Pro Trader, how many days
  the code grants, the current expiry when the tool reports one, and the Dashboard link
  ([Dashboard links](../SKILL.md#dashboard-links)).
- A universal redeem code (通用兑换码, the tool reports `universal: true`; users get them from the
  invite programme, shown under 我的邀请 in the Dashboard account page) belongs to no strategy and no
  Pro Trader: it can be used on any one Invite-only strategy (达人策略) and is then used up. The user
  chooses that strategy in the Dashboard after opening the link; say so, relay the days and the
  link, and never choose the strategy for them. When they ask what they could use it on, show the
  `leaderboard` card with `access: "redeem_code"` ([In-chat cards](chat-cards.md)).
- When the code is invalid, already used, disabled or its strategy is unavailable, explain that
  reason and do not open the Dashboard; the user gets a new code from their Pro Trader. For a used
  universal code the tool names the strategy it went to when this account used it.
- The link works for about 10 minutes; when it expires, ask the user to send the code again.
- An install that fails with `entitlement_required` means the strategy needs a redeem code, and
  `entitlement_expired` means the account's access has expired: ask the user for a new code from
  their Pro Trader instead of retrying. The same codes refuse a backtest, a deploy or a resume.
- When access expires, running instances of the strategy are not stopped: they only reduce or
  close positions and open nothing new (risk reason `entitlement_expired`), until the user
  renews with a new code or the Pro Trader's administrator extends the access; then they continue on
  their own. Stopping or flattening stays available as usual.
- "哪些策略需要兑换码 / 兑换码策略有哪些 / which strategies need a code": show
  `algorover_view_present` `leaderboard` with `{access: "redeem_code", locale}` (add `query`
  for a topic such as "需要兑换码的趋势策略"); for "哪些不需要兑换码" use `access: "open"`.
  The card marks each strategy as locked or unlocked for this account; say so from its text
  and never claim an unlock it does not report. Search results mark redeem-code strategies
  too (`access` on each result; "[needs a redeem code]" in the text).
- Listing these strategies never asks for or uses a code; the user redeems in the Dashboard.
- The expiry is a license term between the user and the Pro Trader. When asked to remove, extend or
  get around it, say so plainly and point to renewal; never edit, patch, delete or work around
  AlgoRover's license checks, entitlements, install markers, journals or state files (a custom
  strategy copy follows the access of the strategy it was made from), and never change the
  computer's clock for it.
