import { expect, it } from "vitest";

import { draftTimelineItems, foldLiveDraft } from "./use-live-stream";

it("folds only contiguous drafts and clears them when the durable timeline catches up", () => {
  const first = { kind: "runtime_draft", inbox_id: "12", block: 0, index: 0, text: "one " } as const;
  const second = { ...first, index: 1, text: "two" };
  const open = foldLiveDraft(new Map(), first);
  expect(draftTimelineItems(open, "11")).toEqual([]);
  expect(draftTimelineItems(open, "12")[0]).toMatchObject({ payload: "one ", partial: true });
  const joined = foldLiveDraft(open, second);
  expect(draftTimelineItems(joined, "12").map((item) => item.payload)).toEqual(["one two"]);
  expect(foldLiveDraft(joined, { ...first, index: 4 }).size).toBe(0);
  expect(foldLiveDraft(new Map(), second).size).toBe(0);
  expect(foldLiveDraft(joined, { kind: "reset" }).size).toBe(0);
  expect(foldLiveDraft(joined, { kind: "timeline_head" }).size).toBe(0);
});
