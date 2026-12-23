# Timeline history paging

## The runway and request ownership

The first short viewport fills at most two older pages, one at a time, stopping once
content exceeds its height. On a first visit the rows stay hidden under the loading
ring until the fill ends, so the fill never reflows rows the reader already sees.

While an older page exists, a blank runway half a viewport tall sits above the
log (`data-timeline-runway`, sized by the view anchor's writer). Scrolling up
past the first loaded row does not stop there: the rows keep moving down with
the gesture and the runway shows above them, under the existing older-page ring.
There is no skeleton. The reader's own input that leaves any of the runway in
view requests the next page: a scroll (wheel, touch, keys), an upward wheel at
the runway's top that can no longer scroll, a touch move, or a released
scrollbar drag. The focusable keyboard control requests too. A request in flight
is not repeated. Half a viewport keeps a loaded row in view, so the
[view anchor](sticky-scroll.md) holds that row before paint when the page lands:
the older rows take the runway's place above it, nothing on screen moves, and the
reader scrolls on. If the landed rows still leave the runway in view, the
reader's next input requests the next page.

A position the writer set never requests: not a held landing, a placement or the
arrow, so a quote that lands on the oldest loaded row presents no ring. Nor does
a commit. A failed or empty page moves nothing, and the reader's next input is
its retry. A scrollbar drag asks only on release, because the writer does not
hold a place under a dragged thumb and a page landing there would move the rows.
A tail that is
shorter than the viewport keeps the log and its slack at least a viewport tall
under an open runway, so it opens at its top with the runway out of view.

Once the backend has no earlier page, the runway stays only while the reader can
see it, so a last page shorter than the blank band moves nothing; once the band
is out of view it closes in one held step. The runway changes only in a pass
where the writer holds a place, so under a scrollbar drag, the arrow's ride or a
finger on the tail it waits for the next held pass. A runway already out of view closes
in the commit that learns there is no older page. The backend returns an older sequence cursor when an earlier page
is available.


## Which read presents the strip

The loading indicator over the timeline presents the reader's own older-page request: a
scroll into the runway, or the keyboard paging control. The store's
in-flight flag is not a display contract — it is the concurrency guard that every
backward read holds, including the cold first-viewport fill (at most two pages
on a short thread). Each request
therefore records its origin where it begins (`OlderLoadOrigin` in
`lib/timeline/timeline-plan.ts`), and only a `reader` origin is presented. One
request keeps one ring element from its start to its landing, so a parent
re-render, however frequent, never rebuilds it
([The loading ring](loading-ring.md)).

## Paging into earlier harness epochs

Runtime event sequence numbers are scoped to the agent's stream and increase
across harness epochs. Older pages request `before_seq` with the cursor returned
by the host. The timeline places rows in sequence order even when their
timestamps overlap.

Confirmed V2 rows carry the stable message or inbound identity and block index
when the source provides them. A saved quote without a sequence matches this
identity across loaded and older pages. New quotes identify the event by its
source key and sequence.
