import { Window } from "happy-dom";
import { readFileSync } from "node:fs";
import { describe, it, expect, vi } from "vitest";
import path from "node:path";

const APP_UI = path.resolve(process.cwd(), "../app/app-ui");

function loadPage(save: (args: unknown) => Promise<unknown> = () => Promise.resolve(undefined)) {
  const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
  const window = new Window({ url: "http://tauri.localhost/index.html#setup", settings: { enableJavaScriptEvaluation: true } });
  const tauriWindow = window as Window & {
    __TAURI_INTERNALS__?: {
      invoke: (cmd: string, args?: unknown) => Promise<unknown>;
    };
  };
  tauriWindow.__TAURI_INTERNALS__ = {
    invoke: (command, args) => command === "app_save_settings" ? save(args) :
      Promise.resolve({ entryUrl: "", platform: "android" as const }),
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
    expect(doc.querySelector("#connecting h1")!.textContent).toBe("Connecting…");
    expect(doc.getElementById("notifications")).toBeNull();
  });

  it("form carries standard autofill semantics", () => {
    const w = loadPage();
    const doc = w.document;
    expect(doc.getElementById("server")!.getAttribute("autocomplete")).toBe("username");
    expect(doc.getElementById("access-token")!.getAttribute("autocomplete")).toBe("current-password");
  });

  it("waits for one native settings call and shows its rejection in the form", async () => {
    const attempt = Promise.withResolvers<unknown>();
    const save = vi.fn(() => attempt.promise);
    const w = loadPage(save);
    await w.happyDOM.waitUntilComplete();
    const form = w.document.querySelector("form")!;
    const server = w.document.getElementById("server") as InstanceType<typeof w.HTMLInputElement>;
    server.value = "box.local";
    form.dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    form.dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    expect(save).toHaveBeenCalledExactlyOnceWith({ patch: { entryUrl: "box.local", accessToken: "" } });
    expect(w.location.hash).toBe("#connecting");
    attempt.reject(new Error("Connection denied"));
    await w.happyDOM.waitUntilComplete();
    expect(w.location.hash).toBe("#setup");
    expect(w.document.getElementById("setup-error")?.textContent).toContain("Connection denied");
    await w.happyDOM.close();
  });

  it("no private-overlay IP literal remains anywhere in the page", () => {
    const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
    expect(html).not.toMatch(/100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b/);
  });
});
