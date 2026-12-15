import { act, fireEvent, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AgentSidebar } from "@/components/agent-sidebar";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import { liveConversationAddress, type LiveConversationLink } from "@/lib/contracts/types";
import { BREAKPOINT_LG_PX, BREAKPOINT_MD_PX, BREAKPOINT_WIDE_PX } from "@/lib/layout/breakpoint";
import { useStore } from "@/lib/state/store";
import type { LiveContinuationView } from "@/lib/transport/transport-context";
import { fakeBrowser } from "@/test-support/browser";

import { cleanupHomePageTest, homePageProps, HomePageView, resetHomePageTestState, wrap } from "./page-test-mock";

afterEach(cleanupHomePageTest);
beforeEach(resetHomePageTestState);

it.each([true, false])("opens and focuses the selected Agent's schedule list (desktop %s)", async (desktop) => {
  const browser = fakeBrowser({ media: {
    [`(min-width: ${BREAKPOINT_MD_PX}px)`]: desktop,
    [`(min-width: ${BREAKPOINT_LG_PX}px)`]: desktop,
    [`(min-width: ${BREAKPOINT_WIDE_PX}px)`]: desktop,
  } });
  const agents = [
    {
      agent: "0190a000-0000-7000-8000-00000045a121", alias: "42", label: "Quiet", node: "local",
      harness: "claude_code", active_schedules: [],
    },
    {
      agent: "0190a000-0000-7000-8000-00000045a122", alias: "43", label: "Scheduled", node: "remote",
      harness: "claude_code", active_schedules: [{
        source: "platform", id: 7, external_id: null, name: "Check status",
        trigger_kind: "every", status: "scheduled", interval_seconds: 600, cron_expr: null,
        timezone: null, run_at: null, next_launch_at: "2090-12-13T09:00:00Z",
      }],
    },
  ] as const satisfies readonly LiveConversationLink[];
  const base = useStore.getState();
  useStore.setState({ activeId: 42, mobileSidebarOpen: !desktop });
  function Fixture() {
    const address = useStore((state) => state.activeId);
    const agent = agents.find((row) => liveConversationAddress(row) === address);
    const [open, setOpen] = useState(false);
    const continuation: LiveContinuationView | undefined = agent && address !== null ? {
      address, agent: agent.agent, generation: 3, label: agent.label, inspector: agent,
      readDocument: () => Promise.resolve({ content: null, modified_at: null }),
      available: true, loading: false, items: [], status: null, hasActiveWork: false, canSend: false, canStop: false,
      hasMoreOlder: false, loadingOlder: false, readerLoadingOlder: false, loadOlder: vi.fn(),
      submit: () => Promise.resolve(false), stop: vi.fn(),
    } : undefined;
    return <HomePageView {...homePageProps()} AgentSidebar={AgentSidebar}
      liveAgents={agents} selectedAddress={address} continuation={continuation}
      breakpoint={{ isLarge: desktop, isNarrow: !desktop }} contextPanel={{ open, setOpen }} />;
  }
  const rendered = wrap(<BrowserProvider browser={browser}><Fixture /></BrowserProvider>);
  try {
    expect(screen.getAllByRole("button", { name: /active schedule/ })).toHaveLength(1);
    const quiet = screen.getByRole("button", { name: "#42 · Quiet" });
    expect(quiet.getAttribute("aria-current")).toBe("true");
    fireEvent.click(screen.getByRole("button", { name: "1 active schedule" }));
    const panel = await screen.findByTestId("shared-inspector");
    const section = within(panel).getByRole("region", { name: "Schedules" });
    expect(useStore.getState().activeId).toBe(43);
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
    expect(document.activeElement).toBe(section);
    expect(browser.actions.scrolled).toContainEqual({ target: section, block: "start" });
    expect(within(section).getByText("Check status")).toBeTruthy();
    expect(within(section).getByRole("listitem").textContent).toMatch(/every 10m · in \d+y/);
    expect(section.querySelector("time")?.dateTime).toBe("2090-12-13T09:00:00Z");
    expect(within(section).queryByRole("button")).toBeNull();
    expect(within(section).queryByText("Cluster")).toBeNull();

    section.blur();
    if (!desktop) act(() => useStore.setState({ mobileSidebarOpen: true }));
    fireEvent.click(screen.getByRole("button", { name: "1 active schedule" }));
    expect(document.activeElement).toBe(section);
    expect(browser.actions.scrolled.filter(({ target }) => target === section)).toHaveLength(2);
    expect(useStore.getState().mobileSidebarOpen).toBe(false);
  } finally {
    rendered.unmount();
    useStore.setState({ activeId: base.activeId, mobileSidebarOpen: base.mobileSidebarOpen });
  }
});
