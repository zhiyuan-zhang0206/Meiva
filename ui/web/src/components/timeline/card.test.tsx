/**
 * card.tsx — unit tests for MessageCard, CardHeader, messageCardConfig,
 * and the rich summary components.
 *
 * Historical quarantine root cause: live-clock renders here (useNow's 100ms
 * setInterval) leaked past the file's end because `globals: false` prevented
 * automatic cleanup. A tick after happy-dom teardown surfaced as an unhandled
 * "ReferenceError: window is not defined" from react-dom's scheduler under
 * CI's parallel forks. The fix landed in vitest.setup.ts as
 * afterEach(cleanup), which unmounts and clears those intervals per test.
 */
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import { act, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { renderWithProviders } from "@/test-support/render";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { messageCardConfig } from "./card";
import { ServerClockOffset } from "./model/reasoning-clock";
import { TimelineRow } from "./row";
import { ItemTimestamp } from "./timestamp";
import type { BackendTimelineItem } from "@/lib/contracts/types";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function item(
  kind: BackendTimelineItem["kind"],
  overrides: Partial<BackendTimelineItem> = {},
): BackendTimelineItem {
  return {
    item_id: "0.0",
    kind,
    source: null,
    payload: "",
    created_at: new Date().toISOString(),
    inbound_id: null,
    show_timestamp: true,
    ...overrides,
  };
}

// eslint-disable-next-line @typescript-eslint/no-empty-function
const noop = () => {};

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

// ---------------------------------------------------------------------------
// messageCardConfig
// ---------------------------------------------------------------------------

describe("messageCardConfig", () => {

  it("resolves peer_message sender label and alias cleanly", () => {
    const id = "0190a000-0000-7000-8000-00000000f00f";
    const inbound = item("system_note", { note_type: "peer_message", source: `agent:${id}` });

    const unknownCfg = messageCardConfig(inbound);
    expect(unknownCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(unknownCfg?.title).toBe(`Peer message · agent:${id}`);

    const aliasCfg = messageCardConfig(
      item("system_note", {
        note_type: "peer_message",
        source: `agent:${id}`,
        input_sender_alias: "9103",
        input_sender_label: "Worker",
      }),
    );
    expect(aliasCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(aliasCfg?.title).toBe("Peer message · Worker (#9103)");

    const labelCfg = messageCardConfig(
      item("system_note", { note_type: "peer_message", source: `agent:${id}`, input_sender_label: "Gateway Sessions" }),
    );
    expect(labelCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(labelCfg?.title).toBe("Peer message · Gateway Sessions");

    const bothCfg = messageCardConfig(
      item("system_note", {
        note_type: "peer_message",
        source: `agent:${id}`,
        input_sender_alias: "9103",
        input_sender_label: "Gateway Sessions",
      }),
    );
    expect(bothCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(bothCfg?.title).toBe("Peer message · Gateway Sessions (#9103)");
  });
});

describe("ItemTimestamp", () => {

  it("shifts relative time by the timeline's server clock offset", () => {
    const wallNow = () => Date.parse("2026-12-19T18:40:00Z");
    renderWithProviders(<ItemTimestamp iso="2026-12-19T18:41:00Z" />, {
      wallNow,
      wrapper: ({ children }) => (
        <ServerClockOffset.Provider value={240_000}>
          {children}
        </ServerClockOffset.Provider>
      ),
    });

    expect(screen.getByText("3 minutes ago")).toBeTruthy();
  });

  it("server-renders the exact absolute time and hydrates to the relative label", async () => {
    const iso = "2026-12-19T18:41:00Z";
    const tree = (wallNow: () => number) => (
      <WallClockProvider wallNow={wallNow}>
        <ItemTimestamp iso={iso} />
      </WallClockProvider>
    );
    const serverHtml = renderToString(tree(() => Date.parse("2030-01-01T00:00:00Z")));
    expect(serverHtml).toContain("2026-12-19 Sat 18:41:00");
    expect(serverHtml).not.toContain("minutes ago");

    const container = document.createElement("div");
    container.innerHTML = serverHtml;
    document.body.appendChild(container);
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => undefined);
    onTestFinished(() => {
      errorSpy.mockRestore();
      container.remove();
    });

    let root: ReturnType<typeof hydrateRoot> | null = null;
    await act(async () => {
      root = hydrateRoot(container, tree(() => Date.parse("2026-12-19T18:44:10Z")));
      await Promise.resolve();
    });
    expect(errorSpy).not.toHaveBeenCalled();
    const stamp = container.querySelector("time");
    expect(stamp?.textContent).toBe("3 minutes ago");
    expect(stamp?.getAttribute("aria-label")).toBe(
      "3 minutes ago (2026-12-19 Sat 18:41:00)",
    );
    expect(stamp?.getAttribute("title")).toBe("2026-12-19 Sat 18:41:00");
    await act(async () => {
      root?.unmount();
      await Promise.resolve();
    });
  });

  it("re-renders relative labels and the midnight rollover from one shared page clock", () => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    let wall = Date.parse("2026-12-19T23:30:00Z");
    let reads = 0;
    const wallNow = () => {
      reads += 1;
      return wall;
    };

    renderWithProviders(
      <>
        <ItemTimestamp iso="2026-12-19T22:00:00Z" />
        <ItemTimestamp iso="2026-12-19T23:29:30Z" />
      </>,
      { wallNow },
    );

    expect(screen.getByText("22:00")).toBeTruthy();
    expect(screen.getByText("Just now")).toBeTruthy();

    reads = 0;
    wall = Date.parse("2026-12-20T00:30:00Z");
    act(() => {
      vi.advanceTimersByTime(1_000);
    });

    expect(reads).toBe(1);
    expect(screen.getByText("Yesterday 22:00")).toBeTruthy();
    expect(screen.getByText("Yesterday 23:29")).toBeTruthy();
    expect(screen.getAllByTitle(/^2026-12-19 Sat /)).toHaveLength(2);
  });
});

// ---------------------------------------------------------------------------
// CardHeader
// ---------------------------------------------------------------------------

describe("CardHeader", () => {

  it("a row of a kind this build does not know renders nothing, not an empty row", () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(noop);
    const unknown = item("assistant_message", { payload: "x" });
    (unknown as { kind: string }).kind = "from_a_newer_backend";
    const { container } = renderWithQuery(
      <TimelineRow
        item={unknown}
        config={messageCardConfig(unknown)}
        expanded={false}
        copyable={false}
        onToggle={noop}
      />,
    );
    expect(container.querySelector(".timeline-item")).toBeNull();
    expect(container.textContent).toBe("");
    expect(warn).toHaveBeenCalledWith(
      "[timeline] TimelineRow: unknown item kind",
      "from_a_newer_backend",
    );
    warn.mockRestore();
  });
});
