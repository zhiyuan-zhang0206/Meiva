import { describe, expect, it } from "vitest";

import type { BackendTimelineItem, PendingInbound } from "@/lib/contracts/types";
import { projectLocalSends, type LocalSend } from "./use-local-sends";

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
  it("replaces only the exact sending row when the second confirmation arrives first", () => {
    const first = send("first");
    const second = send("second");
    const remote = canonical(6, "different-browser");
    const result = projectLocalSends([remote, canonical(9, "second")], [
      queued(8, "first"), queued(9, "second"), queued(10, "another-browser"),
    ], [first, second], "first");
    expect(result.items.map((i) => i.item_id)).toEqual(["_local.first", "6.0", "9.0"]);
    expect(result.items[0].startsLocalWork).toBe(true);
    expect(result.items[1]).toBe(remote);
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
});
