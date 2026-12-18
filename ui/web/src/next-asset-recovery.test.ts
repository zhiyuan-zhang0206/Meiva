// @vitest-environment happy-dom
// @vitest-environment-options {"settings":{"disableCSSFileLoading":true,"disableJavaScriptFileLoading":true,"handleDisabledFileLoadingAsSuccess":true}}

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { installNextAssetRecovery } from "./next-asset-recovery";

const nextAsset = "/_next/static/chunks/old-build.js";

function reportError(error: Error) {
  window.dispatchEvent(new ErrorEvent("error", { error }));
}

function reportRejection(reason: Error) {
  window.dispatchEvent(Object.assign(new Event("unhandledrejection"), { reason }));
}

function reportResourceFailure(element: HTMLScriptElement | HTMLLinkElement) {
  document.head.append(element);
  element.dispatchEvent(new Event("error"));
  element.remove();
}

describe("Next asset recovery", () => {
  const reload = vi.fn();
  let time: number;
  let stop: () => void;

  beforeEach(() => {
    sessionStorage.clear();
    reload.mockClear();
    time = 100_000;
    stop = installNextAssetRecovery(window, () => time, reload);
  });

  afterEach(() => {
    stop();
    sessionStorage.clear();
  });

  it("reloads for a chunk error and suppresses repeats across page loads", () => {
    const error = Object.assign(new Error("Loading chunk 42 failed."), { name: "ChunkLoadError" });

    reportError(error);
    reportError(error);
    expect(reload).toHaveBeenCalledTimes(1);

    stop();
    stop = installNextAssetRecovery(window, () => time, reload);
    reportError(error);
    expect(reload).toHaveBeenCalledTimes(1);

    time += 60_000;
    reportError(error);
    expect(reload).toHaveBeenCalledTimes(2);
  });

  it.each([
    `Failed to load chunk ${nextAsset} from module example`,
    `Failed to fetch dynamically imported module: ${nextAsset}`,
    `error loading dynamically imported module: ${nextAsset}`,
  ])("reloads on rejected imports of Next assets (%s)", (message) => {
    reportRejection(new TypeError(message));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("captures failed script loads from Next static assets", () => {
    const script = document.createElement("script");
    script.src = nextAsset;
    reportResourceFailure(script);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("captures failed stylesheet loads from Next static assets", () => {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = "/_next/static/chunks/old-build.css";
    reportResourceFailure(link);
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("ignores runtime errors, API failures and unrelated resources", () => {
    reportError(new Error("Cannot read properties of undefined"));
    reportRejection(new TypeError("Failed to fetch"));
    reportRejection(new TypeError("Failed to fetch dynamically imported module: /api/agents"));
    const script = document.createElement("script");
    script.src = "https://example.com/_next/static/chunks/other.js";
    reportResourceFailure(script);
    expect(reload).not.toHaveBeenCalled();
  });
});
