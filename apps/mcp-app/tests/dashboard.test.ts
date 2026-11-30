import assert from "node:assert/strict";
import { test } from "vitest";

async function dashboardModel() {
  return import("../src/model/dashboard");
}

async function dashboardTargetParser(source: URL) {
  return import(/* @vite-ignore */ source.pathname);
}

const targetHash = `#/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`;

test("Dashboard navigation returns the exact versioned deep link", async () => {
  const { dashboardNavigationUrl } = await dashboardModel();
  const value = {
    outcomes: [{
      operation_id: "dashboard.open",
      status: "completed",
      output: { url: `http://127.0.0.1:19797${targetHash}` },
    }],
  };
  assert.equal(
    dashboardNavigationUrl(value),
    `http://127.0.0.1:19797/${targetHash}`,
  );
});

test("Dashboard navigation accepts the exact strategy or a Live page, and nothing else", async () => {
  const { dashboardNavigationResult } = await dashboardModel();
  const envelope = (url: string) => ({
    outcomes: [{ operation_id: "dashboard.open", status: "completed", output: { url, profile: "live" } }],
  });
  assert.deepEqual(dashboardNavigationResult(envelope(`http://127.0.0.1:9797/${targetHash}`)),
    { code: "ok", url: `http://127.0.0.1:9797/${targetHash}`, profile: "live" });
  // Presented cards also open a Live page (ADR 0022).
  for (const hash of ["#/strategies", "#/live",
    "#/_target/v1/trading-account/GATEIO/live", "#/_target/v1/trading-account/GATEIO/demo/si_abc123"]) {
    assert.equal(dashboardNavigationResult(envelope(`http://127.0.0.1:9797/${hash}`)).code, "ok", hash);
  }
  // No sign-in link any more (ADR 0015), and nothing else.
  for (const hash of [`#launch=${"T".repeat(43)}&next=/_target/v1/strategy/trend-alpha/1.2.3/${"a".repeat(64)}`,
    "#/account", "#/tasks", `#/_target/v1/task/view_${"0".repeat(32)}`, "", "#/_target/v1/trading-account/gateio/live",
    "#/_target/v1/trading-account/GATEIO/paper", "#/_target/v1/trading-account/GATEIO/live/job_1"]) {
    assert.equal(dashboardNavigationResult(envelope(`http://127.0.0.1:9797/${hash}`)).code, "dashboard_result_invalid", hash);
  }
});

test("Dashboard navigation rejects untrusted URLs", async () => {
  const { dashboardNavigationResult, dashboardNavigationUrl } = await dashboardModel();
  const envelope = (url: string): { outcomes: Array<{ operation_id: string; status: string; output: Record<string, unknown> }> } => ({
    outcomes: [{ operation_id: "dashboard.open", status: "completed", output: { url } }],
  });
  assert.equal(dashboardNavigationUrl(envelope(`https://example.com${targetHash}`)), null);
  assert.equal(dashboardNavigationUrl(envelope(`http://127.0.0.1:19797/api/config${targetHash}`)), null);
  assert.equal(dashboardNavigationUrl(envelope(`http://127.0.0.1:19797#/_target/v1/strategy/trend-alpha/latest/${"a".repeat(64)}`)), null);
  assert.deepEqual(
    dashboardNavigationResult(envelope(`http://127.0.0.1:19797${targetHash}`)),
    { code: "ok", url: `http://127.0.0.1:19797/${targetHash}`, profile: null },
  );

  const profiled = envelope(`http://127.0.0.1:19797${targetHash}`);
  profiled.outcomes[0].output.profile = "live";
  assert.equal(dashboardNavigationResult(profiled).profile, "live");
});

test("the final navigation URL is consumed by the Live Dashboard", async () => {
  const { dashboardNavigationUrl } = await dashboardModel();
  const live = await dashboardTargetParser(new URL("../../live-dashboard/src/app/handoff.ts", import.meta.url));
  const contentSha256 = "b".repeat(64);
  const hash = `#/_target/v1/strategy/trend-alpha/1.2.3%2Bbuild.7/${contentSha256}`;
  const value = {
    outcomes: [{
      operation_id: "dashboard.open",
      status: "completed",
      output: { url: `http://127.0.0.1:19797${hash}` },
    }],
  };
  const navigation = dashboardNavigationUrl(value);
  assert.ok(navigation);
  const url = new URL(navigation);
  assert.equal(url.search, "");
  const target = {
    kind: "strategy",
    slug: "trend-alpha",
    version: "1.2.3+build.7",
    content_sha256: contentSha256,
  };
  assert.deepEqual(live.strategyTargetFromHash(url.hash), target);
});
