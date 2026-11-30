// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { initializeI18n } from "../../i18n";
import { dateTime } from "../../model/format";
import { ReconcileStatus } from "./ReconcileStatus";

const problem = {
  step: "account_read", code: "network_unreachable", diagnostic_ref: "7c63e90c",
  detail: "HttpError: error sending request for url (https://www.okx.com/api/v5/account/balance)",
};
const status = { at: new Date().toISOString(), healthy: false, stale: false, problem };
const props = { venue: "OKX", mode: "demo", onOpenLogs: () => {} };

beforeEach(async () => { await initializeI18n("zh-CN"); });
afterEach(cleanup);

describe("account reconciliation notice", () => {
  it("keeps the summary compact and exposes the full diagnostic on request", () => {
    render(<ReconcileStatus {...props} status={status} />);
    expect(screen.getByText("暂时无法连接 OKX")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toContain("请检查 VPN 或系统代理连接。");
    expect(screen.queryByText(problem.detail)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "展开诊断详情" }));
    expect(screen.getByText(problem.detail)).toBeTruthy();
    expect(screen.getByText("7c63e90c")).toBeTruthy();
    expect(screen.getByText("检查你的网络、VPN 或系统代理。")).toBeTruthy();
    expect(screen.getByRole("button", { name: "复制诊断信息" })).toBeTruthy();
  });

  it("points at the test proxy when it carried the connection", () => {
    render(<ReconcileStatus {...props} status={{ ...status, problem: { ...problem, via_company_proxy: true } }} />);
    expect(screen.getByRole("status").textContent).toContain("测试代理无法连接交易所。可以在个人中心关闭开发模式后重试。");
    expect(screen.getByRole("status").textContent).not.toContain("VPN");
  });

  it.each(["network_unreachable", "read_timeout"])("shows an account read timeout and the last successful check (%s)", (code) => {
    const timedOut = { step: "account_read", code, detail: "TimeoutError", diagnostic_ref: "d522b9e6" };
    const lastSuccessAt = "2026-11-20T02:08:58.156Z";
    const view = render(<ReconcileStatus {...props} venue="COINBASE_INTL" status={{ ...status, problem: timedOut }} />);
    expect(screen.getByText("COINBASE_INTL · 对账重试中")).toBeTruthy();
    expect(screen.getByRole("status").textContent).toBe("本轮读取账户余额超时，系统会自动重试。");
    view.rerender(<ReconcileStatus {...props} venue="COINBASE_INTL"
      status={{ ...status, problem: timedOut, last_success_at: lastSuccessAt }} />);
    expect(screen.getByRole("status").textContent).toContain(`上次成功对账时间为 ${dateTime(lastSuccessAt)}。`);
    fireEvent.click(screen.getByRole("button", { name: "展开诊断详情" }));
    expect(screen.getByText("TimeoutError")).toBeTruthy();
    expect(screen.getByText("d522b9e6")).toBeTruthy();
    expect(screen.queryByText(/VPN/)).toBeNull();
    view.rerender(<ReconcileStatus {...props} venue="COINBASE_INTL" status={{ ...status, healthy: true }} />);
    expect(screen.getByRole("status").textContent).toContain("正常");
    expect(screen.queryByText(/上次成功对账/)).toBeNull();
  });

  it("keeps details open across polling and drops the warning after recovery", () => {
    const view = render(<ReconcileStatus {...props} status={status} />);
    fireEvent.click(screen.getByRole("button", { name: "展开诊断详情" }));
    view.rerender(<ReconcileStatus {...props} status={{ ...status, problem: { ...problem, diagnostic_ref: "new-ref" } }} />);
    expect(screen.getByText("new-ref")).toBeTruthy();
    expect(screen.getByRole("button", { name: "收起诊断详情" }).getAttribute("aria-expanded")).toBe("true");
    view.rerender(<ReconcileStatus {...props} status={{ ...status, healthy: true }} />);
    expect(screen.getByRole("status").textContent).toContain("正常");
    expect(screen.queryByRole("button", { name: "展开诊断详情" })).toBeNull();
    expect(screen.queryByText(problem.detail)).toBeNull();
  });

  it.each([
    ["BINANCE", "authentication_failed", "-2015"],
    ["OKX", "venue_rate_limited", "50011"],
    ["GATEIO", "venue_unavailable", "HTTP 503"],
  ])("uses the same notice for %s %s", (venue, code, venueCode) => {
    render(<ReconcileStatus {...props} venue={venue} status={{ ...status, problem: { ...problem, code, venue_code: venueCode } }} />);
    expect(screen.getByRole("region", { name: `${venue} 账户对账异常` })).toBeTruthy();
    expect(screen.queryByText(/请检查 VPN 或代理连接/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "展开诊断详情" }));
    expect(screen.getByText(code)).toBeTruthy();
    expect(screen.getByText(venueCode)).toBeTruthy();
  });

  it("handles missing details and stale results without inventing a network cause", () => {
    let opened = 0;
    const view = render(<ReconcileStatus {...props} onOpenLogs={() => { opened += 1; }} status={{ ...status, problem: undefined }} />);
    expect(screen.getByText("暂时无法确认 OKX 账户状态")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "展开诊断详情" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "查看账户日志" }));
    expect(opened).toBe(1);
    view.rerender(<ReconcileStatus {...props} status={{ ...status, healthy: true, stale: true }} />);
    expect(screen.getByText("OKX 对账状态已过期")).toBeTruthy();
    expect(screen.queryByText(/请检查 VPN/)).toBeNull();
    view.rerender(<ReconcileStatus {...props} status={null} />);
    expect(screen.queryByRole("status")).toBeNull();
  });
});
