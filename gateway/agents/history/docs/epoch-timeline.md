# Timeline across harness epochs

`GET /api/agents/{id}/timeline/v2` returns events from one sequence space across
harness switches. A switch is an indexed event between the old and new
context. Each recorded row identifies the epoch and its original source.

Native events resolve against their checkpoint. External events resolve
against a record binding and verified byte bounds on the host that owns the
source. The gateway reports body availability independently of index ordering.
The frontend pages with the sequence cursor and follows the active context from
the response. Use `around_seq` to restore a position in an earlier epoch.
