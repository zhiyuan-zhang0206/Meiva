// meiva:note
// @vitest-environment happy-dom
//
// The left sidebar's open/closed state lives in the browser port's storage, so
// each case is a storage answer: stored, absent, or unavailable. The hook is
// driven through <BrowserProvider> with a fake, the same way the app drives it.

import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { BrowserProvider } from "@/lib/browser/browser-provider";
import { fakeBrowser } from "@/lib/browser/testing";
import { readSidebarOpen, useSidebarOpen } from "./sidebar-open";

const KEY = "meiva.home.sidebarOpen";

function open(initial: Record<string, string> = {}) {
  const browser = fakeBrowser({ local: initial });
  const { result } = renderHook(() => useSidebarOpen(), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <BrowserProvider browser={browser}>{children}</BrowserProvider>
    ),
  });
  return { browser, result };
}

describe("left sidebar open/closed is per device", () => {
  it("opens by default when this browser never stored a choice", () => {
    expect(readSidebarOpen(fakeBrowser().local)).toBe(true);
  });

  it("reads a stored choice", () => {
    expect(readSidebarOpen(fakeBrowser({ local: { [KEY]: "0" } }).local)).toBe(false);
    expect(readSidebarOpen(fakeBrowser({ local: { [KEY]: "1" } }).local)).toBe(true);
  });

  it("remembers a collapse and expand on this device", () => {
    const { browser, result } = open();
    act(() => result.current[1](false));
    expect(result.current[0]).toBe(false);
    expect(browser.localValues.get(KEY)).toBe("0");
    expect(readSidebarOpen(browser.local)).toBe(false);
    act(() => result.current[1](true));
    expect(result.current[0]).toBe(true);
    expect(browser.localValues.get(KEY)).toBe("1");
  });

  it("still collapses and expands when this frame has no storage", () => {
    const browser = fakeBrowser();
    browser.refuseStorage(true);
    expect(readSidebarOpen(browser.local)).toBe(true);
    const { result } = renderHook(() => useSidebarOpen(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <BrowserProvider browser={browser}>{children}</BrowserProvider>
      ),
    });
    act(() => result.current[1](false));
    expect(result.current[0]).toBe(false);
    act(() => result.current[1](true));
    expect(result.current[0]).toBe(true);
  });
});
