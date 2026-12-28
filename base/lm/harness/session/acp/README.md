# ACP over stdio

An `AcpTransport` owns one subprocess generation and one stdout reader. It
negotiates ACP version 1 and correlates setup requests with JSON-RPC responses.
Prompts and cancellation share the same stdin, and their live replies are
consumed in wire order. A successful session-opening response (`session/new`,
`session/load`) marks the live boundary. Historical
notifications before it are dropped, and frames after it are available
immediately, including those received in the same read.

The host can supply fixed stdio MCP descriptors when opening or loading a
session. Session prompts cannot change this list. Ordinary Antigravity sessions
send an empty list. The isolated MCP test registers one no-argument tool through
this channel and checks revocation across cancellation and process replacement.

The adapter provides the process environment, generation marker, timeouts
and stderr logging. The reader accepts tool output larger than asyncio's
separator limit, up to a 256 MiB frame ceiling that bounds retained memory on
an unterminated line. Stdout separates malformed protocol data from process
exit, while the adapter decides how either affects its own turn state. When a process
fails while it writes a frame, the exit is reported and not the incomplete frame. A setup request
without an answer in time names its method and the limit.
