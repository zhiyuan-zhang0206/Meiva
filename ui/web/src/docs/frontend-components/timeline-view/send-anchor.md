# Sending and the bottom edge

A send takes the reader to the tail, as the down arrow does. The reader's own
message arrives in the timeline like any other row, and no space opens below the
conversation for it. Either one replaces an opening place that is
[still being searched for](sticky-scroll.md#opening-a-conversation): the search
ends and the latest rows show at once. A sent draft that was taller
than one line shrinks [the composer dock](#the-composer-dock), and a follower
moves with it.

The centered down arrow rides to the tail and follows it from there. It is
hidden at the scrollable end, and shows while older pages are searched for the
opening row.

The ride is timed by the timeline, not by the browser's smooth scroll, whose
duration grows with the distance without bound:

- **Duration.** It grows linearly with the distance, 4px per ms, and is capped
  at one second, so the reader reaches the bottom within a second however far up
  they were. A short hop still takes 120ms, so it reads as motion.
- **Moving end.** Each frame steers toward the live natural end, so rows that
  mount or re-measure on the way move the goal, never the deadline.
- **Interruption.** Wheel, touch, keys or the scrollbar stop the ride where it
  is.

## The composer dock

The composer occupies a fixed resting-height band below the timeline. When the
draft grows past one line (multi-line text, quotes, attachments, upload hints)
or `UnifiedComposerDock` appears above the composer or opens a panel
(Questions, Steps, Running, or Pending user messages), the dock
rises upward over the timeline's bottom edge without resizing the timeline
viewport. The dock and its open panel are in flow inside the measured bottom
dock, so every pixel of that rise reaches the timeline as `bottomOverlayHeight`.

- **The tail clears the dock.** The slack spacer below the log is as tall as the
  dock's rise, and `naturalEnd` (the tail and the end of the scroll range)
  includes it. Following the tail, the arrow's ride, and a manual scroll to the
  end all stop with the last reply, its timestamp and copy footer fully above
  the dock.
- **The tail moves with the dock, both ways.** A reader on the tail is lifted by
  the dock's growth and lowered by its shrinkage, so the last reply always sits
  right above the dock: opening a panel never covers it, and closing the panel,
  answering the questions or a draft that gets shorter leaves no blank band
  behind.
- **A reader in history keeps their row** while the dock opens and closes; the
  larger slack under an open dock lets them scroll the tail clear by hand. A
  reader in that extra range when the dock closes stops at the natural end, as
  with [a closing phone keyboard](sticky-scroll.md#one-anchor-one-writer).
- **Same frame.** `home-view.tsx` measures the dock when the browser reports its
  new size and flushes the height to the timeline there, before paint, so the
  messages and the dock move in one frame.
- **Opacity and arrow.** The dock column is opaque (`bg-background`) so scrolled
  rows stay masked underneath while desktop gutters and the right-edge
  scrollbar remain unobstructed. `composer-dock-slot` sits at `z-30` above an
  isolated `TimelineView` (`z-0`), and the centered down arrow (`z-20`) sits
  `1rem` above `--timeline-footer-h` and stays hidden at `naturalEnd`. The
  arrow stays visible above a collapsed or expanded dock alike.

## Closing a work block near the bottom

Closing a work block keeps the clicked header at its viewport offset when the
shortened conversation still reaches that position. When the requested
position reaches or exceeds the natural end, the reader settles at the
natural end, with the last row above the dock, and resumes following new
messages.

## Relationship to Other Nodes

- [Timeline sticky scroll](sticky-scroll.md) — the anchor, its one writer, and the timeline's scrollport.
