# Sending and the bottom edge

An active send places the new human bubble in the timeline before the first
visible frame. Its bottom leaves one third of the readable height below it.
That height excludes the header and dock overlap. The scrollport follows the
visual viewport through the existing mobile shell, including while the
keyboard is open. The target stops at the natural top for short conversations.
For a tall bubble, the last part of its content remains visible. The same
placement opens a conversation if its first history read or image layout is
still pending. When history arrives, it is laid out around the sent bubble.

The local submission token is consumed once. The same row anchor holds the
bubble on confirmation and streaming updates, using its stable local identity
through replacement by the committed row. The writer adds only the space
needed under the log to reach the target. Working and reply content use up
that space as they grow, so the bubble and the beginning of the reply stay in
place. A short reply keeps its reading position when it finishes. Later
measurements preserve the bubble bottom through changes above it, such as
images loading in earlier messages. A shrinking readable area can move it up
to keep the start of the reply in view.

Wheel, touch, scrolling keys, and the scrollbar return position control to the
reader. An explicit quote jump, work-block toggle or the down arrow uses the
ordinary placement path. Any reserve still needed to hold the reader's
position recedes as the reader moves up or the log grows. The centered down
arrow appears when reply content continues below the readable area and the
natural end lies farther down. It rides to the natural end and resumes tail
following. It steps aside while the question panel is open.

The ride is timed by the timeline, not by the browser's smooth scroll, whose
duration grows with the distance without bound (user ruling 2026-11-20):

- **Duration.** It grows linearly with the distance, 4px per ms, and is capped
  at one second, so the reader reaches the bottom within a second however far up
  they were. A short hop still takes 120ms, so it reads as motion.
- **Moving end.** Each frame steers toward the live natural end, so rows that
  mount or re-measure on the way move the goal, never the deadline.
- **Interruption.** Wheel, touch, keys or the scrollbar stop the ride where it
  is.

## The composer dock and pending strip

The composer occupies a fixed resting-height band below the timeline. When the
draft grows past one line (multi-line text, quotes, attachments, upload hints)
or pending user messages appear in `PendingStrip` above the composer, the dock
rises upward over the timeline's bottom edge without shrinking the timeline
viewport or pushing messages upward (user ruling 2026-11-22).

- **No push-up.** The log's bottom padding stays fixed at `1.5rem`, so growing
  the composer or pending strip never shifts `naturalEnd` or existing rows.
- **Manual scroll slack.** The dock height beyond the resting band is passed as
  `bottomOverlayHeight` (and combined with any `TimelineView` `footer` height)
  into a dedicated slack spacer below the log and into `--timeline-footer-h`.
  Covered messages stay still until the reader manually scrolls into that slack
  to lift them clear above the grown dock.
- **Collapse recovery.** When the overlay shrinks back to rest (after send or
  delivery), a reader who had scrolled into the slack clamps cleanly back to
  `naturalEnd` and resumes following the tail without a stale offset.
- **Opacity and arrow.** The dock column is opaque (`bg-background`) so scrolled
  rows stay masked underneath while desktop gutters and the right-edge
  scrollbar remain unobstructed. The centered down arrow sits `1rem` above
  `--timeline-footer-h` and stays hidden both at `naturalEnd` and inside the
  overlay slack.

## Closing a work block near the bottom

Closing a work block keeps the clicked header at its viewport offset when the
shortened conversation still reaches that position. When the requested
position reaches or exceeds the natural end, the reader settles at the
natural end and resumes following new messages. The slack below that point
belongs to the composer dock and pending strip.

## Relationship to Other Nodes

- [Timeline sticky scroll](sticky-scroll.md) — the anchor, its one writer, and the timeline's scrollport.
