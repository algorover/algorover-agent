// Mirrors the Registry strategy taxonomy contract owned by algorover-server (strategy-taxonomy.v1.json); update it when that contract changes.

export const questionnaireVersions = [
  "2.0",
  "3.0"
] as const
export type QuestionnaireVersion = typeof questionnaireVersions[number]
export const questionKeys = [
  "profit_style",
  "holding_period",
  "pain_point",
  "max_drawdown_pct",
  "trading_mode",
  "allocation_band",
  "universe"
] as const
export type QuestionKey = typeof questionKeys[number]
export const questionValues = {
  "profit_style": [
    "trend",
    "reversal",
    "relative_value"
  ],
  "holding_period": [
    "intraday",
    "multi_day",
    "multi_week"
  ],
  "pain_point": [
    "loss_streak",
    "inactivity",
    "tail_loss"
  ],
  "max_drawdown_pct": [
    5,
    15,
    20
  ],
  "trading_mode": [
    "long_only_no_leverage",
    "long_short_low_leverage",
    "long_short_high_leverage"
  ],
  "allocation_band": [
    "under_25k",
    "25k_100k",
    "over_100k"
  ],
  "universe": [
    "majors",
    "altcoins",
    "any"
  ]
} as const satisfies Record<QuestionKey, readonly (string | number)[]>
