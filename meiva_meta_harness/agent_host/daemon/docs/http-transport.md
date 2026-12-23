# Settings-free daemon HTTP transport

`base.daemon.http_transport.start_daemon_http` is the HTTP transport used by
`base.daemon.health.start_health_server`. It accepts an explicit address,
port, health response, route map and authentication token. It never resolves
configuration, creates a home, writes a PID or registers a unit.

Normal daemons retain their existing health wrapper: configuration-derived
port, the home its process entry hands in, process identity and aggregated
liveness payload. The wrapper resolves no home of its own, and the probes that
check an answering daemon's home take the one they expect as an argument. Unknown
routes return 404; configured bearer authentication precedes explicit route
execution; unauthenticated health responses contain no secrets. Parsing and
body limits remain shared rather than independently reimplemented.

A route answers bytes held in memory.

A route can return an `IteratorBody` for an open-ended response. It receives
HTTP/1.1 chunked framing and uses a dedicated connection with the same blocked
write deadline. The transport closes the iterator's scope on completion,
disconnect or cancellation. Concurrent RPCs continue on their own connections.
An `IteratorBody` may set `write_timeout_s` to replace the 30 s blocked-write
limit: a file stream to another Host does, because a paused video stops reading.

`start_daemon_http` returns a `DaemonServer`, which owns the listener and every
connection it accepted. `close()` stops accepting and cuts the streams at once,
also one whose reader has paused: the connection is aborted and the iterator's
scope closed. `wait_closed()` gives the other answers in progress 5 s to finish,
then cancels them, aborts their connections and waits for their cleanup.

A route the caller lists in `gzip_routes` answers a JSON or text body of 1 KiB or
more gzipped (level 5) to a client that sent
`Accept-Encoding: gzip`: the answer carries `Content-Encoding: gzip` and
`Vary: Accept-Encoding`, and its `Content-Length` is the compressed size. A body of
128 KiB or more is compressed in a worker thread so the event loop does not wait. Partial
answers, other content types and a body that does not shrink are sent as
they are. The 1 KiB
bound is where a saving stops being worth a header (below it the gain is a packet); level 5 is
the knee of the ratio/CPU curve for JSON text (level 9 gains very little for several times the
CPU).

Connections are one-shot (`Connection: close`) unless the caller passes a
`KeepAlive`, so that a client making many reads of one
host pays one TCP
handshake and slow start instead of one per request. A reused connection serves
HTTP/1.1 requests in order, up to `max_requests` and `idle_seconds` of silence, and
is closed instead of reused when the client sent `Connection: close` or HTTP/1.0,
when the response left a declared request body unread (a 404 or 401 for a request
with a body), and when the server stops serving
(`server.close()` ends idle connections within a second). Framing a second parser
could read differently is refused with `400` and the connection closed, because on
a reused connection the leftover bytes would be parsed as the next request: any
`Transfer-Encoding`, a repeated, non-numeric or over-long `Content-Length`, a line
ending other than CRLF, and a header line whose name before the colon is not an RFC 9110
token (a space before the colon, an obs-fold continuation line, no colon at all).
Only a response below 400 keeps the connection, so an unauthenticated or failing client
never holds an idle connection, and any `Connection` header naming `close` ends it. `/healthz` probers and every other caller keep `Connection: close`.
Bounds, each with its reason. These are transport hygiene fixed in this module because it
never reads settings; the one limit that shapes what a user sees, the open-range slice, is
configuration (`base/agents/to_user/limits.py`).

- First request: header within 2 s, declared body within 10 s. They bound a peer that opens the
  port and sends nothing, or one byte at a time, so it cannot hold a handler task; real callers
  on the private network send a whole request at once.
- Blocked write 30 s. A peer that accepts no bytes for this long while a response is pending is
  gone for practical purposes: a paused media element only closes its TCP window, and an
  open-range slice (2 MiB) fits the OS socket buffers, so a live client never blocks a write this
  long. The connection is aborted so a dead socket cannot pin its handler.
- Idle keep-alive 30 s (`KeepAlive.idle_seconds`). Longer than the five seconds `httpx` keeps an
  idle pooled connection, so a pooled client closes first and never sends on a connection the
  server is closing; short enough that abandoned connections do not accumulate.
- Requests per connection 100 (`KeepAlive.max_requests`). The server then asks the client to
  reconnect, so no connection (and whatever state its TCP path has accumulated) lives forever.
- Idle poll 1 s. An idle connection re-checks whether the server is still serving this often, so
  `server.close()` ends it within a second; `wait_closed` waits for every open
  connection and a deploy would otherwise stall by the idle timeout.
- Drain 5 s. The browser listener gives its answers the same time when a Host stops; a stream
  gets none, because its reader asks again for the rest.

The settings-free boundary supports explicit read-only tools without loading
ordinary daemon configuration. The transport does not validate a release,
prove process closure or grant startup permission; callers establish their own
admission before binding.

`base.native_process.evidence` owns strict digest/model values and the exact
native process identity. Service health imports them without loading rollout
leases. This evidence grants no startup or mutation authority.

The generic transport mounts only routes explicitly supplied by a caller.

The health wrapper requires the process entry's immutable `LoadedCommit`. Its
handler retains that exact image and reports `image.sha` without reading Git.
An explicit unknown stays unknown. The SHA enriches probe
version detail and does not determine readiness or authorize a restart.
