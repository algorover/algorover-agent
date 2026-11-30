import assert from "node:assert/strict";
import { readdir, readFile } from "node:fs/promises";
import { test } from "vitest";

const root = new URL("../", import.meta.url);
const read = (path: string) => readFile(new URL(path, root), "utf8");

async function sources(directory: URL): Promise<Array<[string, string]>> {
  const found: Array<[string, string]> = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = new URL(entry.isDirectory() ? `${entry.name}/` : entry.name, directory);
    if (entry.isDirectory()) found.push(...await sources(path));
    else if (/\.(ts|tsx)$/.test(entry.name)) found.push([path.pathname, await readFile(path, "utf8")]);
  }
  return found;
}

test("onboarding renders the Host-owned view and asks only for named actions", async () => {
  const model = await read("src/model/onboarding.ts");
  const recommendation = await read("src/model/recommendation.ts");
  const view = await read("src/views/onboarding/OnboardingCard.tsx");
  for (const field of ["profit_style", "holding_period", "pain_point", "max_drawdown_pct", "trading_mode", "allocation_band", "universe"]) assert.match(model, new RegExp(field));
  // The Host validates answers and runs the recommendation; the card cannot submit one (ADR 0020).
  assert.match(view, /algorover_view_get/);
  assert.match(view, /algorover_view_act/);
  assert.doesNotMatch(view, /algorover_strategy_recommend|questionnaire_version/);
  // The recommendation cards and failure words are the shared ones Dashboard shows (ADR 0021).
  assert.match(view, /RecommendationCard/);
  assert.match(view, /recommendationErrorLabel/);
  assert.match(view, /from "@algorover\/ui-kit"/);
  assert.match(view, /updateModelContext/);
  assert.match(recommendation, /content_sha256/);
  assert.match(view, /DashboardAction/);
});

test("cards keep no state of their own: the Host is the only copy (ADR 0020)", async () => {
  const files = await sources(new URL("src/", root));
  assert.ok(files.length >= 14);
  for (const [name, text] of files) {
    assert.doesNotMatch(text, /localStorage|sessionStorage|indexedDB|widgetState|setWidgetState/, name);
    assert.doesNotMatch(text, /innerHTML|dangerouslySetInnerHTML|eval\(/, name);
  }
});

test("presented cards reach the Host only through their view: no operation, no confirmation call of their own (ADR 0022)", async () => {
  const files = (await sources(new URL("src/", root))).filter(([name]) => name.includes("views/view/") || name.endsWith("useHostView.ts"));
  assert.ok(files.length >= 9);
  const calls = new Set(files.flatMap(([, text]) => [...text.matchAll(/"(algorover_[a-z_]+)"/g)].map((match) => match[1])));
  assert.deepEqual([...calls].sort(), ["algorover_view_act", "algorover_view_get"]);
  // A stop is the user's click on the Host's own confirmation, asked for by name.
  const monitor = files.find(([name]) => name.endsWith("MonitorCard.tsx"))?.[1] ?? "";
  assert.match(monitor, /handle\.act\("stop_request"/);
  assert.match(monitor, /handle\.act\("stop_confirm"\)/);
});

test("desktop onboarding keeps comfortable horizontal spacing with a compact mobile fallback", async () => {
  const style = await read("src/views/onboarding/style.css");
  assert.match(style, /padding:\s*18px 24px 22px/);
  assert.match(style, /@media \(max-width: 720px\)[\s\S]*padding:\s*12px/);
});

test("confirmation reads the Host state on mount and submits only the hidden binding identity", async () => {
  const view = await read("src/views/confirmation/ConfirmationCard.tsx");
  assert.match(view, /algorover_result_state/);
  assert.match(view, /action: "read"/);
  assert.match(view, /action: "submit"/);
  assert.match(view, /binding_id: meta\.binding_id/);
  assert.match(view, /updateModelContext/);
});

test("a trading start confirmation lists the frozen prepared intent through the shared facts", async () => {
  const view = await read("src/views/confirmation/ConfirmationCard.tsx");
  const style = await read("src/views/confirmation/style.css");
  assert.match(view, /preparedIntentOf\(meta\?\.details\)/);
  assert.match(view, /preparedIntentFacts\(/);
  // The card does not show after-restart behaviour or the confirmation deadline as strategy facts.
  assert.doesNotMatch(view, /After a restart|Confirm before/);
  assert.match(style, /\.facts\{/);
  assert.match(style, /\.notice\{/);
});

test("strategy search results explain owner matches and expose Dashboard evidence", async () => {
  const model = await read("src/model/search-results.ts");
  const dashboardModel = await read("src/model/dashboard.ts");
  const dashboardAction = await read("src/components/DashboardAction.tsx");
  const view = await read("src/views/search-results/SearchResultsCard.tsx");
  const style = await read("src/views/search-results/style.css");
  const bridge = await read("src/bridge/host.ts");
  assert.match(view, /strategies\.map/);
  assert.match(view, /content_sha256/);
  assert.match(view, /DashboardAction/);
  assert.match(view, /dashboard_host_ready/);
  assert.match(view, /message: capabilities\?\.message/);
  assert.match(dashboardAction, /algorover_dashboard_open/);
  assert.match(dashboardAction, /canCallServerTools\(host\)/);
  assert.match(bridge, /openExternalLink/);
  assert.match(bridge, /openDashboardLink/);
  assert.match(bridge, /dashboard_conversation_link_sent/);
  assert.match(bridge, /sendUserMessage/);
  assert.match(dashboardAction, /appLog/);
  for (const event of ["dashboard_click", "dashboard_tool_result", "dashboard_navigation_ready", "dashboard_open_link_result", "dashboard_action_failed"]) {
    assert.match(dashboardAction, new RegExp(event));
  }
  for (const event of ["dashboard_open_intent", "dashboard_open_intent_result"]) assert.match(bridge, new RegExp(event));
  assert.doesNotMatch(bridge, /dashboard_fallback/);
  assert.doesNotMatch(dashboardAction, /dashboard-fallback|copy\.fallback|fallback\.href/);
  assert.match(dashboardAction, /navigationFailed/);
  assert.match(dashboardModel, /parseDashboardOpenUrl/);
  assert.match(dashboardModel, /dashboardNavigationUrl/);
  assert.match(dashboardModel, /dashboardNavigationResult/);
  assert.match(dashboardAction, /openDashboardLink/);
  assert.match(dashboardAction, /canSendMessage/);
  assert.doesNotMatch(style, /dashboard-fallback/);
  assert.match(bridge, /protocol_params: \["url"\]/);
  assert.match(style, /strategy-card/);
  assert.match(style, /dashboard-action/);
  assert.match(view, /metric-strip/);
  assert.doesNotMatch(view, /query_interpretation|match_reasons|fallbacks|degraded|dense_rank/);
  assert.match(view, /historyHint/);
  assert.match(view, /request\.limit === 1/);
  assert.match(view, /strategies\.slice\(0, envelope\.request\.limit\)/);
  assert.match(style, /metric-strip/);
  assert.doesNotMatch(view, /slice\(0,\s*3\)|sendUserMessage|showMore|expanded/);
  assert.doesNotMatch(style, /chart-grid|chart-fill|more-action/);
  assert.match(model, /parseSearchEnvelope/);
});
