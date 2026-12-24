# Home shell chrome

## Column title bars

The three home columns — Agent Tree, Timeline, right panel — each carry a title
bar `BAR_HEIGHT_PX` (36px) tall that paints `BAR_DIVIDER_CLASS`: a 1px rule inset
4px from both ends, so the three read as three separate rules on one line rather
than as one page-wide divider. A bar stays at its column's top while the column's
content scrolls beneath it: the right panel's bar sits above its reading area
rather than inside it, so a scroll never carries it away. The bar is `relative`: the rule is the bar's own
`after` element, painted against the bar and not against the section around it.

Every home column title bar is BAR_HEIGHT_PX tall and paints BAR_DIVIDER_CLASS's inset rule, so the Agent Tree, Timeline and right-panel dividers sit on one line; the right panel's notice header takes the same bar — it draws no border on its section.

A notice above the conversation (the roster could not be read, some Hosts did not
answer, this conversation is gone) starts below the bar, which would otherwise
cover it, and pushes the timeline down by its own height only.

The conversation title names the agent — `Agent #<id> · <label>` — in every mode: Inspector
changes what the right column shows, so naming the bar after the mode would hide the agent
the reader is still in. The mode is visible in its pressed toggle and in
the column itself. The bar does not append the harness display name:
which harness runs the agent is state the reader checks when inspecting it, not a
label read on every glance, so it reads in the Inspector's Liveness section beside the
model
([shared context](../../frontend-state/shared-context/shared-context.md)).

## The bottom rules

The sidebar footer and the composer each end their column with a rule of their
own; the two are independent and never aligned by design. Their bands, their
owners and the rulings behind them are in
[Bottom rules](bottom-rules.md).

Above the composer's rule, the gap between the last message row and the line is split
between the list (the log's `timeline-log` padding, 24px) and the composer
(`pt-0.5`, 2px) — 26px in all, giving the final agent message or Live Activity
Window clear breathing room above the input bar. The
pending strip floats in that space: one queued message
fits it without moving the conversation, and only a taller strip extends the
padding by the difference. The list's share reaches the rule
only through the log's trailing `<div>`: without it the last row overflows the
log and the gap collapses to the composer's share alone, so the element stays
although its ref is never read.

## Icon size

One glyph size for the shell's icon-only controls: `ICON_SIZE_CLASS` (16px, the
composer's upload glyph). The four
columns' control rows take it — the header bar, the sidebar's title row, the
sidebar footer and the composer's control row — so a row never mixes two glyph
sizes. The right panel's toggle and the phone's menu button used to be drawn a
size larger than their neighbours; they now take the same constant, and the
toggle's `iconClass` prop is gone with it (one size, one source).

Glyphs that are not controls keep their own optical size: an inline mark inside
a text row (the pending strip's clock, the send button's filled stop square) is
an annotation, and 16px would break the line it sits in.

## Tooltips

A hover tooltip (`title`) must say something the control does not already show. Allowed:

- the full text of a truncated label;
- the absolute time behind a short one;
- an error's detail;
- why a control is disabled;
- what a status number means.

A tooltip that repeats a button's label or its icon's meaning is not used. Icon-only buttons carry
their name in `aria-label` alone, so assistive technology still reads it.

## Edge-pinned controls

A control that belongs to the viewport's edge belongs to the bar, not to the
centred column. `HeaderBar` accepts an optional `pinnedRight` node at `right-2`,
absolutely positioned and vertically centred; the conversation column is capped and
centred, so an in-flow control lands near the middle of a wide viewport and
reads as part of the timeline. The home page passes the collapsed right panel's
reopen control through `pinnedRight`. The slot is desktop-only (`md:`). When the
left sidebar is collapsed on desktop, `HeaderBar` pins its restore button at
`left-2` (`data-window-sidebar-restore`) and offsets the title with `md:pl-8`.
When the right panel is maximized with the left sidebar collapsed,
`PanelBarChrome` renders the same restore button on its leading edge.

The left and right sidebar chrome share `SidebarIconButton` and
`ICON_SIZE_CLASS`. The icon buttons have a 28 px hit area and a 16 px glyph
on every bar.

Every control that opens a closed sidebar — the pinned restore button, the
panel bar's copy of it and the phone's menu button — is `SidebarOpenButton`. It
carries, white on orange, the number of rows the open sidebar marks: an open
question or an unread conversation (one set by hand included), one count per row.
It reads the rows the sidebar draws and the row's own test (`attentionStatus`), so
a hidden Agent is not counted and a child under a parent is. Nothing shows at
zero; the button's accessible name says the number.

## Column frame

The desktop frame is one horizontal group: the sidebar panel, its divider and
the main panel. Only user-driven commits are persisted, under each frame's own
layout id, so a breakpoint's frame swap never rewrites the other frame's ratios.

How the conversation keeps the reader's row when a width change re-wraps every
row belongs to [sticky scroll](../timeline-view/sticky-scroll.md).

The home frame tests run the local resizable wrappers and real `useDefaultLayout`
storage path. Only the third-party measured layout primitives are substituted;
scripted commit events preserve `isUserInteraction` and the independent layout
IDs. They prove forwarding and persistence, not browser drag geometry.
