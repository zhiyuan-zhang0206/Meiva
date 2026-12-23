// meiva:link ui/web/src/docs/frontend-components/timeline-view/stream-reveal.md

import { describe, expect, it } from "vitest";

import {
  REVEAL_MAX_LAG_MS,
  REVEAL_MIN_GRAPHEMES_PER_SEC,
  REVEAL_SETTLE_MS,
  REVEAL_SOFT_CAP_GRAPHEMES_PER_SEC,
} from "./constants";
import { smoothRevealSpeed, RevealController } from "./controller";

const FRAME = 1000 / 60;

function run(ctrl: RevealController, from: number, ms: number): number {
  let t = from;
  for (; t < from + ms; t += FRAME) ctrl.advance(t);
  return t;
}

describe("smoothRevealSpeed", () => {
  it("is the backlog divided by tau inside the [floor, ceiling] band", () => {
    expect(smoothRevealSpeed(30)).toBeCloseTo(100);
    expect(smoothRevealSpeed(60)).toBeCloseTo(200);
  });
  it("never drops below the floor (a tiny backlog keeps moving)", () => {
    expect(smoothRevealSpeed(1)).toBe(REVEAL_MIN_GRAPHEMES_PER_SEC);
    expect(smoothRevealSpeed(0.01)).toBe(REVEAL_MIN_GRAPHEMES_PER_SEC);
  });
  it("is capped at the soft ceiling for a burst (the lag bound lives in the controller's deadlines)", () => {
    expect(smoothRevealSpeed(400)).toBe(REVEAL_SOFT_CAP_GRAPHEMES_PER_SEC);
    expect(smoothRevealSpeed(10_000)).toBe(REVEAL_SOFT_CAP_GRAPHEMES_PER_SEC);
  });
});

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

  it("burst: spreads a single 130-grapheme burst instead of showing it at once", () => {
    const ctrl = new RevealController("");
    ctrl.update("x".repeat(130), true, 0);
    ctrl.resume(0);
    let prev = 0;
    for (let t = 0; t < REVEAL_MAX_LAG_MS; t += FRAME) {
      ctrl.advance(t);
      const perFrame = ctrl.shownCount() - prev;
      expect(perFrame).toBeLessThanOrEqual(Math.ceil((REVEAL_SOFT_CAP_GRAPHEMES_PER_SEC * FRAME) / 1000) + 1);
      prev = ctrl.shownCount();
      if (t < 100) expect(prev).toBeLessThan(80);
    }
    expect(ctrl.shownCount()).toBe(130);
  });

  it("long pause: the display drains the backlog and then waits without drifting ahead", () => {
    const ctrl = new RevealController("");
    ctrl.update("abc", true, 0);
    ctrl.resume(0);
    let t = run(ctrl, 0, 500);
    expect(ctrl.shown()).toBe("abc");
    expect(ctrl.done).toBe(true);
    t = run(ctrl, t, 2000);
    expect(ctrl.shown()).toBe("abc");
    ctrl.update("abcdef", true, t);
    ctrl.resume(t);
    ctrl.advance(t + FRAME);
    expect(ctrl.shown().length).toBeLessThanOrEqual(4);
  });

  it("a frame after a long stall shows what is already overdue instead of crawling", () => {
    const ctrl = new RevealController("");
    ctrl.update("x".repeat(200), true, 0);
    ctrl.resume(0);
    ctrl.advance(60_000);
    expect(ctrl.done).toBe(true);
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

  it("settle with an unrelated backlog size still ends within the window", () => {
    for (const n of [5, 80, 2000]) {
      const ctrl = new RevealController("");
      ctrl.update("w".repeat(n), true, 0);
      ctrl.resume(0);
      ctrl.update("w".repeat(n), false, 0);
      run(ctrl, 0, REVEAL_SETTLE_MS + 2 * FRAME);
      expect(ctrl.done).toBe(true);
    }
  });

  it("a commit whose text extends the shown text continues without resetting the reveal", () => {
    const ctrl = new RevealController("");
    ctrl.update("The quick brown fox jumps over", true, 0);
    ctrl.resume(0);
    const t = run(ctrl, 0, 120);
    const before = ctrl.shown();
    expect(before.length).toBeGreaterThan(0);
    ctrl.update("The quick brown fox jumps over the lazy dog.", false, t);
    expect(ctrl.shown()).toBe(before);
    ctrl.advance(t + FRAME);
    expect(ctrl.shown().startsWith(before)).toBe(true);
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

  it("re-segments the seam when a combining mark / ZWJ part arrives in a later chunk", () => {
    const ctrl = new RevealController("");
    ctrl.update("e", true, 0);
    ctrl.update("éx", true, 1);
    ctrl.snap();
    expect(ctrl.shownCount()).toBe(2);
    const c2 = new RevealController("");
    c2.update("👨", true, 0);
    c2.update("👨‍👩", true, 1);
    c2.snap();
    expect(c2.shownCount()).toBe(1);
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

  it("a committed stream shows even a genuinely broken trailing surrogate", () => {
    const ctrl = new RevealController("");
    ctrl.update("ok\ud83d", false, 0);
    ctrl.snap();
    expect(ctrl.shown()).toBe("ok\ud83d");
  });
});
