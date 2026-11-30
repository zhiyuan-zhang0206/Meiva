# Anti-RL-Bias Mechanisms

RLHF-tuned models carry two habits that hurt a long-lived agent: treating a
text turn as "I answered, therefore I'm done", and going quiet when unsure. Meiva
answers both from the system layer — first-class verbs, daemons and hooks that
turn ambiguous silence into supervisable state. A fleet that runs unattended
cannot afford agents that look done when they are not, or that stall silently
instead of asking; an agent that declares intent beats a prompt that asks it to.

A completed model response without a tool call may end quietly, including
a reasoning-only response. Silence alone does not authorize another model
call or a forced completion message. Explicit wake-ups and scheduled reminders
continue to supervise outstanding work.

## Mechanisms

1. **Capabilities drift check** — `agent/graph/hooks/capabilities.py`. Before every LLM
   call the live skill index is diffed against the snapshot the context window
   was built from; skills installed since are named in one system note, so an
   agent cannot silently rebuild a capability it already has.
2. **Scheduled follow-up** — set a schedule for timed or recurring checks on
   outstanding work. Deliver results through the applicable user or peer channel.
3. **Delivery semantics** — a bare text turn delivers nothing:
   `meiva.agents.send_message` (peers) and a reply that carries the user-display prefix (the user) are the only
   delivery verbs, so "not done yet" must be said out loud and silence reads as
   busy ([why](../../docs/decisions/agents/messages/2026-08-01-one-send-is-one-inbound.md)).
4. **Standing memory injection** — the memory index (`MEMORY.md`) is injected at
   cold start and after every compact, so long-lived rules stay in front of the
   agent ([Memory Injection — The Three Memory Notes Behind the System Prompt](../graph/docs/context-notes/memory-injection.md)).
5. **Prompt-layer discipline** — agents give scope and trade-offs, never time
   estimates, and describe current behavior
   ([`communicating-with-user.md`](../../docs/conventions/communicating-with-user.md)).
