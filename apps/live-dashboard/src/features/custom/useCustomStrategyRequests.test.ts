// @vitest-environment jsdom
import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useCustomStrategyRequests } from "./useCustomStrategyRequests";

describe("custom strategy requests", () => {
  it("rejects an earlier read after a later read has completed", async () => {
    const { result } = renderHook(useCustomStrategyRequests);
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    let visibleRevision = 1;
    const first = result.current.beginRead()!;
    const oldRead = pending.then(() => { if (first()) visibleRevision = 1; });
    const second = result.current.beginRead()!;
    await Promise.resolve().then(() => { if (second()) visibleRevision = 2; });
    release();
    await oldRead;
    expect(visibleRevision).toBe(2);
  });

  it("locks edits and other writes until the write and its refresh finish", async () => {
    const { result } = renderHook(useCustomStrategyRequests);
    const oldRead = result.current.beginRead()!;
    act(() => { expect(result.current.beginWrite()).toBe(true); });
    expect(result.current.busy).toBe(true);
    expect(oldRead()).toBe(false);
    expect(result.current.beginRead()).toBeNull();
    expect(result.current.beginWrite()).toBe(false);
    const refresh = result.current.beginRead(true)!;
    expect(refresh()).toBe(true);
    expect(result.current.busy).toBe(true);
    await act(async () => { result.current.finishWrite(); });
    expect(result.current.busy).toBe(false);
    expect(result.current.beginRead()).not.toBeNull();
  });

  it("invalidates responses on context changes and unmount", () => {
    const { result, unmount } = renderHook(useCustomStrategyRequests);
    const previousContext = result.current.beginRead()!;
    act(() => result.current.invalidate());
    expect(previousContext()).toBe(false);
    const leavingPage = result.current.beginRead()!;
    unmount();
    expect(leavingPage()).toBe(false);
    expect(result.current.beginRead()).toBeNull();
  });

  it("queues a new read when the context changes during the write refresh", () => {
    const { result } = renderHook(useCustomStrategyRequests);
    act(() => { result.current.beginWrite(); });
    const oldLocale = result.current.beginRead(true)!;
    act(() => result.current.invalidate());
    expect(result.current.beginRead()).toBeNull();
    expect(oldLocale()).toBe(false);
    act(() => result.current.finishWrite());
    expect(result.current.refreshEpoch).toBe(1);
    expect(result.current.beginRead()!()).toBe(true);
  });

  it("uses the write refresh to satisfy reads queued before it", () => {
    const { result } = renderHook(useCustomStrategyRequests);
    act(() => { result.current.beginWrite(); });
    expect(result.current.beginRead()).toBeNull();
    const latest = result.current.beginRead(true)!;
    act(() => result.current.finishWrite());
    expect(result.current.refreshEpoch).toBe(0);
    expect(latest()).toBe(true);
  });
});
