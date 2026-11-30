// @vitest-environment jsdom
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { renderNode } from "../../ui-kit/src/testing";
import type { CardHost, HostCapabilities, ToolResult } from "../src/bridge/host";
import { DashboardAction } from "../src/components/DashboardAction";
import { ActivitiesCard } from "../src/views/activities/ActivitiesCard";
import { ConfirmationCard } from "../src/views/confirmation/ConfirmationCard";
import { OnboardingCard, RECOMMENDING_POLL_MS } from "../src/views/onboarding/OnboardingCard";
import { SearchResultsCard } from "../src/views/search-results/SearchResultsCard";
import { ViewCard } from "../src/views/view/ViewCard";

// Every card scenario answers with what the Host really returned: tests/fixtures/host is produced
// and checked by the Host's test_card_fixtures.py, so this fake host cannot drift from the Host.
const fixtures = path.join(path.dirname(fileURLToPath(import.meta.url)), "fixtures");
const hostDirectory = path.join(fixtures, "host");
const used = new Set<string>();
const hostFixture = (name: string): ToolResult => {
  used.add(name);
  return JSON.parse(readFileSync(path.join(hostDirectory, `${name}.json`), "utf8")) as ToolResult;
};
const historical = (name: string): { structuredContent?: unknown; _meta?: Record<string, unknown> } =>
  JSON.parse(readFileSync(path.join(fixtures, name), "utf8"));

const VIEW_ID = "view_00000000000000000000000000000001";
const FORK_ID = "view_00000000000000000000000000000002";
const opened: ToolResult = {
  structuredContent: { schema: "algorover-strategy-onboarding-v1", profile: "live", locale: "zh-CN", questionnaire_version: "2.0", view_id: VIEW_ID },
  _meta: { "algorover/view": { view_id: VIEW_ID } },
};
// What the plugin answers a card call while the Runtime is stopped (it never starts it for a card).
const notRunning: ToolResult = { isError: true, structuredContent: { state: "stopped", message: "runtime_not_ready", connection_ready: false } };

type Answer = ToolResult | Error;
type Responder = (name: string, args: Record<string, unknown>) => Answer | Promise<Answer>;

class FakeHost implements CardHost {
  calls: Array<{ name: string; args: Record<string, unknown> }> = [];
  contexts: string[] = [];
  messages: string[] = [];
  constructor(
    private readonly respond: Responder,
    private readonly capabilities: HostCapabilities = { serverTools: {}, updateModelContext: {}, message: {}, openLinks: {} },
    private readonly locale = "zh-CN",
  ) {}
  async callServerTool({ name, arguments: args = {} }: { name: string; arguments?: Record<string, unknown> }): Promise<ToolResult> {
    this.calls.push({ name, args });
    const answer = await this.respond(name, args);
    if (answer instanceof Error) throw answer;
    return answer;
  }
  async updateModelContext({ content }: { content: Array<{ type: "text"; text: string }> }) {
    this.contexts.push(content.map((block) => block.text).join(""));
  }
  async sendMessage({ content }: { content: Array<{ type: "text"; text: string }> }) {
    this.messages.push(content.map((block) => block.text).join(""));
  }
  opened: string[] = [];
  /** What the host answers an open-link request; a host may refuse an address. */
  linkRefused = false;
  async openLink({ url }: { url: string }) { this.opened.push(url); return this.linkRefused ? { isError: true } : {}; }
  async sendLog() { return undefined; }
  getHostCapabilities() { return this.capabilities; }
  displayModes: string[] = [];
  requested: string[] = [];
  getHostContext() { return { locale: this.locale, availableDisplayModes: this.displayModes }; }
  async requestDisplayMode({ mode }: { mode: "inline" | "fullscreen" | "pip" }) { this.requested.push(mode); return { mode }; }
  getHostVersion() { return { name: "fake-host", version: "1" }; }
  toolCalls(name: string) { return this.calls.filter((call) => call.name === name); }
}

function script(answers: Record<string, Answer[]>): Responder {
  return (name) => {
    const queue = answers[name];
    if (!queue?.length) return new Error(`unexpected tool ${name}`);
    return queue.length > 1 ? queue.shift()! : queue[0];
  };
}

const mounted: Array<() => void> = [];
afterEach(() => {
  mounted.splice(0).forEach((unmount) => unmount());
  vi.useRealTimers();
});
function mount(node: ReactNode): HTMLElement {
  const rendered = renderNode(node);
  mounted.push(rendered.unmount);
  return rendered.container;
}
async function until(check: () => boolean, label: string): Promise<void> {
  for (let attempt = 0; attempt < 200; attempt += 1) {
    if (check()) return;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  throw new Error(`timed out waiting for: ${label}`);
}
async function settled(): Promise<void> {
  for (let frame = 0; frame < 2; frame += 1) await new Promise((resolve) => requestAnimationFrame(resolve));
  await new Promise((resolve) => setTimeout(resolve, 0));
}
const text = (container: HTMLElement) => container.textContent ?? "";
const button = (container: HTMLElement, label: string): HTMLButtonElement => {
  const found = [...container.querySelectorAll("button")].find((node) => node.textContent === label);
  if (!found) throw new Error(`no button "${label}" in: ${text(container)}`);
  return found;
};

describe("onboarding card", () => {
  it("comes back at the same question after a reload, without telling the model anything", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("view-answering-3")] }));
    const first = mount(<OnboardingCard host={host} toolInput={{ locale: "zh-CN" }} toolResult={opened} connectFailed={false} />);
    await until(() => text(first).includes("第 4 题，共 7 题"), "question 4");
    mounted.pop()?.();
    const again = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(again).includes("第 4 题，共 7 题"), "question 4 again");
    expect(host.toolCalls("algorover_view_get").map((call) => call.args)).toEqual([
      { view_id: VIEW_ID, kind: "onboarding" }, { view_id: VIEW_ID, kind: "onboarding" }]);
    await settled();
    expect(host.contexts).toEqual([]);
  });

  it("each answer is an action the Host applies, with the view's revision and a fresh action id", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("view-answering-0")], algorover_view_act: [hostFixture("view-answering-3")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("第 1 题，共 7 题"), "question 1");
    (card.querySelector("button.choice") as HTMLButtonElement).click();
    await until(() => text(card).includes("第 4 题"), "Host's answer applied");
    const [act] = host.toolCalls("algorover_view_act");
    expect(act.args).toMatchObject({ view_id: VIEW_ID, kind: "onboarding", expected_revision: 0, action: "answer", payload: { key: "profit_style", value: "trend" } });
    expect(act.args.action_id).toMatch(/^act_[0-9a-f]{24}$/);
  });

  it("tells the model the recommendation once, and withdraws it when the user starts over", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("view-review")],
      algorover_view_act: [hostFixture("view-recommended"), hostFixture("view-restarted")],
    }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("确认你的偏好"), "review");
    button(card, "确认并推荐").click();
    await until(() => card.querySelectorAll(".recommendation-card").length === 3 && host.contexts.length > 0, "three cards, told once");
    // The shared card, left to right: safer, best fit, more aggressive.
    expect([...card.querySelectorAll(".recommendation-role")].map((node) => node.textContent)).toEqual(["相对更稳", "最适合", "相对更进取"]);
    expect(card.querySelector(".recommendation-card-compact details.recommendation-more")).not.toBeNull();
    expect(host.contexts).toEqual(["AlgoRover 推荐结果（卡片从左到右）：1. 相对更稳 steady-beta@1.2.0；2. 最适合 trend-alpha@1.2.0；3. 相对更进取 fast-gamma@1.2.0。"]);
    button(card, "修改答案").click();
    await until(() => text(card).includes("第 1 题") && host.contexts.length === 2, "restarted and withdrawn");
    expect(host.contexts.at(-1)).toBe("");
  });

  it("opening a recommended strategy in Dashboard is recorded and told to the model", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("view-recommended")],
      algorover_dashboard_open: [{ structuredContent: { outcomes: [{ operation_id: "dashboard.open", status: "completed",
        output: { profile: "live", running: true, reused: true, url: `http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.0/${"a".repeat(64)}` } }] } }],
      algorover_view_act: [hostFixture("view-recommended-opened")],
    }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => card.querySelectorAll(".recommendation-card").length === 3, "cards");
    await settled();
    expect(host.contexts).toEqual([]);  // a reopened recommendation adds nothing
    const best = card.querySelector(".recommendation-card.role-best_fit") as HTMLElement;
    (best.querySelector("button.dashboard-action") as HTMLButtonElement).click();
    await until(() => host.contexts.length === 1, "context after opening");
    expect(host.toolCalls("algorover_view_act")[0].args).toMatchObject({ action: "dashboard_opened", payload: { slug: "trend-alpha", version: "1.2.0" } });
    expect(host.contexts[0]).toContain("已在 Dashboard 打开：trend-alpha@1.2.0。");
    expect(host.messages[0]).toBe(`Dashboard 已准备好，请点击打开：http://127.0.0.1:9797/#/_target/v1/strategy/trend-alpha/1.2.0/${"a".repeat(64)}`);
  });

  it("reads again while the Host computes the recommendation", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("view-recommending"), hostFixture("view-recommended")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await vi.waitFor(() => expect(text(card)).toContain("正在比较已发布策略证据"));
    await vi.advanceTimersByTimeAsync(RECOMMENDING_POLL_MS);
    await vi.waitFor(() => expect(card.querySelectorAll(".recommendation-card")).toHaveLength(3));
    expect(host.toolCalls("algorover_view_get")).toHaveLength(2);
  });

  it("a failed recommendation keeps the answers and goes back to the review", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("view-failed")], algorover_view_act: [hostFixture("view-review")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("推荐请求过于频繁，请稍后重试。"), "rate limited");
    button(card, "修改答案").click();
    await until(() => text(card).includes("确认你的偏好"), "back to review");
    expect(host.toolCalls("algorover_view_act")[0].args.action).toBe("review");
  });

  it("another conversation only looks, until the user continues there in its own copy", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("view-read-only")],
      algorover_view_act: [hostFixture("view-forked"), hostFixture("view-answering-3")],
    }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("此问卷属于原对话。"), "read-only");
    expect((card.querySelector("button.choice") as HTMLButtonElement).disabled).toBe(true);
    button(card, "在这里继续").click();
    await until(() => !text(card).includes("此问卷属于原对话。"), "forked");
    (card.querySelector("button.choice") as HTMLButtonElement).click();
    await until(() => host.toolCalls("algorover_view_act").length === 2, "answer in the fork");
    expect(host.toolCalls("algorover_view_act").map((call) => [call.args.action, call.args.view_id])).toEqual([["fork", VIEW_ID], ["answer", FORK_ID]]);
  });

  it.each([
    ["the Runtime is stopped (the card never starts it)", notRunning, "AlgoRover 未运行，请在对话中启动后再继续。"],
    ["Codex still runs an older plugin process", new Error("tool_not_found"), "AlgoRover 已更新，请重新加载 Codex 后继续本问卷。"],
    ["the Host forgot the view", new Error("view_unavailable"), "此问卷已失效，请在对话中重新打开问卷。"],
  ])("says so plainly when %s", async (_, answer, message) => {
    const host = new FakeHost(script({ algorover_view_get: [answer, hostFixture("view-answering-0")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes(message), message);
    const retry = [...card.querySelectorAll("button")].find((node) => node.textContent === "重试");
    if (answer === notRunning) {
      retry!.click();
      await until(() => text(card).includes("第 1 题"), "after retry");
    } else {
      expect(retry).toBeUndefined();
    }
  });

  it("says why the assistant refused the call and offers the same questions as text", async () => {
    const host = new FakeHost(script({ algorover_view_get: [new Error("bridge.callTool.toolMissing")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("暂时无法读取问卷。"), "read failed");
    expect(text(card)).toContain("详情：bridge.callTool.toolMissing");
    expect(button(card, "重试")).toBeTruthy();
    button(card, "改用文字问答").click();
    await until(() => host.messages.length === 1, "asked for text");
    expect(host.messages).toEqual(["问卷卡片在这里无法使用，请改用文字提问完成策略引导。"]);
    // Asked once: the button does not stay to send the request again.
    expect([...card.querySelectorAll("button")].some((node) => node.textContent === "改用文字问答")).toBe(false);
  });

  it("asks for permission when the assistant did not let the card call, then reads after it is given", async () => {
    const denied: ToolResult = { isError: true, content: [{ type: "text", text: "User denied UI tool call: algorover_view_get" }] };
    const host = new FakeHost(script({ algorover_view_get: [denied, hostFixture("view-answering-0")] }));
    const card = mount(<OnboardingCard host={host} toolInput={null} toolResult={opened} connectFailed={false} />);
    await until(() => text(card).includes("请在授权弹窗中选择“始终允许”"), "permission notice");
    button(card, "重试").click();
    await until(() => text(card).includes("第 1 题"), "after permission");
  });

  it("tells apart a questionnaire from before views, a phone with hidden results, and a stopped Runtime", async () => {
    const host = new FakeHost(script({}));
    const legacy = mount(<OnboardingCard host={host} toolInput={null} toolResult={historical("onboarding-open-before-view-state.json")} connectFailed={false} />);
    await until(() => text(legacy).includes("此问卷来自旧版 AlgoRover"), "legacy");
    const phone = mount(<OnboardingCard host={host} toolInput={null} toolResult={{ content: [{ type: "text", text: "[redacted]" }] }} connectFailed={false} />);
    await until(() => text(phone).includes("请在电脑上的 Codex 中继续此问卷。"), "remote");
    const stopped = mount(<OnboardingCard host={host} toolInput={null} toolResult={notRunning} connectFailed={false} />);
    await until(() => text(stopped).includes("AlgoRover 未运行"), "stopped");
    await settled();
    expect(host.calls).toEqual([]);
  });
});

describe("confirmation card", () => {
  const presented = () => hostFixture("confirmation-presented");

  it("shows the ordinary prepared dYdX demo confirmation with its public account", async () => {
    const wallet = `dydx1${"q".repeat(38)}`;
    const signer = `dydx1${"p".repeat(38)}`;
    const base = presented();
    const confirmation = base._meta?.["algorover/confirmation"] as Record<string, unknown>;
    const prepared = confirmation.details as { prepared: Record<string, unknown> };
    const result = { ...base, _meta: { ...base._meta, "algorover/confirmation": { ...confirmation,
      details: { kind: "trading_prepared_intent", prepared: { ...prepared.prepared, venue: "DYDX", mode: "demo",
        summary: { dydx_account: { wallet_address: wallet, signer_address: signer, subaccount: 0, private_key: "DO_NOT_RENDER_PRIVATE_KEY" } } } },
    } } };
    const host = new FakeHost(script({ algorover_result_state: [hostFixture("confirmation-available")] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={result} connectFailed={false} />);
    await until(() => text(card).includes("确认执行"), "confirmation state");
    expect(text(card)).toContain(wallet);
    expect(text(card)).toContain(signer);
    expect(text(card)).not.toContain("DO_NOT_RENDER_PRIVATE_KEY");
    expect(text(card)).not.toContain("指定子账户仅由 AlgoRover 操作");
    expect(text(card)).not.toContain("本次仅允许一笔市价单");
  });

  it("offers the exact frozen intent, confirms once, and tells the model the outcome", async () => {
    const host = new FakeHost(script({
      algorover_result_state: [hostFixture("confirmation-available"), hostFixture("confirmation-resolved")],
    }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await until(() => text(card).includes("确认执行"), "confirm button");
    // The shared facts (same words as the Dashboard dialog), and the live warning.
    const facts = Object.fromEntries([...card.querySelectorAll("dl.facts dt")].map((node) => [node.textContent, node.nextElementSibling?.textContent]));
    expect(facts).toMatchObject({ 策略: "Netting DCA 1.2.0", 交易所: "BINANCE", 模式: "实盘", 市场: "BTCUSDT Perp", 最大总敞口: "50%" });
    // Old confirmation records have no separate order multiplier field; the exchange leverage is not shown as the order multiplier.
    expect(facts).not.toHaveProperty("下单倍数");
    expect(facts).not.toHaveProperty("杠杆");
    expect(card.querySelector(".live-warning")?.textContent).toBe("这是实盘：将使用交易所里的真实资金。");
    expect(card.querySelector(".notice")?.textContent).toBe("无法读取 BINANCE 账户当前是单向还是双向。若与本策略要求不符，交易所会在下单时拒绝。");
    // Live: no local backtest shows no evidence line; the API key advice, and the user's own acknowledgement first.
    expect(facts).not.toHaveProperty("最近一次本地回测");
    expect(card.querySelector(".safety")?.textContent).toBe("请使用没有提现权限的交易所 API Key；AlgoRover 从不需要提现。");
    expect([...card.querySelectorAll(".badge")].map((node) => node.textContent)).toEqual(["3× 杠杆", "最大敞口 50%"]);
    expect([...card.querySelectorAll(".steps li")].map((node) => [node.textContent, node.className])).toEqual([["已准备", "done"], ["确认", "current"], ["运行", ""]]);
    expect(button(card, "确认执行").disabled).toBe(true);
    await settled();
    expect(host.contexts).toEqual([]);
    expect(host.toolCalls("algorover_result_state")).toHaveLength(1);  // the disabled button submitted nothing
    (card.querySelector(".ack input") as HTMLInputElement).click();
    await until(() => !button(card, "确认执行").disabled, "acknowledged");
    button(card, "确认执行").click();
    await until(() => text(card).includes("已执行") && host.contexts.length > 0, "resolved and told");
    const [read, submit] = host.toolCalls("algorover_result_state");
    expect(read.args).toMatchObject({ action: "read", binding: null });
    expect(submit.args).toMatchObject({ action: "submit", revision: 0, binding: { binding_id: "binding_00000000000000000000000000000001" } });
    expect(card.querySelector("button.primary")).toBeNull();
    expect(text(card)).toContain("编号：si_abcdefghijklmnopqrst");
    expect(host.contexts).toEqual(["AlgoRover 确认结果：Start prepared strategy 已执行。编号：si_abcdefghijklmnopqrst。"]);
  });

  it("an old card that already ran shows what happened, offers nothing and tells the model nothing", async () => {
    const host = new FakeHost(script({ algorover_result_state: [hostFixture("confirmation-resolved")] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await until(() => text(card).includes("已执行"), "resolved");
    await settled();
    expect(card.querySelector("button")).toBeNull();
    expect(host.contexts).toEqual([]);
  });

  it("a failed run shows its code", async () => {
    const host = new FakeHost(script({ algorover_result_state: [hostFixture("confirmation-failed")] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await until(() => text(card).includes("代码：instance_state_conflict"), "failure code");
    expect(text(card)).toContain("执行失败");
  });

  it("follows a submission that is still running", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const running = hostFixture("confirmation-available");
    const submitted = { ...running, structuredContent: { ...(running.structuredContent as object), state: "submitted", revision: 1 } };
    const host = new FakeHost(script({ algorover_result_state: [submitted, hostFixture("confirmation-resolved")] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await vi.waitFor(() => expect(text(card)).toContain("正在执行"));
    await vi.advanceTimersByTimeAsync(2_000);
    await vi.waitFor(() => expect(text(card)).toContain("已执行"));
  });

  it.each([
    ["the Host forgot it (expired, or before a Host restart)", new Error("result_unavailable"), "确认已过期或失效，请在对话中重新准备。"],
    ["the Runtime is stopped", notRunning, "AlgoRover 未运行，请在对话中启动后再查看。"],
    ["Codex still runs an older plugin process", new Error("tool_not_found"), "AlgoRover 已更新，请重新加载 Codex 后再使用本卡片。"],
  ])("never offers Confirm when %s", async (_, answer, message) => {
    const host = new FakeHost(script({ algorover_result_state: [answer] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await until(() => text(card).includes(message), message);
    expect([...card.querySelectorAll("button")].map((node) => node.textContent)).not.toContain("确认执行");
  });

  it("without hidden metadata it still shows the state, but cannot confirm", async () => {
    const host = new FakeHost(script({ algorover_result_state: [hostFixture("confirmation-available")] }));
    const withoutMeta = { structuredContent: presented().structuredContent };
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={withoutMeta} connectFailed={false} />);
    await until(() => text(card).includes("本卡片缺少确认数据"), "missing binding");
    expect([...card.querySelectorAll("button")].map((node) => node.textContent)).not.toContain("确认执行");
    const phone = mount(<ConfirmationCard host={host} toolInput={null} toolResult={{ content: [] }} connectFailed={false} />);
    await until(() => text(phone).includes("请在电脑上的 Codex 中查看此卡片。"), "remote");
  });

  it("speaks the host's language", async () => {
    const host = new FakeHost(script({ algorover_result_state: [hostFixture("confirmation-available")] }), undefined, "en-US");
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented()} connectFailed={false} />);
    await until(() => text(card).includes("Confirm exact intent"), "english");
    expect(text(card)).toContain("This is live trading");
  });
});

describe("stop confirmation card", () => {
  it("shows unknown for an incomplete empty stop review", async () => {
    const presented = hostFixture("confirmation-stop-presented");
    const meta = presented._meta?.["algorover/confirmation"] as { details: Record<string, unknown> };
    meta.details = { ...meta.details, complete: false, positions: [], open_orders: [] };
    const resultRef = (presented.structuredContent as { result_ref: string }).result_ref;
    const available = { structuredContent: { result_ref: resultRef, revision: 0, state: "available", snapshot: null, outcome: null, expires_at: "2099-01-01T00:00:00Z" } };
    const host = new FakeHost(script({ algorover_result_state: [available] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await until(() => text(card).includes("确认执行"), "incomplete confirmation");
    const facts = Object.fromEntries([...card.querySelectorAll("dl.facts dt")].map((node) => [node.textContent, node.nextElementSibling?.textContent]));
    expect(facts).toEqual({ 持仓: "未知", 挂单: "未知" });
  });

  it("shows what the stop keeps and the positions and orders it touches", async () => {
    const presented = hostFixture("confirmation-stop-presented");
    const resultRef = (presented.structuredContent as { result_ref: string }).result_ref;
    const available = { structuredContent: { result_ref: resultRef, revision: 0, state: "available", snapshot: null, outcome: null, expires_at: "2099-01-01T00:00:00Z" } };
    const host = new FakeHost(script({ algorover_result_state: [available] }));
    const card = mount(<ConfirmationCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await until(() => text(card).includes("确认执行"), "confirm");
    expect(card.querySelector(".summary")?.textContent).toContain("停止策略：不再下新单");
    const facts = Object.fromEntries([...card.querySelectorAll("dl.facts dt")].map((node) => [node.textContent, node.nextElementSibling?.textContent]));
    expect(facts).toEqual({ 持仓: "BTCUSDT Perp 多 0.01 · +10 USDT", 挂单: "BTCUSDT Perp 卖 limit 0.01 @ 65000 (只减仓)" });
    expect(button(card, "确认执行").disabled).toBe(false);  // keeping positions needs no live acknowledgement
    expect(card.querySelector(".ack")).toBeNull();
  });
});

describe("presented cards", () => {
  const show = (host: FakeHost, fixture: string) => mount(<ViewCard host={host} toolInput={null} toolResult={hostFixture(fixture)} connectFailed={false} />);
  const read = async (host: FakeHost) => {
    await until(() => host.toolCalls("algorover_view_get").length > 0, "first read");
    await settled();
  };

  it.each([
    ["DYDX", "demo", null, "未知"],
    ["DYDX", "demo", { positions: [], stale: true, reconcile_healthy: true }, "未知"],
    ["DYDX", "demo", { positions: [], stale: false, reconcile_healthy: false }, "未知"],
    ["DYDX", "demo", { positions: [], stale: false, reconcile_healthy: true }, "无"],
    ["BINANCE", "demo", { positions: [], stale: true, reconcile_healthy: false }, "无"],
    ["DYDX", "live", { positions: [], stale: true, reconcile_healthy: false }, "无"],
  ])("shows the correct empty position status for %s %s", async (venue, mode, market, expected) => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    view.state = { ...view.state, venue, mode, market };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    const positionSection = [...card.querySelectorAll("section.group")].find((section) => section.querySelector("h2")?.textContent === "持仓");
    expect(positionSection?.querySelector("p.detail")?.textContent).toBe(expected);
  });

  it("shows a position's and an order's quantity with what it counts", async () => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    const unit = { kind: "contract", unit: "ETH", multiplier: "0.1" };
    view.state = { ...view.state,
      market: { positions: [{ instrument_id: "ETH-USDT-SWAP.OKX", side: "short", quantity: 514.75, quantity_unit: unit }], stale: false, reconcile_healthy: true },
      orders: [{ instrument_id: "ETH-USDT-SWAP.OKX", side: "buy", order_type: "limit", quantity: 10, price: 1800, quantity_unit: unit },
        { instrument_id: "BTCUSDT-PERP.BINANCE", side: "buy", order_type: "limit", quantity: 0.01, price: 60000, quantity_unit: null }] };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    const lines = [...card.querySelectorAll("section.group ul.rows:not(.events) li")].map((line) => line.textContent);
    expect(lines).toEqual(["ETH-USDT Swap short 51.475 ETH（514.75 张）", "ETH-USDT Swap buy limit 1 ETH（10 张） @ 1800",
      "BTCUSDT Perp buy limit 0.01 @ 60000"]);
  });

  it("names the restricted markets of a basket instead of calling the whole strategy reduce-only", async () => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    const instruments = ["BTC", "ETH", "SOL"].map((coin) => `${coin}USDT-PERP.BINANCE`);
    const instance = view.state.instance as Record<string, unknown>;
    view.state = { ...view.state, instance: { ...instance, instruments, risk_mode: "reduce_only",
      risk_restrictions: [{ scope: "ETHUSDT-PERP.BINANCE", mode: "reduce_only" }] } };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    expect(card.querySelector("p.subtitle")?.textContent).toContain("只减仓 (ETHUSDT Perp)");
    // Every market restricted is the mode itself.
    const all = hostFixture("present-monitor");
    const allView = all.structuredContent as { state: Record<string, unknown> };
    allView.state = { ...allView.state, instance: { ...instance, instruments, risk_mode: "halted",
      risk_restrictions: instruments.map((scope) => ({ scope, mode: "halted" })) } };
    const second = new FakeHost(script({ algorover_view_get: [all] }));
    const whole = mount(<ViewCard host={second} toolInput={null} toolResult={all} connectFailed={false} />);
    await read(second);
    expect(whole.querySelector("p.subtitle")?.textContent).toContain("已暂停");
    expect(whole.querySelector("p.subtitle")?.textContent).not.toContain("(");
  });

  it("says that a stopped strategy's close orders wait at the exchange, and offers cancelling them", async () => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { status: string; state: Record<string, unknown> };
    view.status = "stopped";
    view.state = { ...view.state, instance: { ...(view.state.instance as Record<string, unknown>),
      actual_state: "stopped", reason: "close_pending", desired_state: "stopped", stop_policy: "flatten",
      actions: [{ action: "resume", operation: "trading.instance.resume", stop_policy: "", danger: false, blocked: true },
        { action: "cancel_close", operation: "trading.instance.stop", stop_policy: "keep", danger: false, blocked: false }] } };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    expect(text(card)).toContain("已停止。平仓单已被交易所接受，等开市后成交；成交前持仓仍在。");
    const buttons = [...card.querySelectorAll(".actions button")].map((node) => node.textContent);
    expect(buttons).toContain("取消平仓，保留持仓");
    expect(buttons).not.toContain("停止（保留持仓）");
    expect(buttons).not.toContain("停止并平仓");
  });

  it("shows exact position and account decimal strings without converting them to numbers", async () => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    view.state = { ...view.state, venue: "DYDX", mode: "demo", market: {
      stale: false, reconcile_healthy: true,
      positions: [{ instrument_id: "BTC-USD-PERP.DYDX", side: "long", quantity: "0.1234567890123456789",
        avg_px_open: "45216.123456789012345", unrealized_pnl: "-1e-20", currency: "USDC" }],
      unrealized: [{ currency: "USDC", amount: "-1e-20" }], realized: [{ currency: "USDC", amount: "0" }],
    } };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    expect(text(card)).toContain("0.1234567890123456789 @ 45216.123456789012345 -1e-20 USDC");
    expect([...card.querySelectorAll(".metric")].map((node) => node.textContent)).toContain("未实现盈亏 (USDC)-1e-20");
    expect([...card.querySelectorAll(".metric")].map((node) => node.textContent)).toContain("已实现盈亏 (USDC)0");
  });

  it("retains the previous numeric-only display for non-dYdX venues", async () => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    view.state = { ...view.state, market: { positions: [{ instrument_id: "BTCUSDT-PERP.BINANCE", side: "long",
      quantity: "0.01", avg_px_open: "45000", unrealized_pnl: "1", currency: "USDT" }], unrealized: [], realized: [] } };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    const positionSection = [...card.querySelectorAll("section.group")].find((section) => section.querySelector("h2")?.textContent === "持仓");
    expect(positionSection?.textContent).toContain("BTCUSDT Perp long —");
    expect(positionSection?.textContent).not.toContain("45000");
  });

  it.each([
    ["DYDX", "demo", null, "未知"], ["DYDX", "demo", [], "无"], ["BINANCE", "demo", null, "无"],
  ])("distinguishes unread orders from a verified empty list for %s %s", async (venue, mode, orders, expected) => {
    const presented = hostFixture("present-monitor");
    const view = presented.structuredContent as { state: Record<string, unknown> };
    view.state = { ...view.state, venue, mode, orders };
    const host = new FakeHost(script({ algorover_view_get: [presented] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={presented} connectFailed={false} />);
    await read(host);
    const orderSection = [...card.querySelectorAll("section.group")].find((section) => section.querySelector("h2")?.textContent === "挂单");
    expect(orderSection?.querySelector("p.detail")?.textContent).toBe(expected);
  });

  it("a backtest card follows its job to the result and tells the model only that", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const running = hostFixture("present-backtest-running");
    const host = new FakeHost(script({ algorover_view_get: [running, hostFixture("view-backtest-completed")] }));
    const card = show(host, "present-backtest-running");
    await vi.waitFor(() => expect(text(card)).toContain("下载行情数据"));
    expect(card.querySelector(".progress-bar")).not.toBeNull();
    expect(text(card)).toContain("取消回测");
    await vi.advanceTimersByTimeAsync(2_000);
    await vi.waitFor(() => expect(text(card)).toContain("已完成"));
    const metrics = [...card.querySelectorAll(".metric")].map((node) => node.textContent);
    expect(metrics).toEqual(["收益率（窗口）12.5%", "年化收益率61.2%", "最大回撤7.3%", "夏普率1.4"]);
    expect(card.querySelector(".honest")?.textContent).toBe("历史模拟结果，不代表未来表现；未计滑点。");
    expect(card.querySelector(".sparkline path")?.getAttribute("d")?.startsWith("M0.0,")).toBe(true);
    const facts = Object.fromEntries([...card.querySelectorAll("dl.facts dt")].map((node) => [node.textContent, node.nextElementSibling?.textContent]));
    expect(facts).toMatchObject({ 起始资金: "10000 USDT", "手续费（挂单 / 吃单）": "2 / 5 bp", 杠杆: "3×", 市场: "BTCUSDT Perp", 配置: "default r2" });
    expect(text(card)).not.toContain("取消回测");
    expect(host.contexts).toHaveLength(1);
    expect(host.contexts[0]).toContain("return 12.50%");
  });

  it("a failed backtest names its code and the network hint; a cancel is applied once", async () => {
    const failedHost = new FakeHost(script({ algorover_view_get: [hostFixture("present-backtest-failed")] }));
    const failed = show(failedHost, "present-backtest-failed");
    await until(() => text(failed).includes("回测失败：market_data_network_unreachable。"), "failed");
    expect(text(failed)).toContain("开启 VPN 可能有帮助");
    const running = hostFixture("present-backtest-running");
    const host = new FakeHost(script({ algorover_view_get: [running], algorover_view_act: [hostFixture("view-backtest-cancelled")] }));
    const card = show(host, "present-backtest-running");
    await read(host);
    await until(() => text(card).includes("取消回测"), "cancel");
    button(card, "取消回测").click();
    await until(() => text(card).includes("已取消"), "cancelled");
    const [act] = host.toolCalls("algorover_view_act");
    expect(act.args).toMatchObject({ kind: "backtest", action: "cancel", payload: {} });
  });

  it("uses the exchange display name in a COINBASE network failure", async () => {
    // Reuses the Host failure contract and replaces only the venue; the internal ID must not leak into the name hint.
    const response = hostFixture("present-backtest-failed");
    const data = response.structuredContent as { state: { job: { failure: { venue: string } } } };
    data.state.job.failure.venue = "COINBASE_INTL";
    const host = new FakeHost(script({ algorover_view_get: [response] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={response} connectFailed={false} />);
    await until(() => text(card).includes("COINBASE"), "exchange display name");
    expect(text(card)).not.toContain("COINBASE_INTL");
  });

  it("a configuration card edits only the panel's fields, checks them first and starts a backtest", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("present-configuration")],
      algorover_view_act: [hostFixture("view-configuration-saved"), hostFixture("view-configuration-backtest")],
    }));
    const card = show(host, "present-configuration");
    await read(host);
    await until(() => text(card).includes("可以修改"), "editable");
    const facts = Object.fromEntries([...card.querySelectorAll("dl.facts dt")].map((node) => [node.textContent, node.nextElementSibling?.textContent]));
    expect(facts).toMatchObject({ 起始资金: "10000", 杠杆: "3×", "挂单手续费（bp）": "默认（2）", 下单比例: "10%", 最大总敞口: "50%",
      每笔目标名义金额: "3000 USDT", 全部持仓上限: "15000 USDT" });
    expect([...card.querySelectorAll(".diff li")].map((node) => node.textContent)).toEqual(["起始资金: 5000 → 10000"]);
    button(card, "修改").click();
    await until(() => card.querySelector("input") !== null, "form");
    const balance = card.querySelector("input") as HTMLInputElement;
    const typed = (value: string) => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(balance, value);
      balance.dispatchEvent(new Event("input", { bubbles: true }));
    };
    typed("0");
    await settled();  // the form re-renders with what was typed before the click
    button(card, "保存").click();
    await until(() => text(card).includes("起始资金 超出允许范围。"), "checked in the card");
    expect(host.toolCalls("algorover_view_act")).toEqual([]);
    typed("20000");
    const leverage = card.querySelector("select") as HTMLSelectElement;
    leverage.value = "5";
    leverage.dispatchEvent(new Event("change", { bubbles: true }));
    await settled();
    button(card, "保存").click();
    await until(() => host.toolCalls("algorover_view_act").length === 1, "saved");
    expect(host.toolCalls("algorover_view_act")[0].args).toMatchObject({ action: "save", payload: { starting_balance: 20000, leverage: 5 } });
    await until(() => text(card).includes("第 3 版"), "revision 3");
    button(card, "回测 90 天").click();
    await until(() => text(card).includes("回测排队中"), "backtest started");
    expect(host.toolCalls("algorover_view_act")[1].args).toMatchObject({ action: "backtest", payload: { period_days: 90 } });
    expect(host.contexts.at(-1)).toContain("Backtest job_aaaaaaaaaaaaaaaaaaaaaaaa (90 days)");
  });

  it("a configuration card of a strategy that is not installed says so instead of a retry notice", async () => {
    const response = hostFixture("present-configuration-not-installed");
    const host = new FakeHost(script({ algorover_view_get: [response] }));
    const card = show(host, "present-configuration-not-installed");
    await until(() => text(card).includes("策略尚未安装"), "not installed");
    expect(text(card)).toContain("可以继续查看策略市场资料");
    expect(text(card)).not.toContain("暂时无法读取");
    expect(card.querySelector("button")).toBeNull();
  });

  it("a configuration card names the installed version when another one was asked for", async () => {
    const response = hostFixture("present-configuration-not-installed");
    const data = response.structuredContent as { state: { unavailable: Record<string, string> } };
    data.state.unavailable = { code: "strategy_identity_changed", installed_version: "1.0.1" };
    const host = new FakeHost(script({ algorover_view_get: [response] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={response} connectFailed={false} />);
    await until(() => text(card).includes("已安装的是 1.0.1 版，不是 1.0.2 版"), "other version");
  });

  it("a running strategy card stops only after the user reviews and confirms it", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("present-monitor")],
      algorover_view_act: [hostFixture("view-monitor-review"), hostFixture("view-monitor-stopped")],
    }));
    host.displayModes = ["inline", "fullscreen"];
    const card = show(host, "present-monitor");
    await read(host);
    await until(() => text(card).includes("停止（保留持仓）"), "stop buttons");
    expect(text(card)).toContain("Trend Alpha 1.2.0");
    expect([...card.querySelectorAll(".metric")].map((node) => node.textContent)).toEqual(["未实现盈亏 (USDT)+10", "已实现盈亏 (USDT)+3.5", "起始权益1000"]);
    expect(text(card)).toContain("回测参考");
    button(card, "全屏查看").click();
    expect(host.requested).toEqual(["fullscreen"]);
    button(card, "停止（保留持仓）").click();
    await until(() => text(card).includes("停止前确认"), "review");
    expect(text(card)).toContain("停止策略：不再下新单");
    expect(host.contexts).toEqual([]);
    button(card, "确认停止").click();
    await until(() => text(card).includes("已提交停止"), "stopped");
    expect(host.toolCalls("algorover_view_act").map((call) => call.args.action)).toEqual(["stop_request", "stop_confirm"]);
    expect(host.contexts).toEqual([expect.stringContaining("confirmed in the card: resolved")]);
  });

  it("a diagnosis card lists recent failures and explains the one the user picks", async () => {
    const host = new FakeHost(script({
      algorover_view_get: [hostFixture("present-incident-list")], algorover_view_act: [hostFixture("view-incident-explained")],
    }));
    const card = show(host, "present-incident-list");
    await read(host);
    await until(() => text(card).includes("最近 72 小时的失败"), "list");
    button(card, "诊断").click();
    await until(() => text(card).includes("Exchange unreachable"), "explained");
    expect(text(card)).toContain("Check the VPN.");
    expect(text(card)).toContain("诊断只读取信息");
  });

  const opened = (url: string) => ({ structuredContent: { outcomes: [{ operation_id: "dashboard.open", status: "completed",
    output: { profile: "live", running: true, reused: true, url } }] } });

  it("a monitor card opens the Dashboard at its own account and instance", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("present-monitor")],
      algorover_dashboard_open: [opened("http://127.0.0.1:9797/#/_target/v1/trading-account/BINANCE/demo/si_abcdefgh")] }));
    const card = show(host, "present-monitor");
    await read(host);
    await until(() => card.querySelector("button.dashboard-action") !== null, "Dashboard button");
    (card.querySelector("button.dashboard-action") as HTMLButtonElement).click();
    await until(() => host.toolCalls("algorover_dashboard_open").length === 1, "open");
    expect(host.toolCalls("algorover_dashboard_open")[0].args).toEqual({
      target: { kind: "trading_account", venue: "BINANCE", mode: "demo", instance_id: "si_abcdefgh" } });
  });

  it.each([
    ["an instance", { source: "trading_instance", job_ref: "si_abcdefgh", venue: "GATEIO", mode: "live" },
      { kind: "trading_account", venue: "GATEIO", mode: "live", instance_id: "si_abcdefgh" }],
    ["an engine", { source: "trading_engine", job_ref: "tak_gate", venue: "GATEIO", mode: "live" },
      { kind: "trading_account", venue: "GATEIO", mode: "live" }],
    ["a trading failure without an account", { source: "trading_engine", job_ref: "tak_gate", venue: null, mode: null },
      { kind: "page", page: "live" }],
    ["a backtest", { source: "product_job", job_ref: "job_1", venue: null, mode: null }, { kind: "page", page: "strategies" }],
  ])("a diagnosis card of %s opens the place the failure is", async (_label, subject, target) => {
    const explained = structuredClone(hostFixture("view-incident-explained"));
    Object.assign((explained.structuredContent as { state: { explanation: { subject: object } } }).state.explanation.subject, subject);
    const host = new FakeHost(script({ algorover_view_get: [explained],
      algorover_dashboard_open: [opened("http://127.0.0.1:9797/#/live")] }));
    const card = show(host, "present-incident-list");
    await read(host);
    await until(() => card.querySelector("button.dashboard-action") !== null, "Dashboard button");
    (card.querySelector("button.dashboard-action") as HTMLButtonElement).click();
    await until(() => host.toolCalls("algorover_dashboard_open").length === 1, "open");
    expect(host.toolCalls("algorover_dashboard_open")[0].args).toEqual({ target });
  });

  it("the task card shows the stages and the conversation's steps, with no Dashboard link", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("present-task")] }));
    const card = show(host, "present-task");
    await until(() => card.querySelector(".task-stages") !== null, "stages");
    expect([...card.querySelectorAll(".task-stage")].map((node) => node.className)).toEqual(Array(7).fill("task-stage status-done"));
    expect(text(card)).toContain("trend-alpha@1.2.0");
    expect(text(card)).toContain("开始回测");
    expect(text(card)).toMatch(/夏普率 1\.4 · 30 天回测 · .+ 完成/);  // which run the numbers are, not only the numbers
    expect(text(card)).toContain("读取于 ");
    expect(card.querySelector(".dashboard-action")).toBeNull();
    const empty = new FakeHost(script({ algorover_view_get: [hostFixture("present-task-empty")] }));
    const blank = show(empty, "present-task-empty");
    await until(() => text(blank).includes("还没有选定策略"), "no strategy");
    expect(blank.querySelector(".task-stage.status-current")?.textContent).toBe("了解需求");
  });

  it("cards name a strategy in the reader's language, and by its identifier when the Host has no name", async () => {
    const changed = (fixture: string, change: (state: Record<string, any>) => void): ToolResult => {
      const result = hostFixture(fixture);
      change((result.structuredContent as { state: Record<string, any> }).state);
      return result;
    };
    const open = (result: ToolResult, locale?: string) =>
      mount(<ViewCard host={new FakeHost(script({ algorover_view_get: [result] }), undefined, locale)} toolInput={null} toolResult={result} connectFailed={false} />);
    const custom = changed("view-backtest-completed", (state) => {
      state.result.strategy = "custom_fwqz85_r3";
      state.result.display_names = { en: "Dual Linreg Trend · Custom 1 r3", "zh-CN": "双线性回归趋势跟随 · 自定义 1 r3" };
    });
    const chinese = open(custom);
    await until(() => chinese.querySelector("h1")?.textContent === "回测 · 双线性回归趋势跟随 · 自定义 1 r3", "the Chinese name");
    const korean = open(custom, "ko");  // not translated: the English name, never the identifier
    await until(() => (korean.querySelector("h1")?.textContent ?? "").endsWith(" · Dual Linreg Trend · Custom 1 r3"), "the English name");
    const unnamed = open(hostFixture("view-backtest-completed"));
    await until(() => unnamed.querySelector("h1")?.textContent === "回测 · trend-alpha", "the identifier");

    const task = open(changed("present-task", (state) => {
      state.projection.names = { "trend-alpha": { en: "Trend Alpha", "zh-CN": "趋势阿尔法" } };
    }));
    await until(() => text(task).includes("趋势阿尔法 1.2.0"), "the task's strategy by name");
    expect(text(task)).not.toContain("trend-alpha@1.2.0");
  });

  it("lookup cards page the leaderboard, list installed strategies and explain metrics", async () => {
    const host = new FakeHost(script({ algorover_view_get: [hostFixture("present-leaderboard")], algorover_view_act: [hostFixture("view-leaderboard-page2")] }));
    const board = show(host, "present-leaderboard");
    await read(host);
    await until(() => text(board).includes("第 1 / 3 页"), "page 1");
    expect(board.querySelectorAll(".strategies > li")).toHaveLength(5);
    button(board, "下一页").click();
    await until(() => text(board).includes("第 2 / 3 页"), "page 2");
    expect(host.toolCalls("algorover_view_act")[0].args).toMatchObject({ action: "page", payload: { page: 2 } });
    const installed = show(new FakeHost(script({ algorover_view_get: [hostFixture("present-installed")] })), "present-installed");
    await until(() => text(installed).includes("Trend Alpha"), "installed");
    expect(installed.querySelector("button.dashboard-action")).not.toBeNull();
    const glossary = show(new FakeHost(script({ algorover_view_get: [hostFixture("present-glossary")] })), "present-glossary");
    await until(() => text(glossary).includes("夏普率"), "glossary");
    expect([...glossary.querySelectorAll("dt")].map((node) => node.textContent)).toEqual(["夏普率", "最大回撤", "下单比例"]);
  });

  it("params the Host refused show a short notice and read nothing (NR-D01)", async () => {
    const host = new FakeHost(script({}));
    const card = show(host, "present-invalid-params");
    await until(() => text(card).includes("参数有误"), "invalid params notice");
    expect(text(card)).not.toContain("电脑上的 Codex");
    await settled();
    expect(host.toolCalls("algorover_view_get")).toHaveLength(0);
  });

  it("the leaderboard marks redeem-code strategies and can list only them", async () => {
    const board = show(new FakeHost(script({ algorover_view_get: [hostFixture("present-leaderboard")] })), "present-leaderboard");
    await until(() => text(board).includes("Strategy 0"), "page");
    expect([...board.querySelectorAll(".chip.redeem")].map((chip) => chip.closest("li")?.querySelector("b")?.textContent))
      .toEqual(["Strategy 0", "Strategy 1"]);
    expect([...board.querySelectorAll(".chip.unlocked")].map((chip) => chip.closest("li")?.querySelector("b")?.textContent))
      .toEqual(["Strategy 1"]);
    expect(text(board)).toContain("兑换码由授权策略达人提供，请在 Dashboard 中兑换；对话中不会使用兑换码。");
    const redeem = show(new FakeHost(script({ algorover_view_get: [hostFixture("present-leaderboard-redeem")] })), "present-leaderboard-redeem");
    await until(() => text(redeem).includes("达人策略 · 共 2 个"), "redeem-code title");
    expect(redeem.querySelectorAll(".strategies > li")).toHaveLength(2);
    expect(text(redeem)).toContain("第 1 / 1 页");
  });

  it("a read that answers after the user's action never brings back the older state", async () => {
    let release: (value: ToolResult) => void = () => {};
    const slowRead = new Promise<ToolResult>((resolve) => { release = resolve; });
    const host = new FakeHost((name) => name === "algorover_view_get" ? slowRead : hostFixture("view-leaderboard-page2"));
    const board = show(host, "present-leaderboard");
    await until(() => text(board).includes("第 1 / 3 页"), "shown from the tool result");
    await until(() => host.toolCalls("algorover_view_get").length === 1, "read started");
    button(board, "下一页").click();
    await until(() => text(board).includes("第 2 / 3 页"), "page 2");
    release(hostFixture("present-leaderboard"));  // the read started before the click ends only now
    await settled();
    expect(text(board)).toContain("第 2 / 3 页");
  });

  it("a stopped Runtime, a phone and another conversation each get their own state", async () => {
    const stopped = show(new FakeHost(script({ algorover_view_get: [notRunning] })), "present-glossary");
    await until(() => text(stopped).includes("夏普率"), "the tool result is shown before the read");
    const phone = mount(<ViewCard host={new FakeHost(script({}))} toolInput={null} toolResult={{ content: [{ type: "text", text: "[redacted]" }] }} connectFailed={false} />);
    await until(() => text(phone).includes("请在电脑上的 Codex 中查看此卡片。"), "remote");
    const other = hostFixture("present-glossary");
    const readOnly = { ...other, structuredContent: { ...(other.structuredContent as object), access: "read_only" } };
    const host = new FakeHost(script({ algorover_view_get: [readOnly] }));
    const card = mount(<ViewCard host={host} toolInput={null} toolResult={readOnly} connectFailed={false} />);
    await until(() => text(card).includes("在这里继续"), "read only");
  });
});

describe("dashboard action", () => {
  const url = "http://127.0.0.1:9797/#/live";
  const posted = {
    en: `Dashboard is ready. Click to open: ${url}`,
    "zh-CN": `Dashboard 已准备好，请点击打开：${url}`,
    "zh-TW": `Dashboard 已準備好，請點擊開啟：${url}`,
    ko: `Dashboard가 준비되었습니다. 클릭하여 여세요: ${url}`,
  } as const;

  it.each(Object.entries(posted))("posts the Dashboard link to the conversation in the card's language (%s)", async (locale, message) => {
    // The host's own language differs on purpose: the message follows the card, as its button does.
    const host = new FakeHost(script({
      algorover_dashboard_open: [{ structuredContent: { outcomes: [{ operation_id: "dashboard.open", status: "completed",
        output: { profile: "live", running: true, reused: true, url } }] } }],
    }), undefined, locale === "en" ? "zh-CN" : "en");
    const card = mount(<DashboardAction host={host} locale={locale as keyof typeof posted} target={{ kind: "page", page: "live" }} />);
    (card.querySelector("button.dashboard-action") as HTMLButtonElement).click();
    await until(() => host.messages.length === 1, "message posted");
    expect(host.messages).toEqual([message]);
  });
});

describe("search results card", () => {
  it("renders every owner result, and Dashboard needs a host that can open it", async () => {
    const result = historical("search-results-before-view-state.json");
    const card = mount(<SearchResultsCard host={new FakeHost(script({}), { serverTools: {}, message: {} })} toolInput={null} toolResult={result} connectFailed={false} />);
    await until(() => text(card).includes("Steady Momentum"), "strategy");
    expect(card.querySelectorAll(".strategy-card")).toHaveLength(1);
    expect((card.querySelector("button.dashboard-action") as HTMLButtonElement).disabled).toBe(false);
    const limited = mount(<SearchResultsCard host={new FakeHost(script({}), {})} toolInput={null} toolResult={result} connectFailed={false} />);
    await until(() => text(limited).includes("当前宿主无法打开 Dashboard"), "unavailable");
  });

  it("marks Live redeem-code results, and unlocked ones without the redeem hint", async () => {
    const result = historical("search-results-before-view-state.json");
    const withAccess = (access: unknown): ToolResult => {
      const content = result.structuredContent as { result: { strategies: Array<Record<string, unknown>> } };
      return { ...result, structuredContent: { ...content, result: { ...content.result,
        strategies: content.result.strategies.map((strategy) => ({ ...strategy, access })) } } };
    };
    const locked = mount(<SearchResultsCard host={new FakeHost(script({}), {})} toolInput={null}
      toolResult={withAccess({ mode: "redeem_code", entitled: false })} connectFailed={false} />);
    await until(() => text(locked).includes("Steady Momentum"), "locked");
    expect(locked.querySelector(".redeem-badge")?.textContent).toBe("达人策略");
    expect(locked.querySelector(".unlocked-badge")).toBeNull();
    expect(text(locked)).toContain("兑换码由授权策略达人提供，请在 Dashboard 中兑换。");
    const unlocked = mount(<SearchResultsCard host={new FakeHost(script({}), {})} toolInput={null}
      toolResult={withAccess({ mode: "redeem_code", entitled: true })} connectFailed={false} />);
    await until(() => text(unlocked).includes("已解锁"), "unlocked");
    expect(text(unlocked)).not.toContain("兑换码由授权策略达人提供");
    const open = mount(<SearchResultsCard host={new FakeHost(script({}), {})} toolInput={null}
      toolResult={withAccess({ mode: "open", entitled: null })} connectFailed={false} />);
    await until(() => text(open).includes("Steady Momentum"), "open");
    expect(open.querySelector(".redeem-badge")).toBeNull();
    const invalid = mount(<SearchResultsCard host={new FakeHost(script({}), {})} toolInput={null}
      toolResult={withAccess({ mode: "locked", entitled: false })} connectFailed={false} />);
    await until(() => text(invalid).includes("Strategy results could not be displayed."), "invalid access");
  });
});

describe("activities card", () => {
  const drawdown = { id: 7, title: "回撤观察周", description: "比较策略的最大回撤与已平仓样本。",
    details: "周日前在社群发布复盘。\n抽取三份送兑换码。", url: "https://discord.gg/JrEGprD54" };
  const community = { id: 3, title: "Community discussion day", description: "Bring your research questions.", details: null,
    url: "https://t.me/+8g9d-oCgn0wyMDI0" };
  const envelope = (changes: Record<string, unknown> = {}): ToolResult => ({ structuredContent: {
    schema: "algorover-activities-v1", profile: "live", locale: "zh-CN", available: true, reason: null,
    activities: [drawdown, community], ...changes } });
  const render = (result: ToolResult | null, host: FakeHost | null = new FakeHost(script({}))) =>
    mount(<ActivitiesCard host={host} toolInput={null} toolResult={result} connectFailed={false} />);

  it("lists the running activities in order, with details only where the operator wrote them", async () => {
    const card = render(envelope());
    await until(() => text(card).includes("回撤观察周"), "activities");
    expect(text(card)).toContain("当前活动");
    expect([...card.querySelectorAll(".activity h2")].map((node) => node.textContent)).toEqual(["回撤观察周", "Community discussion day"]);
    const details = card.querySelectorAll(".activity-details");
    expect(details).toHaveLength(1);
    expect(details[0].querySelector("summary")?.textContent).toBe("活动详情");
    expect(details[0].querySelector("p")?.textContent).toBe("周日前在社群发布复盘。\n抽取三份送兑换码。");
  });

  it("opens the activity's own page through the host, and leaves the address to copy when it cannot", async () => {
    const host = new FakeHost(script({}));
    const card = render(envelope(), host);
    await until(() => card.querySelectorAll("button.activity-action").length === 2, "buttons");
    (card.querySelectorAll("button.activity-action")[1] as HTMLButtonElement).click();
    await until(() => host.opened.length === 1, "opened");
    expect(host.opened).toEqual(["https://t.me/+8g9d-oCgn0wyMDI0"]);
    await settled();
    expect(card.querySelector(".activity-link")).toBeNull();
    // The card never posts to the conversation or calls a tool for a link.
    expect([host.messages, host.calls]).toEqual([[], []]);

    host.linkRefused = true;
    (card.querySelectorAll("button.activity-action")[0] as HTMLButtonElement).click();
    await until(() => card.querySelector(".activity-url") !== null, "address shown");
    expect(card.querySelector(".activity-url")?.textContent).toBe("https://discord.gg/JrEGprD54");

    const limited = new FakeHost(script({}), { serverTools: {} });
    const plain = render(envelope(), limited);
    await until(() => plain.querySelectorAll("button.activity-action").length === 2, "buttons");
    (plain.querySelector("button.activity-action") as HTMLButtonElement).click();
    await until(() => text(plain).includes("无法在这里打开链接，请复制到浏览器："), "copy hint");
    expect(limited.opened).toEqual([]);
  });

  it("says there is no activity, or that the list cannot be retrieved, in the reader's language", async () => {
    const none = render(envelope({ activities: [] }));
    await until(() => text(none).includes("当前暂无活动。"), "none");
    expect(none.querySelector(".activity")).toBeNull();
    const english = render(envelope({ activities: [], locale: "en" }));
    await until(() => text(english).includes("No activity right now."), "none in English");
    const unavailable = render(envelope({ available: false, reason: "service_unavailable", activities: [] }));
    await until(() => text(unavailable).includes("暂时无法获取活动，请稍后再试。"), "unavailable");
  });

  it("waits for the result, and shows nothing of a result that is not the published shape", async () => {
    const waiting = render(null);
    await until(() => text(waiting).includes("Loading activities…"), "loading");
    for (const broken of [
      envelope({ schema: "algorover-activities-v2" }),
      envelope({ locale: "fr" }),
      envelope({ activities: [{ ...drawdown, url: "http://example.com/" }] }),
      envelope({ activities: [{ ...drawdown, url: "javascript:alert(1)" }] }),
      envelope({ activities: [{ ...drawdown, title: " " }] }),
      envelope({ activities: Array.from({ length: 6 }, (_, index) => ({ ...community, id: index + 1 })) }),
      { isError: true, structuredContent: envelope().structuredContent } as ToolResult,
    ]) {
      const card = render(broken);
      await until(() => text(card).includes("Activities could not be displayed."), "invalid");
      expect(card.querySelector(".activity")).toBeNull();
    }
  });
});

describe("host fixtures", () => {
  it("every Host output fixture is replayed by a scenario", () => {
    const names = readdirSync(hostDirectory).filter((name) => name.endsWith(".json")).map((name) => name.replace(/\.json$/, ""));
    expect([...used].sort()).toEqual(names.sort());
  });
});
