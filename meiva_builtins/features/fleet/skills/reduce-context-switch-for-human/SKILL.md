---
name: reduce-context-switch-for-human
description: "Coordinates reporting for delegated Meiva work. Use when choosing queue versus push updates or protecting the user's attention during delegation."
---

# Reduce Context Switch for the Human

Every visible delivery costs the human attention, including a queued message
that creates an unread indicator. Apply the core user-attention test first;
queue versus push and recipient routing come after that decision.

The core prompt gives every agent the user interruption boundary. Use the
[Fleet peer reporting contract](../meiva-fleet/SKILL.md#peer-reporting-contract)
for peer reporting and cadence.

## Default: queue, never push

Use `meiva.ui.ask` for questions and the configured publish/text protocol for
results that pass the core user-attention test. Publications retain unread state,
and questions retain pending answers. Neither needs a separate notification call.

## Delivery and aggregation

Each publication appends history, and each Ask preserves its own answer. Preserve
unread information and deliver each substantive user result once. Preserve direct
human answers, usable requested results, important new facts, changed promises,
adverse outcomes and corrections to conclusions the user relied on. Keep routine
progress, such as waiting for CI when the recipient has no action to take, in the
working record.

## A direct reply is the user responding

Interpret direct messages in context. Preserve the original question and its
receipt; answering a question in the Ask UI settles it explicitly. Do not infer
approval from a read receipt, silence or a suggested Note.

## Roll-up bisection

- **Authorization / decision** — something only the user may decide — goes to the user directly, from any depth in the tree.
- **Delegated work** — when a report passes the
  [Fleet peer reporting contract](../meiva-fleet/SKILL.md#peer-reporting-contract),
  send it to the delegator through `send_message` for aggregation. Apply the core
  user-attention test to any resulting publication.
- No task, no manager: apply the same user-attention test before direct delivery; do not manufacture a hierarchy to relay through.

## Emergency push

Push only for a true emergency: irreversible risk in motion, the whole effort blocked on the user, or the user explicitly asked to be woken for this. Everything else queues.

A push is out-of-band delivery to wherever the human actually is; find the channel yourself through an available, authorized channel. This skill sets when, not how.


## Checking instruction changes

Check both routine-noise suppression and important result retention. Static
prompt checks and manual scenario review establish instruction coverage, not
model adherence or production behavior rates.
