import { Window } from "happy-dom";
import { readFileSync } from "node:fs";
import { describe, it, expect, vi } from "vitest";
import path from "node:path";

import fixture from "../../../app/src-tauri/tests/fixtures/app_ipc_payloads.json";

const APP_UI = path.resolve(process.cwd(), "../app/app-ui");

const firstRun = { version: "1.2.3", platform: "android", entryUrl: null, backupUrls: [], triedUrls: [] };

function loadPage(
  save: (args: unknown) => Promise<unknown> = () => Promise.resolve(undefined),
  config: object = firstRun,
  screen = "#setup",
) {
  const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
  const window = new Window({ url: `http://tauri.localhost/index.html${screen}`, settings: { enableJavaScriptEvaluation: true } });
  const tauriWindow = window as Window & {
    __TAURI_INTERNALS__?: {
      invoke: (cmd: string, args?: unknown) => Promise<unknown>;
    };
  };
  tauriWindow.__TAURI_INTERNALS__ = {
    invoke: (command, args) => command === "app_save_settings" ? save(args) :
      Promise.resolve(config),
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
    const backups = w.document.getElementById("backup-servers") as InstanceType<typeof w.HTMLTextAreaElement>;
    backups.value = " https://meiva.example.com \n\n10.0.0.9\n";
    form.dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    form.dispatchEvent(new w.Event("submit", { bubbles: true, cancelable: true }));
    expect(save).toHaveBeenCalledExactlyOnceWith({ patch: { entryUrl: "box.local", backupUrls: ["https://meiva.example.com", "10.0.0.9"], accessToken: "" } });
    expect(w.location.hash).toBe("#connecting");
    attempt.reject(new Error("Connection denied"));
    await w.happyDOM.waitUntilComplete();
    expect(w.location.hash).toBe("#setup");
    expect(w.document.getElementById("setup-error")?.textContent).toContain("Connection denied");
    await w.happyDOM.close();
  });

  it("shows the saved backups and every tried address", async () => {
    const w = loadPage(undefined, fixture.setup_config, "?reason=unreachable#unreachable");
    await w.happyDOM.waitUntilComplete();
    const doc = w.document;
    const backups = doc.getElementById("backup-servers") as InstanceType<typeof w.HTMLTextAreaElement>;
    expect(backups.value).toBe(fixture.setup_config.backupUrls.join("\n"));
    expect([...doc.querySelectorAll("#unreachable-targets li")].map((item) => item.textContent)).toEqual(
      fixture.setup_config.triedUrls,
    );
    expect(doc.getElementById("unreachable")!.hasAttribute("hidden")).toBe(false);
    await w.happyDOM.close();
  });

  it("asks for another computer when only this Mac was tried", async () => {
    const local = "http://127.0.0.1:8280/";
    const w = loadPage(
      undefined,
      { version: "1.2.3", platform: "macos", entryUrl: local, backupUrls: [], triedUrls: [local] },
      "?reason=local-host-down#setup",
    );
    await w.happyDOM.waitUntilComplete();
    const doc = w.document;
    expect(doc.getElementById("setup")!.hasAttribute("hidden")).toBe(false);
    expect(doc.getElementById("setup-intro")!.textContent).toContain("not running on this Mac");
    expect((doc.getElementById("server") as InstanceType<typeof w.HTMLInputElement>).value).toBe("");
    expect(doc.getElementById("setup-retry")!.hasAttribute("hidden")).toBe(false);
    expect(doc.getElementById("setup-cancel")!.hasAttribute("hidden")).toBe(true);
    await w.happyDOM.close();
  });

  it("no private-overlay IP literal remains anywhere in the page", () => {
    const html = readFileSync(path.join(APP_UI, "index.html"), "utf-8");
    expect(html).not.toMatch(/100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b/);
  });
});
