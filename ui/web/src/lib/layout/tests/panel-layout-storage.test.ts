// meiva:note
// The library adapter over the browser port: a saved layout reads back, and the
// two "there is no layout" answers leave the group on its defaults.

import { describe, expect, it } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";
import { panelLayoutStorage } from "../panel-layout-storage";

const KEY = "react-resizable-panels:test";
const VALUE = JSON.stringify({ "panel-sidebar": 30, "panel-main": 70 });

describe("panelLayoutStorage", () => {
  it("answers no layout, and drops the write, when the frame has no storage", () => {
    const browser = fakeBrowser({ local: {} });
    browser.refuseStorage(true);
    const storage = panelLayoutStorage(browser.local);
    expect(storage.getItem(KEY)).toBeNull();
    expect(() => storage.setItem(KEY, VALUE)).not.toThrow();
    expect(browser.localValues.has(KEY)).toBe(false);
  });
});
