# Timeline history paging

## Pull gesture and request ownership

The first short viewport fills at most two older pages, one at a time, stopping once
content exceeds its height. On a first visit the rows stay hidden under the loading
ring until the fill ends, so the fill never reflows rows the reader already sees. Reaching the top alone never requests history. An additional
upward wheel gesture at the top requests a page after accumulating 64 pixels
of intent. Events less than 120 ms apart form one burst. The burst that arrived
at the top and its momentum do not request a page. Remaining events from a
committed burst are consumed even if the response already prepended rows.
A touch that starts at the top commits on release after the same distance.
Multitouch, touch cancellation and reversal cancel the gesture. Keyboard users
can focus the load-earlier control.

The gesture does not add space to the timeline or displace its messages.
A reader who scrolls while waiting keeps their current reading position when
the older page is prepended: the view anchor holds the reader's row before
paint ([sticky scroll](sticky-scroll.md)). A failed or empty page leaves the list in place. A failed
request can be retried with a new gesture. Conversation changes discard
gesture state. The backend returns an older sequence cursor when an earlier page is available.


## Which read presents the strip

The loading indicator over the timeline presents the reader's own older-page request: a
wheel or touch gesture that committed, or the keyboard paging control. The store's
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
by the gateway. The timeline places rows in sequence order even when their
timestamps overlap.

Confirmed V2 rows carry the stable message or inbound identity and block index
when the source provides them. A saved quote without a sequence matches this
identity across loaded and older pages. New quotes identify the event by its
source key and sequence.
The frozen Chat adapter feeds the same timeline store and view. It opens the
latest signed page in descending order, translates the signed older cursor to
`before_seq`, and presents each page in signed ascending order. Frozen pages
carry no active turn and do not calibrate the live server clock. A missing body
uses the existing unavailable-content presentation. An unavailable attachment
stays attached to its original message as an availability notice.
