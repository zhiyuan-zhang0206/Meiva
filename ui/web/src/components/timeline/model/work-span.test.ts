import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { groupTimelineSegments } from "./segments";

const T0 = Date.parse("2026-12-24T05:00:00Z");
const MIN = 60;
const iso = (seconds: number) => new Date(T0 + seconds * 1_000).toISOString();

let next = 0;
type Fields = Partial<BackendTimelineItem>;
const item = (kind: BackendTimelineItem["kind"], fields: Fields): BackendTimelineItem => {
  next += 1;
  return {
    item_id: `row-${next}`, kind, payload: "text", source: null, created_at: null, inbound_id: null,
    show_timestamp: true, turn_id: "t", status: "completed", ...fields,
  };
};
const message = (submitted: number, fields: Fields = {}) => item("user_message", {
  source: "user", inbound_id: next + 1, created_at: iso(submitted), ended_at: iso(submitted + 1), ...fields,
});
const wake = (submitted: number, fields: Fields = {}) =>
  item("system_note", { source: "agent:211", note_type: "peer_message", inbound_id: next + 1, created_at: iso(submitted), ...fields });
const step = (from: number, to: number | null, fields: Fields = {}) =>
  item("tool_call", { source: "Bash", started_at: iso(from), ended_at: to === null ? null : iso(to), ...fields });
const reply = (began: number | null, complete: number, fields: Fields = {}) => item("assistant_message", {
  reply_mode: "naive", started_at: began === null ? null : iso(began), created_at: iso(complete), ...fields,
});

/** [start, end] of each work block, in seconds after T0. */
function spans(items: BackendTimelineItem[], working = false): (number | null)[][] {
  const seconds = (ms: number | null) => ms === null ? null : (ms - T0) / 1_000;
  return groupTimelineSegments(items, working).flatMap((group) =>
    group.kind === "turn" ? [[seconds(group.span.startMs), seconds(group.span.endMs)]] : []);
}

describe("the span of a work block", () => {
  it("begins as its message was submitted, and ends as the reply began to appear", () => {
    expect(spans([message(0), step(9, 20), reply(25, 40)])).toEqual([[0, 25]]);
  });

  it("counts the time a message waited in the queue, from the first message", () => {
    expect(spans([message(0, { ended_at: iso(5 * MIN) }), message(30, { ended_at: iso(5 * MIN) }), step(5 * MIN, 6 * MIN), reply(7 * MIN, 8 * MIN)])).toEqual([[0, 7 * MIN]]);
  });

  it.each(["message", "message from another Agent"])(
    "does not begin with a message that was read, and left without an answer, before the next %s", (kind) => {
      const later = kind === "message" ? message : wake;
      expect(spans([message(0), later(10 * MIN, { ended_at: iso(10 * MIN + 1) }), step(11 * MIN, 12 * MIN), reply(13 * MIN, 14 * MIN)]))
        .toEqual([[10 * MIN, 13 * MIN]]);
    });

  it("begins as another Agent's message was submitted", () => {
    expect(spans([reply(null, 0, { turn_id: "earlier" }), wake(10 * MIN), step(11 * MIN, 12 * MIN), reply(13 * MIN, 14 * MIN)]))
      .toEqual([[10 * MIN, 13 * MIN]]);
  });

  it("goes on from the end of the last reply within a turn", () => {
    expect(spans([message(0), step(5, 10), reply(12, 20), step(26, 30), reply(33, 40), step(41, 50), reply(52, 60)]))
      .toEqual([[0, 12], [20, 33], [40, 52]]);
  });

  const arrivals = { "the user's": message(22), "another Agent's": wake(22) };
  it.each(["the user's", "another Agent's"] as const)("begins with a message that arrived during the turn: %s", (whose) => {
    expect(spans([message(0), step(5, 10), reply(12, 20), arrivals[whose], step(26, 30), reply(33, 40)])).toEqual([[0, 12], [22, 33]]);
  });

  it("does not go on from the reply of an earlier turn", () => {
    expect(spans([message(0), step(5, 10), reply(12, 20), step(60 * MIN, 61 * MIN, { turn_id: "later" })]))
      .toEqual([[0, 12], [60 * MIN, 61 * MIN]]);
  });

  it("subtracts nothing between turns that show no reply", () => {
    const woken = { turn_id: "later" };
    expect(spans([wake(0), step(5, 5 * MIN), wake(300 * MIN, woken), step(300 * MIN, null, woken)], true))
      .toEqual([[0, 300 * MIN]]);
  });

  it("ends with the last item when no reply follows", () => {
    expect(spans([message(0), step(5, 10), step(8, 9), message(30)])).toEqual([[0, 10]]);
  });

  it("ends as the reply was complete when nobody saw it begin", () => {
    expect(spans([message(0), step(5, 10), reply(null, 20)])).toEqual([[0, 20]]);
  });

  it("has its start before the first step", () => {
    expect(spans([message(3)], true)).toEqual([[3, null]]);
    expect(spans([], true)).toEqual([[null, null]]);
  });

  it("leaves out standing context, a harness switch and an earlier failure", () => {
    const old = { started_at: iso(-3_600), ended_at: iso(-3_600), created_at: iso(-3_600) };
    expect(spans([
      item("system_note", { ...old, show_timestamp: false }), item("system_note", { ...old, source: "harness_handoff" }),
      step(0, 4),
    ])).toEqual([[0, 4]]);
    expect(spans([item("system_note", { ...old, source: "status:failed", status: "failed" }), step(0, 4)])).toEqual([[0, 4]]);
  });

  it("does not take the time a step was written for the time it ran", () => {
    expect(spans([step(0, 4, { started_at: null, ended_at: null, created_at: iso(5) })])).toEqual([[null, null]]);
  });
});
