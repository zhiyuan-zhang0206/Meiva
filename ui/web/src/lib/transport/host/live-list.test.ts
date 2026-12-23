import { afterEach, describe, expect, it, vi } from "vitest";

import { createLiveChatClient, type ListState } from "./live";
import type { LiveChatAgent } from "./live-wire";
import { fakeAgentList, type ListSnapshot } from "../tests/agent-list";

const HERE: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001", alias: "1", node: "here",
  harness: "claude_code", capabilities: { stop: true },
};
const THERE: LiveChatAgent = { ...HERE, agent: "0190a000-0000-7000-8000-000000000002", alias: "2", node: "there" };

afterEach(() => vi.useRealTimers());

function follow(first: ListSnapshot) {
  const said = { now: first };
  const host = fakeAgentList(() => said.now);
  const session = { roster: null };
  const client = createLiveChatClient(
    () => session,
    () => Promise.reject(new Error("unexpected request")),
    () => Promise.reject(new Error("unexpected stream")),
    (path, signal) => host.open(path, signal),
  );
  let state: ListState | undefined;
  const held = client.followList({ state: (next) => { state = next; } });
  const rows = () => state?.list?.agents.map(({ agent }) => agent);
  const settled = () => vi.advanceTimersByTimeAsync(0);
  const show = async (next: ListSnapshot) => {
    said.now = next;
    host.push();
    await settled();
  };
  return { said, host, client, held, rows, settled, show, state: () => state };
}

describe("the held Agent list", () => {
  it("takes pushed changes, and drops the rows of a Host that becomes unreachable", async () => {
    vi.useFakeTimers();
    const list = follow({ agents: [HERE, THERE] });
    list.held.update({ open: true });
    await list.settled();
    expect(list.rows()).toEqual([HERE.agent, THERE.agent]);

    await list.show({ agents: [HERE], unavailable_hosts: ["there"] });
    expect(list.rows()).toEqual([HERE.agent]);
    expect(() => list.client.prepareSubmit(THERE)).toThrow("unavailable");

    await list.show({ agents: [{ ...HERE, label: "renamed" }, THERE] });
    expect(list.state()?.list?.agents.map(({ label }) => label)).toEqual(["renamed", undefined]);
  });

  it("reconnects after a dropped stream, keeping a Host's rows only until it answers", async () => {
    vi.useFakeTimers();
    const list = follow({ agents: [HERE, THERE] });
    list.held.update({ open: true });
    await list.settled();

    // The new stream starts before its Host has heard from the other one.
    list.said.now = { agents: [HERE], pending_hosts: ["there"] };
    list.host.drop();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(list.host.paths).toHaveLength(2);
    expect(list.rows()).toEqual([HERE.agent, THERE.agent]);

    await list.show({ agents: [HERE] });
    expect(list.rows()).toEqual([HERE.agent]);
  });

  it("holds one stream while anyone wants it and none afterwards", async () => {
    vi.useFakeTimers();
    const list = follow({ agents: [HERE] });
    const other = list.client.followList({});
    list.held.update({ open: true });
    other.update({ open: true });
    await list.settled();
    expect(list.host.held).toBe(1);

    list.held.update({ open: false });
    expect(list.host.held).toBe(1);
    other.close();
    await list.settled();
    expect(list.host.held).toBe(0);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(list.host.paths).toHaveLength(1);
    expect(list.rows()).toEqual([HERE.agent]);
  });
});
