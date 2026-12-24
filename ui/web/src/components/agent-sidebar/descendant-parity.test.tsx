import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { DescendantTree } from "@/components/agents/descendant-tree";
import { descendantTree } from "@/lib/agents/descendants";
import { visibleAgentTree } from "@/lib/agents/live-tree";
import type { LiveConversationLink } from "@/lib/contracts/types";
import { LiveChatViewProvider } from "@/lib/transport/transport-context";
import { renderWithProviders } from "@/test-support/render";

import { LiveAgentTree } from "./live-tree";


afterEach(cleanup);

it("shows the same visible descendants and nesting as the sidebar", () => {
  const root = "0190a000-0000-7000-8000-000000000101";
  const hidden = "0190a000-0000-7000-8000-000000000102";
  const child = "0190a000-0000-7000-8000-000000000103";
  const grandchild = "0190a000-0000-7000-8000-000000000104";
  const idleChild = "0190a000-0000-7000-8000-000000000105";
  const agents: readonly LiveConversationLink[] = [
    { agent: root, alias: "10" },
    { agent: hidden, alias: "20", parent: { agent: root },
      chat_view: { hidden: true, unread: false, seen_seq: "0", manual_unread_revision: null, has_open_question: false } },
    { agent: child, alias: "30", parent: { agent: hidden }, active: true, working: false, liveness: "active" },
    { agent: grandchild, alias: "40", parent: { agent: child }, active: true, working: true, liveness: "working" },
    { agent: idleChild, alias: "50", parent: { agent: root }, active: false, working: false, liveness: "idle" },
  ];
  const onSelect = vi.fn();
  renderWithProviders(
    <LiveChatViewProvider value={{ agents, loading: false }}>
      <ul aria-label="Sidebar roster">
        <LiveAgentTree rows={visibleAgentTree(agents).roots} active={10} onSelect={vi.fn()} />
      </ul>
      <DescendantTree nodes={descendantTree(root, agents, undefined)} total={2} onSelect={onSelect} />
    </LiveChatViewProvider>,
    { wallNow: () => 0 },
  );

  const sidebar = within(screen.getByRole("list", { name: "Sidebar roster" }));
  const tree = within(screen.getByTestId("descendant-tree"));
  expect(sidebar.getByRole("button", { name: "#50" })).toBeTruthy();
  expect(tree.queryByRole("button", { name: "#50" })).toBeNull();
  for (const view of [sidebar, tree]) {
    expect(view.queryByText("#20")).toBeNull();
    const branch = view.getByRole("button", { name: "#30" }).closest("li")!;
    expect(within(branch).getByRole("button", { name: "#40 Working" })).toBeTruthy();
  }
  fireEvent.click(tree.getByRole("button", { name: "#40 Working" }));
  expect(onSelect).toHaveBeenCalledWith(grandchild);
});
