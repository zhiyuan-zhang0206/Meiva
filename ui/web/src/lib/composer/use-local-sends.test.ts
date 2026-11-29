import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { BackendTimelineItem, PendingInbound } from "@/lib/contracts/types";
import { projectLocalSends, reconcileLocalSends, useLocalSends, type LocalSend } from "./use-local-sends";

const sentAt = Date.parse("2026-11-28T14:00:00Z");
const canonical = (id: number, key?: string): BackendTimelineItem => ({
  item_id: `${id}.0`,
  inbound_id: id,
  kind: "inbound_chat",
  source: "user",
  payload: "same text",
  show_timestamp: true,
  created_at: new Date(sentAt + 3_000).toISOString(),
  browser_send_id: key,
});
const queued = (id: number, browser_send_id: string): PendingInbound => ({
  id, browser_send_id, source: "user", sender: "user", content: "same text",
  images: null, created_at: new Date(sentAt + 1000).toISOString(),
});
const send = (id: string): LocalSend => ({
  request: { agentId: 5, clientMessageId: id, content: "same text", fileIds: [], files: [], sentAt },
  delivery: { state: "sending" }, operationKey: id, files: [],
});

describe("local send projection", () => {
  it("replaces only the exact sending row and keeps unclaimed sends at the tail even under clock skew", () => {
    const first = send("first");
    const second = send("second");
    const remote = canonical(6, "different-browser");
    const result = projectLocalSends([remote, canonical(9, "second")], [
      queued(8, "first"), queued(9, "second"), queued(10, "another-browser"),
    ], [first, second], "first");
    expect(result.items.map((i) => i.item_id)).toEqual(["6.0", "9.0", "_local.first"]);
    expect(result.items[2].startsLocalWork).toBe(true);
    expect(result.items[0]).toBe(remote);
    expect([...result.canonical]).toEqual(["second"]);
    expect(result.pending.map((p) => p.id)).toEqual([10]);
  });

  it("keeps failed content and attachment metadata under the original identity", () => {
    const files = [{ name: "notes.txt", size: 12, content_type: "text/plain", url: "" }];
    const lost: LocalSend = { ...send("lost"), files, delivery: { state: "unknown" } };
    const failed = projectLocalSends([], [], [lost]);
    expect(failed.items[0]).toMatchObject({
      browser_send_id: "lost", payload: "same text", files, localSend: { state: "unknown" },
    });
  });

  it("uses a receipt's durable inbound ID when older servers omit the browser key", () => {
    const delivered: LocalSend = { ...send("original"), delivery: { state: "accepted", inboundId: 8 } };
    const result = projectLocalSends([canonical(8)], [], [delivered]);
    expect(result.items).toHaveLength(1);
    expect(result.items[0]).toMatchObject({ item_id: "8.0", browser_send_id: "original" });
  });

  it("keeps an unclaimed busy follow-up at the tail after turn 1's reply instead of splicing above it", () => {
    const first = canonical(63, "first");
    const reply1: BackendTimelineItem = {
      item_id: "64.1",
      inbound_id: null,
      kind: "agent_chat",
      source: null,
      payload: "Reply 1",
      show_timestamp: true,
      created_at: new Date(sentAt + 5_000).toISOString(),
      partial: true,
    };
    const busyFollowUp: LocalSend = {
      ...send("second"),
      request: { ...send("second").request, sentAt: sentAt + 150 },
      delivery: { state: "accepted", inboundId: 65 },
    };

    const whilePending = projectLocalSends([first, reply1], [], [busyFollowUp], "first");
    expect(whilePending.items.map((i) => i.item_id)).toEqual(["63.0", "64.1", "_local.second"]);

    const committedSecond = { ...canonical(65, "second"), created_at: new Date(sentAt + 5_100).toISOString() };
    const afterCommit = projectLocalSends([first, reply1, committedSecond], [], [busyFollowUp], "first");
    expect(afterCommit.items.map((i) => i.item_id)).toEqual(["63.0", "64.1", "65.0"]);
  });

  it("latches clock.settled on retire, updates sentAt on retry, and revokes preview URLs on dismiss", () => {
    const create = vi.fn(() => "blob:preview-1");
    const revoke = vi.fn();
    const { result } = renderHook(() => useLocalSends(5, { create, revoke }));
    const file = new File(["x"], "a.txt", { type: "text/plain" });

    act(() => {
      result.current.start({
        agentId: 5,
        clientMessageId: "m1",
        content: "hi",
        fileIds: ["f1"],
        sentAt: 1000,
        files: [{ file, name: "a.txt", size: 1, contentType: "text/plain" }],
      }, true);
    });
    expect(result.current.clock).toEqual({ id: "m1", startedAt: 1000, settled: false });

    act(() => {
      result.current.update("m1", { state: "sending" }, "m1", 2500);
    });
    expect(result.current.sends[0].request.sentAt).toBe(2500);

    act(() => {
      result.current.retire(new Set(["m1"]));
    });
    expect(result.current.sends).toHaveLength(0);
    expect(result.current.clock).toEqual({ id: "m1", startedAt: 1000, settled: true });
    expect(revoke).toHaveBeenCalledWith("blob:preview-1");

    act(() => {
      result.current.start({
        agentId: 5,
        clientMessageId: "m2",
        content: "fail",
        fileIds: ["f2"],
        sentAt: 3000,
        files: [{ file, name: "b.txt", size: 1, contentType: "text/plain" }],
      }, false);
      result.current.update("m2", { state: "failed" });
    });
    expect(result.current.sends).toHaveLength(1);
    act(() => {
      result.current.dismiss("m2");
    });
    expect(result.current.sends).toHaveLength(0);
    expect(revoke).toHaveBeenCalledTimes(2);

    act(() => {
      result.current.start({
        agentId: 5,
        clientMessageId: "m3",
        content: "retry me",
        fileIds: [],
        sentAt: 4000,
        files: [],
      }, true);
      result.current.update("m3", { state: "failed" });
    });
    expect(result.current.clock).toBeUndefined();
    act(() => {
      result.current.update("m3", { state: "sending" }, "m3", 5500, { agentId: 5, startedAt: 5500 });
    });
    expect(result.current.clock).toEqual({ id: "m3", startedAt: 5500, settled: false });
    act(() => {
      result.current.update("m3", { state: "accepted", inboundId: 77, timelineRev: 3, pendingRev: 2 });
    });
    expect(result.current.clock).toEqual({
      id: "m3", startedAt: 5500, settled: false, inboundId: 77, timelineRev: 3, pendingRev: 2,
    });
  });

  it("keeps clock unsettled while legacy pending row matches only by inboundId", () => {
    const acceptedSend: LocalSend = {
      ...send("m4"),
      delivery: { state: "accepted", inboundId: 88, timelineRev: 1, pendingRev: 1 },
    };
    const reconciled = reconcileLocalSends({
      agentSends: [acceptedSend],
      clock: { id: "m4", startedAt: 1000, settled: false, inboundId: 88, timelineRev: 1, pendingRev: 1 },
      items: [],
      pendingMessages: [{
        id: 88,
        source: "user",
        sender: "user",
        content: "queued on legacy server",
        images: null,
        created_at: "2026-11-29T10:00:00Z",
      }],
      idleAuthoritative: true,
      snapshotRevision: 2,
      pendingUpdateCount: 2,
    });
    expect(reconciled.staleAcceptedIds.size).toBe(0);
    expect(reconciled.clockSettled).toBe(false);
  });
});
