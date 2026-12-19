import { Window } from "happy-dom";
import { readFileSync } from "node:fs";
import { describe, it, expect } from "vitest";
import path from "node:path";

const APP_UI = path.resolve(process.cwd(), "../app/app-ui");

function loadPage() {
  const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
  const window = new Window({ url: "http://tauri.localhost/index.html#setup", settings: { enableJavaScriptEvaluation: true } });
  const tauriWindow = window as Window & {
    __TAURI_INTERNALS__?: {
      invoke: (cmd: string, args?: unknown) => Promise<unknown>;
    };
  };
  tauriWindow.__TAURI_INTERNALS__ = {
    invoke: () =>
      Promise.resolve({
        entryUrl: "",
        platform: "android" as const,
        gatewayUrl: "",
      }),
  };
  window.document.write(html);
  window.document.close();
  return window;
}

describe("app-ui + autofill", () => {
  it("keeps the English setup screen", () => {
    const w = loadPage();
    const doc = w.document;
    expect(doc.querySelector("h1")!.textContent).toBe("Connect to Meiva");
    expect(doc.documentElement.lang).toBe("en");
    expect(doc.getElementById("server")!.getAttribute("placeholder")).toBe("host or http://host:port");
    expect(doc.getElementById("setup-submit")!.textContent).toBe("Connect");
    expect(doc.getElementById("secret-visibility")!.textContent).toBe("Show");
    expect(doc.querySelector("#connecting-steps li")!.textContent).toBe("Probe the console");
    expect(doc.getElementById("notifications")).toBeNull();
  });

  it("form carries standard autofill semantics", () => {
    const w = loadPage();
    const doc = w.document;
    expect(doc.getElementById("server")!.getAttribute("autocomplete")).toBe("username");
    expect(doc.getElementById("access-token")!.getAttribute("autocomplete")).toBe("current-password");
  });

  it("no private-overlay IP literal remains anywhere in the page", () => {
    const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
    expect(html).not.toMatch(/100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b/);
  });
});
