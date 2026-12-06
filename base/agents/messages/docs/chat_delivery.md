# Chat inbound transaction ownership

`insert_chat_inbound_in_transaction` accepts a connection already inside its
caller's transaction. It enforces the existing caller protocol, normalizes
caller payload/provenance, and writes the keyed chat identity and any central
audit/impersonation facts on that connection. It returns the existing
`ChatInboundReceipt` and an optional recorded telemetry event. It opens no pool
or transaction and performs no commit, live emission, wake or resurrection.
The caller may combine these facts with other domain writes, then commit or
roll back the whole operation. Emit the returned event and publish any wake
only after a successful commit. An idle connection, including autocommit outside
an explicit transaction, is refused before writing; implicit INSERT transaction
creation is insufficient for the caller-owned contract.

`insert_chat_inbound_once` remains the standalone compatibility owner. It opens
its existing transaction context, invokes the native writer, explicitly commits,
emits the recorded event and wakes only a newly inserted inbound, in that order.
`ChatInboundReceipt` return, source semantics, conflict detection and duplicate
handling remain unchanged. If post-commit telemetry or wake raises, it propagates
as `ChatInboundCommittedError` with that receipt, the original logical key and
chained cause. This error carries an observed commit, not a fabricated success
or retry decision.

Gateway `deliver_chat_inbound` owns one write transaction for preparation,
the inbound, and its audit facts. The pool connection is returned before
telemetry emission, Redis wake, or live `InboundArrived` publication. A replay
or reconciliation repairs the original inbound's wake and live hint when it
is still pending. Known Redis/network errors use the existing bounded
best-effort policy. Unexpected errors propagate with the committed receipt.

An HTTP post-commit error returns the existing 500 error envelope with
`retryable=false`, `committed=true`, `inbound_id` and the request's original
`idempotency_key`. A same-key retry or `/messages/reconcile` returns that same
row and repairs its pending tail without another chat or audit write.
A caller cancellation can lose its response after commit; it must reconcile
with the original key. Without a key, the receipt still proves commit but a new
request has no same-operation identity. No notification registry, UI outbox or
new durable custody mechanism is introduced. Publication adds its bounded
transport latency to the current request.

The completion digest uses this same awaited path as a heartbeat-service caller,
not an HTTP request. Unknown errors reach that service's existing `TaskGroup`;
the stable digest key reconciles a later service restart before event rows are
marked. The accepted boundary is recorded in
[Explicit runtime ownership boundaries](https://github.com/zhiyuan-zhang0206/Meiva/blob/14a32f8a362ac6cc55b277c49e48e86f39d06347/docs/decisions/engineering/design/simplification/2026-10-09-explicit-runtime-ownership-boundaries.md).

`client_message_id` still lives on the inbound row: identical body/source/target
replays recover the original id even after Runtime adds its own reservation,
handoff, pickup or recovery fields. Changed caller payload raises
`ClientMessageConflictError`, and distinct or absent keys retain their existing
meaning. This refactor adds no receipt table or permanent tombstone; deleting
that row still removes this identity's evidence. The primitive is not a provider
source admission or execution guarantee. It changes no ingress seen-set, routing,
command uncertainty or cursor behavior.

Owner: [Inbound Provenance Facts](inbound-provenance.md).

## Retry consumers

`delivery.retry.retryable_response` owns the gateway retry policy. HTTP
429/502/503/504 remain eligible for bounded recovery. A structured
`retryable=false` or `committed=true` refuses automatic replay, and HTTP 500
exposes the original response once. The durable receipt and key remain
available on `HTTPStatusError.response`.

SDK and CLI transport retries reuse the logical key within the same send.
A later send gets a new key by default. A caller that retained the original
key can reconcile explicitly. See the [idempotency contract](../../../../gateway/docs/idempotency/idempotency.md).
