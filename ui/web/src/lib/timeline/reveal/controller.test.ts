// meiva:link ui/web/src/docs/frontend-components/timeline-view/stream-reveal.md

import { describe, expect, it } from "vitest";

import {
  REVEAL_MAX_LAG_MS,
  REVEAL_SETTLE_MS,
} from "./constants";
import { RevealController } from "./controller";

const FRAME = 1000 / 60;

function run(ctrl: RevealController, from: number, ms: number): number {
  let t = from;
  for (; t < from + ms; t += FRAME) ctrl.advance(t);
  return t;
}

describe("RevealController", () => {
  it("shows pre-existing text at once (history, refresh, remount) and is idle", () => {
    const ctrl = new RevealController("already here");
    expect(ctrl.shown()).toBe("already here");
    expect(ctrl.done).toBe(true);
  });

  it("reveals appended text gradually, never ahead of arrival, always a prefix", () => {
    const ctrl = new RevealController("");
    ctrl.update("hello wide world, this is a longer sentence", true, 0);
    ctrl.resume(0);
    expect(ctrl.shown()).toBe("");
    let t = 0;
    let prevLen = 0;
    for (let i = 0; i < 20; i++) {
      t += FRAME;
      ctrl.advance(t);
      const shown = ctrl.shown();
      expect("hello wide world, this is a longer sentence".startsWith(shown)).toBe(true);
      expect(shown.length).toBeGreaterThanOrEqual(prevLen);
      prevLen = shown.length;
    }
    expect(prevLen).toBeGreaterThan(0);
    expect(prevLen).toBeLessThan("hello wide world, this is a longer sentence".length);
  });

  it("huge backlog catches up so the lag stays bounded", () => {
    const ctrl = new RevealController("");
    ctrl.update("y".repeat(6000), true, 0);
    ctrl.resume(0);
    run(ctrl, 0, REVEAL_MAX_LAG_MS + 2 * FRAME);
    expect(ctrl.shownCount()).toBe(6000);
  });

  it("settle: after commit the remaining backlog flushes within the settle window", () => {
    const ctrl = new RevealController("");
    ctrl.update("z".repeat(300), true, 0);
    ctrl.resume(0);
    const t = run(ctrl, 0, 100);
    expect(ctrl.done).toBe(false);
    ctrl.update("z".repeat(300), false, t);
    const end = run(ctrl, t, REVEAL_SETTLE_MS + 2 * FRAME);
    expect(ctrl.shown()).toBe("z".repeat(300));
    expect(end - t).toBeLessThanOrEqual(REVEAL_SETTLE_MS + 3 * FRAME);
  });

  it("a commit that rewrites the text keeps the still-matching prefix and re-reveals the rest", () => {
    const ctrl = new RevealController("");
    ctrl.update("Hello wor", true, 0);
    ctrl.resume(0);
    const t = run(ctrl, 0, 400);
    expect(ctrl.shown()).toBe("Hello wor");
    ctrl.update("Hello, world!", false, t);
    expect(ctrl.shown()).toBe("Hello");
    run(ctrl, t, REVEAL_SETTLE_MS + 2 * FRAME);
    expect(ctrl.shown()).toBe("Hello, world!");
  });

  it("a committed item whose text is replaced is shown at once (not a stream)", () => {
    const ctrl = new RevealController("old committed text", false);
    ctrl.update("completely different text", false, 0);
    expect(ctrl.shown()).toBe("completely different text");
    expect(ctrl.done).toBe(true);
  });

  it("snap() shows everything that has arrived (tab visible again)", () => {
    const ctrl = new RevealController("");
    ctrl.update("q".repeat(500), true, 0);
    ctrl.snap();
    expect(ctrl.shown()).toBe("q".repeat(500));
    expect(ctrl.done).toBe(true);
  });
});

describe("RevealController: Unicode", () => {
  const family = "👨‍👩‍👧‍👦";
  const flag = "🇨🇳";
  const accented = "é";
  const text = `a${family}b${flag}${accented}\u4e2d\u6587c`;
  const graphemes = [...new Intl.Segmenter(undefined, { granularity: "grapheme" }).segment(text)].map((s) => s.segment);

  it("never cuts a grapheme: every shown prefix ends on a grapheme boundary", () => {
    const boundaries = new Set<number>([0]);
    let off = 0;
    for (const g of graphemes) boundaries.add((off += g.length));
    const ctrl = new RevealController("");
    ctrl.update(text, true, 0);
    ctrl.resume(0);
    for (let t = 0; t < 1500; t += FRAME) {
      ctrl.advance(t);
      expect(boundaries.has(ctrl.shownEnd())).toBe(true);
    }
    expect(ctrl.shown()).toBe(text);
  });

  it("holds back a trailing lone surrogate until its pair arrives", () => {
    const [hi, lo] = ["\ud83d", "\ude00"];
    const ctrl = new RevealController("");
    ctrl.update(`ok${hi}`, true, 0);
    ctrl.snap();
    expect(ctrl.shown()).toBe("ok");
    ctrl.update(`ok${hi}${lo}`, true, 1);
    ctrl.snap();
    expect(ctrl.shown()).toBe("ok😀");
  });

});
