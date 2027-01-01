# Show what changes the user's expectation

## Context

[Workspace files and working rules](../../agents/context/recall/2026-12-24-workspace-files-belong-to-every-harness.md)
told a finished result as soon as it stood on its own, because Agents had held back what a worker
handed in. That draws the line at the completion of a subtask, which says nothing about its value to the
user. An Agent that had already said it would report when everything was ready then announced each check
that passed on the way. By the same rule that was as important as an experiment that overturned what the
user believed.

## Decision

**After a wake that was not the human's, a message is measured against what the user expects now.** Their
request, their open doubts and the last displayed message set that expectation. Three things are shown:
a request finished as a whole or at the point where they asked to hear, a changed belief or expectation,
and an urgent risk or a step only they can take.

**Expected progress is pulled, not pushed.** It goes into the steps and `to_user.md`, which the user opens
when they want to. A user who asks how it is going is using that side, and the question alone is no sign
of a missed report.

`_USER_ATTENTION` in `mmhr/agent_host/invocation/composer/guidelines.py` owns the rule. Skills and docs
refer to it as the core user-attention test and keep no list of their own.

## Alternatives rejected

- **Keep "do not hold a finished result back" and add exceptions for pipelines.** The exceptions would
  have to name every kind of step, and the line would still be in the wrong place.
- **Show only the final result.** It hides a breakthrough, a failure or a broken promise until the end.
- **A separate judge that decides the visibility of a turn.** The Agent already holds the request and its
  own last message, which are what the decision needs.

## Consequences

A partial result that meets expectations is no longer announced, also when a peer finished it. The user
finds it in the steps and `to_user.md`, so those have to be current. The rule was not replayed on recorded
wakes; the tests check the text of the prompt, not how a model follows it.
