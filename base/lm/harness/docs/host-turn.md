# Managed harness sessions

The Meiva Multi-Harness Runtime (MMHR) manages one resident session per active agent. Each harness owns its
conversation, including turns triggered by background work. The common session protocol covers
opening a fresh or resumed session, delivering and steering chat, targeted interrupt, compact,
context usage, and close.

MMHR subscribes to session events before submitting input and continuously drains that stream.
One command lane serializes input, interrupt and compact. A batch contains an ordered prefix of
eligible inbox rows and has a deterministic input key. A steer snapshots the eligible queue and
addresses the observed turn. A harness may close, start another turn, or consume a queued input
while the user is idle.

## Session binding

MMHR saves the opened native session ID before delivering input. The host keeps one
current record per agent and external harness using `FileSessionRegistry`. The records
are under `state/harness/sessions` within the host home, keyed by the lossless decimal
representation of the agent UUID. Startup reads this binding before scanning the provider's
record. An explicit external handoff can start a fresh native session and replace that
harness's binding once the new identity has been verified.

## Durable projection

Session events carry transient work and context. Terminal activity and session exit wake the record
projector. After a restart the same record readers run as the first step of an Agent's delivery lane, before the
next eligible delivery, when the previous Host left a turn or an offered input unsettled
([decision](../../../../docs/decisions/runtime/processes/startup/2026-12-23-a-start-does-not-wait-for-agents.md)). A TurnStarted
event can have input or harness origin. A harness-origin turn can absorb inbox members and retains
its origin.

The agent database stores settled identities and consumed input links in
`host_projected_turns` and `host_projected_turn_inputs`. A record
range that cannot be read appears as a `projection_gap` timeline item. A turn and its
visible reply commit together. When the timeline refuses the reply, the turn is settled all the
same and the Host shows it later
([projection](../../../../meiva_meta_harness/agent_host/invocation/docs/projected-turns.md#the-timeline-is-downstream)).
Quiet turns create no unread publication. History, last reply, unread and notification preview follow the same
publication reference.

Usage is not part of a turn. The Host books each model call by itself, from the same record files
([LLM usage](../../../../meiva_harness/lm/usage/README.md#external-clis)).

The live event frame tells MMHR when to scan. [Durable evidence](input-output-evidence.md)
determines the final output and input attribution. A provider writer that has stopped can leave
a readable open span, which projects as interrupted. A verified later close can resolve that
span under the same identity.

## User compact and the context meter

A compact command waits for the chat queued before it, runs at idle, and reports completion after
the adapter confirms its provider-specific boundary. Later chat waits until that control finishes.
The context meter follows the active harness's context usage and its compaction events.

## Session shutdown

A session can remain resident while it has queued input or background work. On shutdown MMHR stops
new input and drains the session through the protocol's close and process-tree reap. The host
then scans once more, with the writer gone, before admitting another writer.
