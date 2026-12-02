import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProfileSseTransport } from "./sse-share";
import type { SseChannel, SseListener } from "./sse-plan";
import { FakeNetwork, FakeTab, READY } from "./tests/fake-stream";
import { ScriptedAuth } from "./tests/scripted-auth";

const UNION_DEBOUNCE_MS_FOR_TEST = 250;

function tab(
  network: FakeNetwork,
  options: { merged?: SseChannel[]; solo?: boolean; timeline?: boolean; visible?: boolean } = {},
) {
  const fake = new FakeTab({
    network,
    capability: options.solo ? "legacy" : "shared",
    wallNow: () => Date.now(),
    secureContext: true,
  });
  const auth = new ScriptedAuth();
  const invalidations = { count: 0 };
  const transport = new ProfileSseTransport(
    fake.transport,
    {
      checkAuth: auth.checkAuth,
      sessionInvalid: () => {
        invalidations.count += 1;
      },
    },
    {
      base: "http://gateway.test",
      merged: new Set(options.merged ?? []),
      solo: options.solo ?? false,
      timeline: options.timeline ?? false,
      visible: options.visible ?? false,
    },
  );
  const listen = (ch: "system" | "systemAll", activeId: number | null = null) => {
    const onFrame = vi.fn<(raw: string) => void>();
    const onState = vi.fn<(state: "open" | "reconnecting" | "closed") => void>();
    const onGap = vi.fn<(dropped: number) => void>();
    const listener: SseListener = { onFrame, onState, onGap };
    const unsubscribe = transport.subscribe(ch, listener, activeId);
    const setInterest = (nextId: number | null) => transport.setInterest(listener, nextId);
    return { onFrame, onState, onGap, setInterest, unsubscribe };
  };
  return { transport, fake, auth, invalidations, sources: fake.sources, document: fake.page, listen };
}

async function settle(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("profile SSE transport", () => {
  it("only the leader constructs sources and relays open state, heartbeat, and frames", async () => {
    const network = new FakeNetwork();
    const leader = tab(network);
    const follower = tab(network);
    leader.listen("system");
    const received = follower.listen("system");
    await settle();

    expect(leader.transport.isLeader()).toBe(true);
    expect(follower.transport.isLeader()).toBe(false);
    expect(leader.sources.map((source) => new URL(source.url).pathname)).toEqual(["/api/system"]);
    expect(follower.sources).toHaveLength(0);
    leader.sources[0].open();
    leader.sources[0].frame('{"role":"heartbeat"}');
    leader.sources[0].frame('{"role":"agent_started"}');
    expect(received.onState).toHaveBeenCalledWith("open");
    expect(received.onFrame.mock.calls.map(([raw]) => raw)).toEqual([
      '{"role":"heartbeat"}', '{"role":"agent_started"}',
    ]);
    leader.transport.dispose();
    follower.transport.dispose();
    await settle();
  });

  it("promotes a waiting visible tab after leader close", async () => {
    const network = new FakeNetwork();
    const leader = tab(network);
    const follower = tab(network);
    leader.listen("system");
    const received = follower.listen("system");
    await settle();
    leader.sources[0].open();

    leader.transport.dispose();
    await settle();
    expect(leader.sources.every((source) => source.readyState === READY.CLOSED)).toBe(true);
    expect(follower.transport.isLeader()).toBe(true);
    expect(follower.sources).toHaveLength(1);
    expect(received.onState).toHaveBeenLastCalledWith("reconnecting");
    follower.sources[0].open();
    expect(received.onState).toHaveBeenLastCalledWith("open");
    follower.transport.dispose();
    await settle();
  });

  it("hide aborts a pending lock, closes a held lock, and show requests again", async () => {
    const network = new FakeNetwork();
    const leader = tab(network);
    const follower = tab(network);
    leader.listen("system");
    follower.listen("system");
    await settle();
    follower.document.show(false);
    leader.document.show(false);
    await settle();
    expect(leader.sources.every((source) => source.readyState === READY.CLOSED)).toBe(true);
    expect(follower.sources).toHaveLength(0);

    follower.document.show(true);
    await settle();
    expect(follower.transport.isLeader()).toBe(true);
    expect(follower.sources).toHaveLength(1);
    leader.transport.dispose();
    follower.transport.dispose();
    await settle();
  });

  it("opens a sorted detail union and removes changed or stale interests", async () => {
    const network = new FakeNetwork();
    const leader = tab(network);
    const follower = tab(network);
    leader.listen("systemAll", 7);
    const detail = follower.listen("systemAll", 3);
    await settle();
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources.at(-1)?.url).toContain("/api/system/all?agents=3,7");
    leader.sources.at(-1)?.open();
    const firstDetail = leader.sources.at(-1);

    detail.unsubscribe();
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(firstDetail?.readyState).toBe(READY.CLOSED);
    expect(leader.sources.at(-1)?.url).toContain("/api/system/all?agents=7");
    expect(leader.sources.at(-1)?.readyState).toBe(READY.CONNECTING);

    follower.listen("systemAll", 3);
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources.at(-1)?.url).toContain("/api/system/all?agents=3,7");
    // meiva:note
    // Simulate a crashed tab: it cannot send leave or answer pings.
    follower.fake.channels[0].close();
    await vi.advanceTimersByTimeAsync(50_250);
    expect(leader.sources.at(-1)?.url).toContain("/api/system/all?agents=7");
    leader.transport.dispose();
    follower.transport.dispose();
    await settle();
  });

  it("mirrors errors without a follower auth probe or follower source", async () => {
    const network = new FakeNetwork();
    const leader = tab(network);
    const follower = tab(network);
    leader.listen("system");
    const received = follower.listen("system");
    await settle();
    leader.sources[0].error(READY.CONNECTING);
    expect(received.onState).toHaveBeenCalledWith("reconnecting");
    leader.sources[0].error(READY.CLOSED);
    await settle();
    expect(received.onState).toHaveBeenCalledWith("closed");
    expect(leader.auth.probes).toBe(1);
    expect(follower.auth.probes).toBe(0);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(leader.sources).toHaveLength(2);
    expect(follower.sources).toHaveLength(0);
    leader.transport.dispose();
    follower.transport.dispose();
    await settle();
  });

  it("does not replay a stale open after a restart changes the state", async () => {
    const leader = tab(new FakeNetwork());
    leader.listen("system");
    await settle();
    leader.sources[0].open();
    const late = leader.listen("system");
    leader.transport.restart("system");
    leader.transport.restart("system");
    await settle();

    expect(late.onState.mock.calls.map(([state]) => state)).toEqual(["reconnecting"]);
    expect(leader.sources.filter((source) => source.url.endsWith("/api/system"))).toHaveLength(2);
    leader.transport.dispose();
    await settle();
  });

  it("handles a non-abort Web Lock rejection without an unhandled promise", async () => {
    const network = new FakeNetwork();
    const failure = new Error("lock manager failed");
    network.locks.failure = failure;
    const failed = tab(network);
    failed.listen("system");
    await settle();
    expect(failed.transport.isLeader()).toBe(false);
    expect(failed.sources).toHaveLength(0);
    expect(failed.fake.errors).toEqual([{ message: "[sse-share] Web Lock failed", cause: failure }]);
    failed.transport.dispose();
  });

  it("clears leadership when the lock callback throws", async () => {
    const failed = tab(new FakeNetwork());
    failed.fake.failNextSourceOnPath("/api/system");
    failed.listen("system");
    await settle();
    expect(failed.transport.isLeader()).toBe(false);
    expect(failed.sources).toHaveLength(0);
    expect(failed.fake.errors).toEqual([
      { message: "[sse-share] Web Lock failed", cause: expect.any(Error) as unknown },
    ]);
    failed.transport.dispose();
  });

  it("carries every merged channel on one source, without the per-channel slots", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["system", "systemAll"] });
    leader.listen("system");
    await settle();
    expect(leader.sources).toHaveLength(1);
    const url = new URL(leader.sources[0].url);
    expect(url.pathname).toBe("/api/stream");
    expect(url.searchParams.get("channels")).toBe("global,all");
    expect(url.searchParams.get("agents")).toBe("0");
    leader.transport.dispose();
    await settle();
  });

  it("reopens the merged source with the union when the selection changes", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["system", "systemAll"] });
    leader.listen("system");
    leader.listen("systemAll", 7);
    await settle();
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    const urls = leader.sources.map((source) => new URL(source.url).searchParams.get("agents"));
    expect(urls).toEqual(["0", "7"]);
    leader.transport.dispose();
    await settle();
  });

  it("hands each wire channel to its subscribers in the shape they already parse", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["system", "systemAll"] });
    const system = leader.listen("system");
    const detail = leader.listen("systemAll", 3);
    await settle();
    const source = leader.sources[0];
    source.open();
    source.frame('{"ch":"global","events":[{"role":"label_updated","agent_id":3}]}');
    source.frame('{"ch":"all","events":[{"role":"chat_delta"},{"role":"idle"}]}');

    expect(system.onFrame.mock.calls.map(([raw]) => raw)).toEqual([
      '{"role":"label_updated","agent_id":3}',
    ]);
    expect(detail.onFrame.mock.calls.map(([raw]) => raw)).toEqual([
      '[{"role":"chat_delta"},{"role":"idle"}]',
    ]);
    leader.transport.dispose();
    await settle();
  });

  it("degrades only the channel an error frame names", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["system", "systemAll"] });
    const system = leader.listen("system");
    const detail = leader.listen("systemAll", 3);
    await settle();
    const source = leader.sources[0];
    source.open();
    source.frame('{"ch":"all","error":"event stream interrupted: ConnectionError"}');
    expect(detail.onState).toHaveBeenLastCalledWith("reconnecting");
    expect(system.onState).toHaveBeenLastCalledWith("open");
    expect(leader.sources[0].readyState).toBe(READY.OPEN);
    expect(leader.fake.warnings).toEqual([
      "[sse-share] channel systemAll degraded: event stream interrupted: ConnectionError",
    ]);
    leader.transport.dispose();
    await settle();
  });

  it("reports a shed count as a gap without inventing frames", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["system", "systemAll"] });
    const detail = leader.listen("systemAll", 3);
    await settle();
    leader.sources[0].frame('{"ch":"all","events":[],"dropped":4}');
    expect(detail.onGap).toHaveBeenCalledWith(4);
    expect(detail.onFrame).not.toHaveBeenCalled();
    leader.transport.dispose();
    await settle();
  });

  it("owns the merged source alone when the page has no lock manager", async () => {
    const solo = tab(new FakeNetwork(), { merged: ["system", "systemAll"], solo: true });
    const received = solo.listen("system");
    await settle();
    expect(solo.transport.isLeader()).toBe(true);
    expect(solo.sources).toHaveLength(1);
    solo.sources[0].open();
    solo.sources[0].frame('{"ch":"global","events":[{"role":"agent_spawned"}]}');
    expect(received.onState).toHaveBeenCalledWith("open");
    expect(received.onFrame.mock.calls.map(([raw]) => raw)).toEqual(['{"role":"agent_spawned"}']);
    solo.document.show(false);
    await settle();
    expect(solo.sources[0].readyState).toBe(READY.CLOSED);
    solo.document.show(true);
    await settle();
    expect(solo.sources).toHaveLength(2);
    expect(solo.sources[1].readyState).toBe(READY.CONNECTING);
    solo.transport.dispose();
    await settle();
  });

  it("opens a systemAll-only timeline stream immediately with the active agent instead of agents=0", async () => {
    const leader = tab(new FakeNetwork(), { merged: ["systemAll"], timeline: true });
    const detail = leader.listen("systemAll", 7);
    await settle();
    expect(leader.sources).toHaveLength(1);
    const first = new URL(leader.sources[0].url);
    expect(first.pathname).toBe("/api/stream");
    expect(first.searchParams.get("channels")).toBe("all");
    expect(first.searchParams.get("agents")).toBe("7");
    expect(first.searchParams.get("timeline")).toBe("2");

    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources).toHaveLength(1);

    detail.unsubscribe();
    const empty = leader.listen("systemAll", null);
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources[0].readyState).toBe(READY.CLOSED);
    expect(empty.onState).toHaveBeenLastCalledWith("closed");
    leader.transport.dispose();
    await settle();
  });

  it("visible=true&timeline=2 stays connected across visible agent switches and pins hidden agents only", async () => {
    const network = new FakeNetwork();
    const leader = tab(network, { merged: ["systemAll"], timeline: true, visible: true });
    const follower = tab(network, { merged: ["systemAll"], timeline: true, visible: true });

    const leaderSub = leader.listen("systemAll", null);
    const followerSub = follower.listen("systemAll", null);
    await settle();

    expect(leader.sources).toHaveLength(1);
    const initial = new URL(leader.sources[0].url);
    expect(initial.pathname).toBe("/api/stream");
    expect(initial.searchParams.get("channels")).toBe("all");
    expect(initial.searchParams.get("visible")).toBe("true");
    expect(initial.searchParams.get("timeline")).toBe("2");
    expect(initial.searchParams.has("agents")).toBe(false);
    leader.sources[0].open();

    leaderSub.setInterest(null);
    followerSub.setInterest(null);
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST * 4);
    expect(leader.sources).toHaveLength(1);
    expect(leader.sources[0].readyState).toBe(READY.OPEN);

    followerSub.setInterest(99);
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources).toHaveLength(2);
    const pinned = new URL(leader.sources[1].url);
    expect(pinned.searchParams.get("visible")).toBe("true");
    expect(pinned.searchParams.get("agents")).toBe("99");
    expect(pinned.searchParams.get("timeline")).toBe("2");
    expect(leader.sources[0].readyState).toBe(READY.CLOSED);
    leader.sources[1].open();

    followerSub.setInterest(null);
    await vi.advanceTimersByTimeAsync(UNION_DEBOUNCE_MS_FOR_TEST);
    expect(leader.sources).toHaveLength(3);
    const unpinned = new URL(leader.sources[2].url);
    expect(unpinned.searchParams.get("visible")).toBe("true");
    expect(unpinned.searchParams.has("agents")).toBe(false);
    expect(unpinned.searchParams.get("timeline")).toBe("2");

    leader.transport.dispose();
    follower.transport.dispose();
    await settle();
  });
});
