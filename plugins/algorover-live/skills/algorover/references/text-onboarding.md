# Text questionnaire

The textual fallback of [First-use onboarding](first-use.md). Enter it only when that flow's
step 3 allows it: the host explicitly reports App rendering unsupported or failed, or the user
reports the card unusable or explicitly requests text onboarding. A successful interactive
card stays in control, and a Runtime or tool execution error follows
[Runtime recovery](runtime.md#starting-the-runtime) instead.

Apply the **one-question turn boundary**
as the formal fallback. The internal field order is `profit_style`,
`holding_period`, `pain_point`, `max_drawdown_pct`, `trading_mode`, `allocation_band`,
`universe`. Ask only the first unanswered field, with only that field's choices, and end
the assistant turn immediately. Never display the complete questionnaire, a numbered
checklist, future questions, future choices or a request for multiple answers. Do not
even preview what comes next.

The seven fields and their accepted values (word each choice in the user's language; submit
the value exactly as written here):

| Field | Values |
| --- | --- |
| `profit_style` | `trend`, `reversal`, `relative_value` |
| `holding_period` | `intraday`, `multi_day`, `multi_week` |
| `pain_point` | `loss_streak`, `inactivity`, `tail_loss` |
| `max_drawdown_pct` | `5`, `15`, `20` |
| `trading_mode` | `long_only_no_leverage`, `long_short_low_leverage`, `long_short_high_leverage` |
| `allocation_band` | `under_25k`, `25k_100k`, `over_100k` |
| `universe` | `majors`, `altcoins`, `any` |

1. On the user's next message, retain every valid supplied answer and ask only the next
   unanswered field, then end the turn immediately again. If the current answer is invalid
   or ambiguous, clarify only the same field and end the turn; do not advance or expose any
   later field. A message that already contains valid answers may fill them silently, but
   the response still asks at most one unanswered field.
2. After the last answer, use a separate assistant turn to summarize the selected values
   and ask only for explicit confirmation. Do not combine that confirmation request with
   another question and do not call recommendation before confirmation.
3. Only in this explicitly requested textual onboarding fallback, call the hidden fallback
   handler `algorover_strategy_recommend` once with `questionnaire_version="2.0"`, the seven
   confirmed values and the matching locale. Present exactly the three owner-ranked choices:
   best fit, relatively steadier and more aggressive, preserving versions, evidence,
   trade-offs and warnings.

The user selects any installation or deployment separately. Authentication takes place in the
Dashboard.
