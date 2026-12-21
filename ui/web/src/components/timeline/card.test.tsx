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
import { Bot } from "lucide-react";
import { Profiler } from "react";
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import { act, fireEvent, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { createLazyChunk } from "@/components/content/lazy-chunk";
import { PythonCodeHighlighterProvider } from "@/components/content/python-code";
import { CARD_STICKY_TOP_CLASS, CARD_STICKY_TOP_MASK_CLASS } from "@/lib/layout/layout";
import { renderWithProviders } from "@/test-support/render";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { CardHeader, MessageCard, messageCardConfig, type CardConfig } from "./card";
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
  it("returns null for silent ephemeral system_marker payloads", () => {
    for (const payload of [
      "compact_done",
      "cancelled",
      "status:Cancellation requested.",
      "compact_request:abc",
    ]) {
      expect(messageCardConfig(item("system_note", { source: null, payload }))).toBeNull();
    }
  });

  it("system_note without note_type falls back to Layer 1 default System note card", () => {
    const cfg = messageCardConfig(item("system_note", { payload: "hello" }));
    expect(cfg).not.toBeNull();
    expect(cfg!.rich).toBeNull();
    expect(cfg!.icon?.displayName).toBe("StickyNote");
    expect(cfg!.title).toBe("System note");
    expect(cfg!.fixedDefault).toBe(false);
  });

  it("agent_reasoning → rich=reasoning, collapsed when a None-mode turn is opened", () => {
    const cfg = messageCardConfig(item("reasoning"));
    expect(cfg!.rich).toBe("reasoning");
    // A turn opened by hand keeps its children collapsed.
    expect(cfg!.fixedDefault).toBe(false);
  });

  it("agent_code → rich=code", () => {
    const cfg = messageCardConfig(item("tool_call"));
    expect(cfg!.rich).toBe("code");
  });

  it("attach → Layer 2 meiva paperclip card, collapsed by default", () => {
    const cfg = messageCardConfig(item("system_note", { note_type: "attach", note_harness: "meiva" }));
    expect(cfg).not.toBeNull();
    expect(cfg!.icon?.displayName).toBe("Paperclip");
    expect(cfg!.title).toBe("Attachment");
    expect(cfg!.fixedDefault).toBe(false);
    expect(cfg!.showTimestamp).toBe(true);
  });

  it("code_output → rich=output", () => {
    const cfg = messageCardConfig(item("tool_call_output"));
    expect(cfg!.rich).toBe("output");
  });

  it("agent_chat → Bot icon, no rich, title='Meiva', expanded by default in both primary and secondary contexts", () => {
    const cfg = messageCardConfig(item("assistant_message"));
    expect(cfg!.rich).toBeNull();
    expect(cfg!.icon).toBe(Bot);
    expect(cfg!.title).toBe("Meiva");
    expect(cfg!.fixedDefault).toBe(true);
    expect(cfg!.copy).toBe(true);

    const internalCfg = messageCardConfig(item("assistant_message", { reply_mode: "prefix" }));
    expect(internalCfg!.fixedDefault).toBe(true);
    expect(internalCfg!.copy).toBe(true);
  });

  it("agent_chat partial → title includes '(streaming…)'", () => {
    const cfg = messageCardConfig(item("assistant_message", { partial: true }));
    expect(cfg!.title).toContain("(streaming…)");
  });

  it("agent_chat interrupted → title does not include '(streaming interrupted)'", () => {
    const cfg = messageCardConfig(item("assistant_message", { interrupted: true }));
    expect(cfg!.title).not.toContain("(streaming interrupted)");
  });

  it("inbound_chat source=user → Human", () => {
    const cfg = messageCardConfig(item("user_message", { source: "user" }));
    expect(cfg!.title).toBe("Human");
  });

  it("system_note peer_message → Layer 1 MessagesSquare icon and sender badge", () => {
    const cfg = messageCardConfig(item("system_note", { note_type: "peer_message", source: "agent:42" }));
    expect(cfg!.icon?.displayName).toBe("MessagesSquare");
    expect(cfg!.icon).not.toBe(Bot);
    expect(cfg!.title).toBe("Peer message · agent:42");
    expect(cfg!.fixedDefault).toBe(false);
    expect(cfg!.copy).toBe(true);
  });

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
        input_sender_alias: "9934",
        input_sender_label: "Worker",
      }),
    );
    expect(aliasCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(aliasCfg?.title).toBe("Peer message · Worker");

    const labelCfg = messageCardConfig(
      item("system_note", { note_type: "peer_message", source: `agent:${id}`, input_sender_label: "Gateway Sessions" }),
    );
    expect(labelCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(labelCfg?.title).toBe("Peer message · Gateway Sessions");

    const bothCfg = messageCardConfig(
      item("system_note", {
        note_type: "peer_message",
        source: `agent:${id}`,
        input_sender_alias: "9934",
        input_sender_label: "Gateway Sessions",
      }),
    );
    expect(bothCfg?.icon?.displayName).toBe("MessagesSquare");
    expect(bothCfg?.title).toBe("Peer message · Gateway Sessions");
  });

  it("keeps external peer messages collapsed with MessagesSquare icon and peer badge", () => {
    const cfg = messageCardConfig(item("system_note", { note_type: "peer_message", source: "external_agent:codex" }));
    expect(cfg?.icon?.displayName).toBe("MessagesSquare");
    expect(cfg?.icon).not.toBe(Bot);
    expect(cfg?.title).toBe("Peer message · external_agent:codex");
    expect(cfg?.fixedDefault).toBe(false);
  });

  it("keeps platform_notice and question_answer system_notes collapsed by default", () => {
    const qaCfg = messageCardConfig(item("system_note", { note_type: "question_answer", source: "reply" }));
    expect(qaCfg!.icon?.displayName).toBe("MessageCircleCheck");
    expect(qaCfg!.title).toBe("Question answer");
    expect(qaCfg!.fixedDefault).toBe(false);

    const noticeCfg = messageCardConfig(item("system_note", { note_type: "platform_notice", source: "schedule:1", payload: "status:Tick" }));
    expect(noticeCfg!.title).toBe("System notice");
    expect(noticeCfg!.fixedDefault).toBe(false);
  });

  it("Layer 2 meiva compact notes → differentiated registry labels", () => {
    const cfgSummary = messageCardConfig(item("system_note", { note_type: "compact_summary", note_harness: "meiva" }));
    expect(cfgSummary!.icon?.displayName).toBe("Archive");
    expect(cfgSummary!.title).toBe("Context summary");

    const cfgRequest = messageCardConfig(item("system_note", { note_type: "compact_request", note_harness: "meiva" }));
    expect(cfgRequest!.icon?.displayName).toBe("Minimize2");
    expect(cfgRequest!.title).toBe("Compact request");
  });

  it("system_marker lifecycle_terminate → Terminated with monochrome header", () => {
    const cfg = messageCardConfig(
      item("system_note", { source: "lifecycle_terminate" }),
    );
    expect(cfg!.title).toBe("Terminated");
    expect(cfg!.fixedDefault).toBe(false);
  });

  it("system_marker memory → Memory with monochrome header, collapsed by default", () => {
    for (const src of ["memory", "agent_memory"]) {
      const cfg = messageCardConfig(item("system_note", { source: src }));
      expect(cfg!.title).toBe("Memory");
      expect(cfg!.fixedDefault).toBe(false);
    }
  });

  it("system_marker note → Note with monochrome header, collapsed by default", () => {
    for (const src of [
      "sdk_hint",
      "memory_write_check",
      "agent_id",
      "context",
      "heartbeat",
      "security",
    ]) {
      const cfg = messageCardConfig(item("system_note", { source: src }));
      expect(cfg!.title).toBe("Note");
      expect(cfg!.fixedDefault).toBe(false);
    }
  });

  it("classifies archived notes, background_task, status, error, and unrecognized system_markers as collapsed cards", () => {
    const taskCfg = messageCardConfig(item("system_note", { source: "task", payload: "Task updated" }));
    expect(taskCfg!.title).toBe("Note");
    expect(taskCfg!.fixedDefault).toBe(false);

    for (const src of ["background_task", "task-notification"]) {
      const bgCfg = messageCardConfig(
        item("system_note", { source: src, payload: "status:Task finished" }),
      );
      expect(bgCfg!.title).toBe("Background task");
      expect(bgCfg!.fixedDefault).toBe(false);
    }

    for (const src of [null, "scheduled_wake", "queued_input_revived", "unknown"]) {
      const noticeCfg = messageCardConfig(
        item("system_note", { source: src, payload: "status:Retrying attempt 2" }),
      );
      expect(noticeCfg!.title).toBe("System notice");
      expect(noticeCfg!.fixedDefault).toBe(false);
    }

    const errCfg = messageCardConfig(
      item("system_note", { source: null, payload: "error:boom" }),
    );
    expect(errCfg!.title).toBe("Error");
    expect(errCfg!.fixedDefault).toBe(false);
    expect(errCfg!.ownQuoteBody).toBe(true);

    const switchCfg = messageCardConfig(
      item("system_note", {
        source: "harness_switch",
        payload: "Switched harness: antigravity -> claude_code (claude-sonnet-5-5)",
      }),
    );
    expect(switchCfg!.title).toBe("Harness switch · Antigravity → Claude Code");
    expect(switchCfg!.fixedDefault).toBe(false);
    expect(switchCfg!.ownQuoteBody).toBe(false);

    const unknownHarnessCfg = messageCardConfig(
      item("system_note", { source: "harness_switch", payload: "Switched harness: kimi_code -> meiva" }),
    );
    expect(unknownHarnessCfg!.title).toBe("Harness switch · Kimi Code → Meiva");

    const bareSwitchCfg = messageCardConfig(
      item("system_note", { source: "harness_switch", payload: "Switched harness" }),
    );
    expect(bareSwitchCfg!.title).toBe("Harness switch");

    const unrecognizedCfg = messageCardConfig(
      item("system_note", { source: "future_tag", payload: "raw payload" }),
    );
    expect(unrecognizedCfg!.icon?.displayName).toBe("StickyNote");
    expect(unrecognizedCfg!.title).toBe("System note");
    expect(unrecognizedCfg!.fixedDefault).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// MessageCard
// ---------------------------------------------------------------------------

describe("MessageCard", () => {
  const cfg: CardConfig = {
    rich: null,
    icon: null,
    title: "Test",
    fixedDefault: true,
    showTimestamp: false,
    copy: false,
  };

  it("renders a borderless secondary item wrapper with no vertical accent bar", () => {
    const { container } = render(
      <MessageCard config={cfg}>
        <div data-testid="child">hello</div>
      </MessageCard>,
    );
    const frame = container.firstElementChild;
    expect(frame?.className).not.toContain("border-l-2");
    expect(frame?.querySelector('[data-testid="card-accent"]')).toBeNull();
  });

  // meiva:note
  // MessageCard is only the borderless secondary container: any hover chrome
  // belongs to TimelineRow, so MessageCard never mounts group/msgcard or extra
  // sibling chrome elements of its own.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  it("renders the container alone — hover chrome belongs to the row, not the card", () => {
    const { container } = render(
      <MessageCard config={cfg}>
        <div data-testid="child">hello</div>
      </MessageCard>,
    );
    const frame = container.firstElementChild;
    expect(frame?.className).toContain("relative");
    expect(frame?.className).not.toContain("group/msgcard");
    expect(frame?.children).toHaveLength(1);
  });
});

describe("ItemTimestamp", () => {
  it("renders the message wording and titles the exact absolute time", () => {
    const wallNow = () => Date.parse("2026-12-19T18:44:10Z");
    renderWithProviders(<ItemTimestamp iso="2026-12-19T18:41:00Z" />, { wallNow });

    const stamp = screen.getByText("3 minutes ago");
    expect(stamp.tagName).toBe("TIME");
    expect(stamp.getAttribute("dateTime")).toBe("2026-12-19T18:41:00Z");
    expect(stamp.getAttribute("title")).toBe("2026-12-19 Sat 18:41:00");
    expect(stamp.getAttribute("aria-label")).toBe(
      "3 minutes ago (2026-12-19 Sat 18:41:00)",
    );
  });

  it("re-renders only when the visible label changes, not on every tick", () => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    let wall = Date.parse("2026-12-19T18:44:10Z");
    const wallNow = () => wall;
    let renders = 0;

    renderWithProviders(
      <Profiler id="stamp" onRender={() => {
        renders += 1;
      }}>
        <ItemTimestamp iso="2026-12-19T18:41:00Z" />
      </Profiler>,
      { wallNow },
    );

    expect(screen.getByText("3 minutes ago")).toBeTruthy();
    const mounted = renders;

    wall += 1_000;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(renders).toBe(mounted);

    wall = Date.parse("2026-12-19T18:45:00Z");
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(screen.getByText("4 minutes ago")).toBeTruthy();
    expect(renders).toBe(mounted + 1);

    wall = Date.parse("2026-12-19T18:45:59Z");
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(renders).toBe(mounted + 1);
  });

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

  it("turns Just now into 1 minute ago at the minute boundary", () => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    let wall = Date.parse("2026-12-19T18:43:59Z");
    renderWithProviders(<ItemTimestamp iso="2026-12-19T18:43:00Z" />, {
      wallNow: () => wall,
    });
    expect(screen.getByText("Just now")).toBeTruthy();

    wall += 1_000;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(screen.getByText("1 minute ago")).toBeTruthy();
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
  // meiva:note
  // The item timestamp left the header when it moved to the card's hover footer, so the header carries only the toggle chrome; the stamp's own placement is asserted at the TimelineView level.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/card-chrome.md
  it("carries no item timestamp — the stamp lives in the card's hover footer", () => {
    const event = item("system_note", {
      source: "sdk_hint",
      created_at: "2026-10-06T13:39:25+00:00",
    });
    const { container, getByTestId } = renderWithQuery(
      <CardHeader item={event} config={messageCardConfig(event)!} expanded={false} onToggle={noop} />,
    );
    expect(container.querySelector("time")).toBeNull();
    const toggle = getByTestId("card-toggle");
    expect(toggle.classList.contains("flex-wrap")).toBe(true);
    expect(toggle.classList.contains("w-fit")).toBe(true);
    expect(toggle.classList.contains("max-w-full")).toBe(true);
    expect(toggle.classList.contains("cursor-pointer")).toBe(true);
    expect(toggle.classList.contains("w-full")).toBe(false);
  });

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

  const baseItem = item("assistant_message", { payload: "test" });

  it("renders title and chevron for a non-rich config", () => {
    const cfg = messageCardConfig(baseItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={baseItem} config={cfg} expanded={true} onToggle={noop} />,
    );
    expect(container.textContent).toBe("Meiva");
    expect(container.querySelectorAll("svg.lucide-chevron-right")).toHaveLength(1);
  });

  it("collapsed state → aria-expanded=false, data-expanded=false, no title (no hover tooltip)", () => {
    const cfg = messageCardConfig(baseItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={baseItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    const btn = container.querySelector("button")!;
    expect(btn.getAttribute("aria-expanded")).toBe("false");
    expect(btn.getAttribute("data-expanded")).toBe("false");
    expect(btn.getAttribute("title")).toBeNull();
  });

  it("expanded state → aria-expanded=true, data-expanded=true, no title (no hover tooltip)", () => {
    const cfg = messageCardConfig(baseItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={baseItem} config={cfg} expanded={true} onToggle={noop} />,
    );
    const btn = container.querySelector("button")!;
    expect(btn.getAttribute("aria-expanded")).toBe("true");
    expect(btn.getAttribute("data-expanded")).toBe("true");
    expect(btn.getAttribute("title")).toBeNull();
  });

  it("hovering or focusing the toggle warms the code-highlighter chunk (intent prefetch)", () => {
    // meiva:note
    // Regression coverage: this wiring had no assertion that pointer-enter/focus actually invokes the prefetch, only that a mocked no-op did not blow up. Each event gets a fresh chunk and that chunk's import is the probe, so a header wired to anything else never calls it.
    // meiva:link ui/web/src/docs/frontend-components/code-blocks.md
    const cfg = messageCardConfig(baseItem)!;

    const hoverImport = vi.fn(() => new Promise<never>(() => undefined));
    const hoverChunk = createLazyChunk({ name: "test-highlighter", importModule: hoverImport });
    const hover = renderWithQuery(
      <PythonCodeHighlighterProvider value={hoverChunk}>
        <CardHeader item={baseItem} config={cfg} expanded={false} onToggle={noop} />
      </PythonCodeHighlighterProvider>,
    );
    fireEvent.pointerEnter(hover.getByTestId("card-toggle"));
    expect(hoverImport).toHaveBeenCalledTimes(1);
    hover.unmount();

    const focusImport = vi.fn(() => new Promise<never>(() => undefined));
    const focusChunk = createLazyChunk({ name: "test-highlighter", importModule: focusImport });
    const focus = renderWithQuery(
      <PythonCodeHighlighterProvider value={focusChunk}>
        <CardHeader item={baseItem} config={cfg} expanded={false} onToggle={noop} />
      </PythonCodeHighlighterProvider>,
    );
    fireEvent.focus(focus.getByTestId("card-toggle"));
    expect(focusImport).toHaveBeenCalledTimes(1);
  });

  it("renders plain 'System note' label without a line count", () => {
    const sysItem = item("system_note", {
      payload: "line1\nline2\nline3",
    });
    const cfg = messageCardConfig(sysItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={sysItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("System note");
    expect(container.textContent).not.toContain("lines");
  });

  it.each([
    ["tool_call", { source: "shell:run", payload: "echo hi" }],
    ["tool_call", { source: "run_command", payload: "{\"command\":\"pnpm test\"}" }],
    ["tool_call_output", { payload: "line 1\nline 2" }],
    ["reasoning", { payload: "thinking" }],
    ["assistant_message", { reply_mode: "prefix", payload: "internal note" }],
  ] as const)("makes expanded %s CardHeader sticky below TurnBlock header and non-sticky when collapsed", (kind, overrides) => {
    const workItem = item(kind, overrides);
    const cfg = messageCardConfig(workItem)!;
    const onToggle = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container, getByTestId, rerender } = render(
      <QueryClientProvider client={qc}>
        <CardHeader item={workItem} config={cfg} expanded={false} onToggle={onToggle} />
      </QueryClientProvider>,
    );

    const header = container.querySelector<HTMLElement>("[data-card-header]")!;
    const toggle = getByTestId("card-toggle");
    expect(header.getAttribute("data-expanded")).toBe("false");
    expect(header.classList.contains("sticky")).toBe(false);
    expect(header.classList.contains("z-10")).toBe(false);
    expect(header.classList.contains("bg-background")).toBe(false);
    expect(header.classList.contains(CARD_STICKY_TOP_CLASS)).toBe(false);
    expect(toggle.classList.contains("sticky")).toBe(false);

    rerender(
      <QueryClientProvider client={qc}>
        <CardHeader item={workItem} config={cfg} expanded={true} onToggle={onToggle} />
      </QueryClientProvider>,
    );
    expect(header.getAttribute("data-expanded")).toBe("true");
    expect(header.classList.contains("sticky")).toBe(true);
    expect(header.classList.contains("z-10")).toBe(true);
    expect(header.classList.contains("bg-background")).toBe(true);
    expect(header.classList.contains(CARD_STICKY_TOP_CLASS)).toBe(true);
    for (const cls of CARD_STICKY_TOP_MASK_CLASS.split(" ")) {
      expect(header.classList.contains(cls)).toBe(true);
    }
    expect(toggle.classList.contains("sticky")).toBe(false);
    expect(toggle.classList.contains("w-fit")).toBe(true);

    fireEvent.click(toggle);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });

  it("renders CardHeader with peer badge for a named and aliased peer_message", () => {
    const id = "0190a000-0000-7000-8000-00000000f00f";
    const inboundItem = item("system_note", {
      note_type: "peer_message",
      source: `agent:${id}`,
      input_sender_label: "Claude Duet",
      input_sender_alias: "17",
      payload: "Status update",
    });
    const cfg = messageCardConfig(inboundItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={inboundItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toContain("Peer message · Claude Duet (#17)");
  });
});
