# Large-scale agent orchestration

One agent leading a handful of peers works today. One agent leading a hundred does not: the skill for it has not met a
real run of that size, and no surface acts on many agents at once.

## The leader skill: distill it from a real run

The `meiva-fleet` and `meiva-dynamic-workflow` skills are a first cut: decompose, dispatch, collect, evaluate, converge.
What is missing is what only a real run of a hundred agents teaches: how to track them, re-task the stragglers and
keep the whole from thrashing. The skill should be written after such a run, not before it. A procedure written in
advance would hold guesses.

The question to answer from that run: do `spawn`, `send_message` and schedules stay ergonomic at that size, or does the
leader need to address a group (broadcast, ask a subtree, wait for many)?

## Controls for the user

The `/fleet` board (lineage graph, task views, notice queue) was removed on 2026-12-03. The agent list and an Agent's
Descendants view show label, activity and lineage now. Neither acts on more than one agent. These were planned for the board and have no
place yet:

- stop a subtree or a selection of agents;
- send one message to a group;
- a Ctrl+K palette over the actions that exist as buttons.

They follow from what the leader skill turns out to need, and the user and the leader need the same operations: the web
UI shows them, and the SDK has to carry them.
