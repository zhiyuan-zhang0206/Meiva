import { describe, expect, it } from "vitest";

import { adaptFrozenTimelinePage, type FrozenChatTimelinePage } from "../../frozen-chat";
import { RuntimeTimelineStore } from "../../runtime-timeline-store";

const at = "2026-12-13T08:01:00+00:00";
const snapshotAt = "2026-12-13T08:25:14+00:00";
const options = { agentId: 42, snapshotAt } as const;
const input = {
  id: "9007199254740993", legacy_id: "9007199254740995", kind: "input", created_at: at,
  content: "The original user input", reply_unavailable: false, attachment_unavailable: true, seen: null,
} as const;
const reply = {
  id: "9007199254740994", legacy_id: "12000", kind: "reply", created_at: at,
  content: "The original reply", reply_unavailable: false, attachment_unavailable: false, seen: true,
} as const;
const missing = {
  ...reply, id: "9007199254740995", legacy_id: "12001", content: null, reply_unavailable: true, seen: false,
} as const;

describe("signed frozen Chat timeline projection", () => {
  it("uses signed positions across newest and older pages without rounding original IDs", () => {
    const tail = adaptFrozenTimelinePage(
      { entries: [missing], next_after_id: missing.id }, { ...options, direction: "tail" },
    );
    expect(tail).toMatchObject({
      head_seq: missing.id, scanned_through: missing.id, older_before_seq: missing.id,
      active_turn_id: null, active_turn_started_at: null, quote_eligible: [], frozenChat: true,
      server_now: snapshotAt,
    });
    expect(tail.items).toMatchObject([{
      seq: missing.id, kind: "reply", body_state: "no_body", body: null,
      frozenChat: { legacyId: missing.legacy_id, createdAt: at, seen: false },
    }]);
    const older = adaptFrozenTimelinePage(
      { entries: [reply, input], next_after_id: null }, { ...options, direction: "older", headSeq: tail.head_seq },
    );
    expect(older.active_context_id).toBe(tail.active_context_id);
    expect([older.head_seq, older.older_before_seq]).toEqual([tail.head_seq, null]);
    expect(older.items).toMatchObject([
      {
        seq: input.id, body: { type: "input", text: input.content, created_at: at, inbound_id: null, source: "user" },
        frozenChat: { legacyId: input.legacy_id, attachmentUnavailable: true, seen: null },
      },
      {
        seq: reply.id, body: { type: "reply", text: reply.content, created_at: at, user_facing: true },
        frozenChat: { legacyId: reply.legacy_id, seen: true },
      },
    ]);
  });

  it("keeps forward replay and a bounded older-body read in the signed sequence range", () => {
    const asc: FrozenChatTimelinePage = { entries: [input, reply, missing], next_after_id: null };
    const window = adaptFrozenTimelinePage(asc, {
      ...options, direction: "forward", headSeq: missing.id, afterSeq: input.id, throughSeq: reply.id,
    });
    expect(window.items.map(({ seq }) => seq)).toEqual([reply.id]);
    expect(window.scanned_through).toBe(reply.id);
    expect(window.older_before_seq).toBeNull();
    const latest = adaptFrozenTimelinePage({ entries: [], next_after_id: null }, {
      ...options, direction: "forward", headSeq: missing.id, afterSeq: missing.id,
    });
    expect(latest).toMatchObject({ items: [], head_seq: missing.id, scanned_through: missing.id });
  });

  it("binds the reading locator and timeline context to the exact manifest", () => {
    const manifestSha256 = "a".repeat(64);
    const store = new RuntimeTimelineStore(42);
    const page = { entries: [reply], next_after_id: null };
    const current = adaptFrozenTimelinePage(page, { ...options, direction: "tail", manifestSha256 });
    const stale = adaptFrozenTimelinePage(page, { ...options, direction: "older", manifestSha256: "b".repeat(64) });
    expect(store.acceptPage(current, "tail")).toBe(true);
    expect(store.acceptPage(stale, "older")).toBe(false);
    expect(store.snapshot().frozenChatManifestSha256).toBe(manifestSha256);
    expect(store.items()[0].reading_locator).toBe(`frozen-chat:${manifestSha256}:${reply.id}`);
  });

  it("rejects repeated positions, inconsistent cursors and unapproved bodies", () => {
    const tail = { ...options, direction: "tail" } as const;
    expect(() => adaptFrozenTimelinePage({ entries: [reply, reply], next_after_id: null }, tail)).toThrow();
    expect(() => adaptFrozenTimelinePage({ entries: [reply], next_after_id: missing.id }, tail)).toThrow();
    expect(() => adaptFrozenTimelinePage({
      entries: [{ ...missing, content: "unreviewed" }], next_after_id: null,
    }, tail)).toThrow();
  });
});
