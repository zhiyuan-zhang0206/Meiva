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
});

describe("app Settings host status", () => {
  it.each([
    ["?load=1&unavailable-host=macbook-air&unavailable-host=office-mini#setup", "Unavailable hosts: macbook-air, office-mini"],
    ["?load=2#setup", ""],
  ])("only shows names from this navigation (%s)", async (url, expected) => {
    const w = loadPage(undefined, fixture.setup_config, url);
    try {
      await w.happyDOM.waitUntilComplete();
      expect(w.document.getElementById("setup")?.hasAttribute("hidden")).toBe(false);
      const notice = w.document.getElementById("unavailable-hosts");
      expect(notice?.hasAttribute("hidden")).toBe(expected === "");
      expect(notice?.textContent).toBe(expected);
    } finally {
      await w.happyDOM.close();
    }
  });
});
