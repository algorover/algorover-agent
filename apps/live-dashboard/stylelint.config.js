export default {
  extends: ["stylelint-config-standard-scss"],
  rules: {
    "alpha-value-notation": "number",
    "at-rule-no-unknown": null,
    "color-function-alias-notation": null,
    "color-function-notation": "legacy",
    "custom-property-empty-line-before": null,
    "custom-property-pattern": null,
    "hue-degree-notation": null,
    "lightness-notation": null,
    "media-feature-range-notation": null,
    "rule-empty-line-before": null,
    "selector-class-pattern": null,
    "scss/at-rule-no-unknown": [true, { ignoreAtRules: ["apply", "layer", "tailwind", "theme"] }],
    "value-keyword-case": null,
  },
}
