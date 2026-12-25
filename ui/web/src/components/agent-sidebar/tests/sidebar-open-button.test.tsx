import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { visibleAgentTree } from "@/lib/agents/live-tree";
import type { LiveConversationLink } from "@/lib/contracts/types";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";
import { renderWithProviders } from "@/test-support/render";

import { LiveAgentTree } from "../live-tree";
import { SidebarOpenButton } from "../sidebar-open-button";

afterEach(cleanup);

const view = { hidden: false, unread: false, seen_seq: "0", manual_unread_revision: null, has_open_question: false };
const uuid = (n: number) => `0190a000-0000-7000-8000-00000000020${n}` as const;

it("counts the rows the open sidebar marks, leaving hidden Agents out, and shows nothing at zero", () => {
  const agents: readonly LiveConversationLink[] = [
    { agent: uuid(1), alias: "1", chat_view: { ...view, has_open_question: true, unread: true } },
    { agent: uuid(2), alias: "2", parent: { agent: uuid(1) }, chat_view: { ...view, unread: true } },
    { agent: uuid(3), alias: "3", chat_view: { ...view, hidden: true, has_open_question: true } },
    { agent: uuid(4), alias: "4", chat_view: view },
  ];
  const tree = (rows: readonly LiveConversationLink[]) => (
    <LiveChatViewProvider value={{ agents: rows, loading: false }}>
      <ul aria-label="Sidebar roster">
        <LiveAgentTree rows={visibleAgentTree(rows).roots} active={null} onSelect={vi.fn()} />
      </ul>
      <SidebarOpenButton label="Show sidebar" onClick={vi.fn()}>icon</SidebarOpenButton>
    </LiveChatViewProvider>
  );
  const shown = renderWithProviders(tree(agents), { wallNow: () => 0 });

  const marks = within(screen.getByRole("list", { name: "Sidebar roster" })).getAllByRole("img");
  expect(marks).toHaveLength(2);
  const button = screen.getByRole("button", { name: "Show sidebar, 2 agents waiting for you" });
  expect(button.textContent).toBe("icon2");

  shown.rerender(tree(agents.slice(2)));
  expect(screen.getByRole("button", { name: "Show sidebar" }).textContent).toBe("icon");
});
