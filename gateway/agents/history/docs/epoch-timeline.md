# Timeline across harness epochs

`GET /api/agents/{id}/timeline/v2` returns events from one sequence space across
harness switches. A switch is an indexed event between the old and new
context. Each recorded row identifies the epoch and its original source.

Native events resolve against their checkpoint. External events resolve
against a record binding and verified byte bounds on the host that owns the
source. After a transfer, indexed history reads follow the binding to the
destination. The gateway reports body availability independently of index
ordering. A retained record-backed event can be quoted after its epoch ends
while its source body remains verifiable.
User input bodies and live input drafts carry the optional `browser_send_id`
from the stored inbound. The browser uses it to reconcile a visible input when
its HTTP send receipt is still in flight. The value is the public browser send
ID, and older inbounds without it omit the field.

The frontend pages with the sequence cursor and follows the active context from
the response. Use `around_seq` to restore a position in an earlier epoch.

Use `epoch=previous` to read the tail of the epoch preceding the active epoch.
The page contains retained events from that epoch only. Supply `before_seq`
with the same selector to continue within the epoch using `older_before_seq`.
The active metadata still describes the current stream. The page is empty
when the preceding epoch has no retained events.
