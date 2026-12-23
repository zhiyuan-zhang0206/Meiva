# Sending and the bottom edge

A send moves nothing (keep it simple). The reader's own
message arrives in the timeline like any other row. A reader who follows the
tail keeps following it, and a reader in history keeps their place. No space
opens below the conversation for the sent message.

The centered down arrow rides to the tail and follows it from there. It is
hidden at the scrollable end, and while the question panel is open.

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

- **The tail clears the dock.** The slack spacer below the log is never shorter
  than the dock's rise, and `naturalEnd` (the tail and the end of the scroll
  range) includes it. Following the tail, the arrow's ride, and a manual scroll
  to the end all stop with the last reply, its timestamp and copy footer fully
  above the dock.
- **A growing dock pushes up.** A reader on the tail is lifted by the dock's
  growth, so opening Background shells or Pending never covers the last reply.
  A reader in history keeps their rows where they are; the larger slack lets
  them scroll the tail clear by hand.
- **A shrinking dock moves nothing.** The slack keeps the empty band the reader
  is looking at below the last row, so closing the dock (or a send that shrinks
  the composer) never pulls messages back down. New rows fill that band before
  the tail moves; once the reader scrolls away from it, the band is released.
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
