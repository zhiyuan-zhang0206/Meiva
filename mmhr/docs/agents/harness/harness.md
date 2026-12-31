# Agent harness identity

A **harness** is the shell that runs the agent loop; the **model** and its
**provider** are separate choices. `mmhr/domain/birth/harness.py` owns the
local probe that reports what this machine can run (`probe_local_harnesses`);
the host-local birth path resolves and validates a child's harness before
committing its row.

## The value set and where it lives

`Harness` (`base/api_contracts/runtime/agent/agent_contract.py`) is the source of truth for the
four legal values: `meiva` (the built-in runtime), `claude_code`, `codex` and
`antigravity`. It is stored in the `harness` column of the host registry (`host_agent_registry`).

## Typed harness facts

`base/api_contracts/runtime/agent/agent_contract.py` owns the adapter facts.
`HarnessAdapterFacts` (`HARNESS_ADAPTER_FACTS`) names the adapter kind
(`built_in` or `external_cli`) and whether a running process survives the
replacement of its CLI files. The visibility of SDK attach
and compact is derived from the adapter kind: an external harness hides
`meiva.self.attach` and `meiva.self.compact` from help and refuses the calls. Every harness offers the same agent-level
operations: `/compact` (the external host runs the resident session's own
compaction) and the Inspector's live context-usage meter (the live snapshot's
`context_usage` for all four harnesses). There is no capability table. The
built-in Meiva Harness also accepts a caller-authored summary through
`meiva.self.compact(summary)`; on an external harness that call raises a clear
error pointing at `/compact`.
`HARNESS_BILLING` owns billing. Prompt
profile facts (file tool and whether it takes `~`, prompt tone variant, built-in timeout note) live in
`INPUT_PROFILES` (`base/agents/prompt/profile.py`).

Adapter gates read these typed facts instead of comparing harness names.
Per-CLI behavior (binary lookup, login probes, record parsing, prompt and
provider-home settings) still matches its own harness value.

Record-read eligibility is owned by the dispatcher in
`mmhr/agent_host/history/transcript_timeline/record/harness.py`.

## How a harness bills

`HarnessBilling` (`api` / `subscription`) sits beside the enum; `HARNESS_BILLING`
maps every harness to one and raises at import on a gap. The built-in runtime is
metered, the external CLIs are subscriptions: a subscription pays nothing per
token, and one model costs differently per loop (2026-10-20).

Host-local birth carries the value: a spawn that names no harness runs on the
one its parent runs on now, whichever of the four that is, and the child row is
committed only after validation. The child UUID and workspace are allocated in
memory and the workspace is created empty before that step; a failure removes
the workspace best effort, and birth keeps no reservation or operation key.

## One key in the overlay, one column in the row

A caller names the harness as `config_overlay["harness"]`, at spawn and at restart alike.
It is declared in `COLUMN_OVERLAY_KEYS` (`meiva/agents/overlay_columns.py`) and is
deliberately not a framework `Settings` field: it has no cluster default, no `.env` alias, no
lifecycle class, and no copy in the agent's config overlay or `birth_config`.
The registry column is the only place it is stored. Every reader takes the key out with
`split_overlay_columns`, which returns the parsed `Harness` (None when the key is absent, so each
caller keeps its own default: the spawner's for a spawn, the stored one for a restart) and the
remaining config fields. An unknown value, a non-string or a null raises `InvalidConfigOverlay`.
The config-field validators reject a `harness` key that was not taken out first as an unknown key.

## Switching and the first input

An agent can run on whichever harness fits the task or has available subscription
quota. Its UUID and workspace persist across switches, and only one harness runs it
at a time. Use `meiva.self.restart(letter, config_overlay=...)` inside a running turn,
naming the target harness and model. MMHR records the request, waits for the turn to
settle, and applies it before taking the next queued input. Users use
`meiva agents configure` with `--harness`, `--model`, and an optional `--message`
for an idle agent.

**A switch shares no conversation.** The target starts with its own history and prompt.
Returning to a harness resumes its own saved session when one exists. The switch
does not replay an earlier transcript or call a model to summarize it. The first
input carries these MMHR system notes in order:

1. The caller's letter, when present, verbatim up to 64 KiB of UTF-8. Write it like
   a compact summary, with the goal, current state, decisions and their reasons,
   completed work, next steps, and relevant files and IDs.
2. The mechanical handoff. It states the previous harness and why its stretch
   ended, the current steps checklist goal and items, open questions, up to three recent exchanges
   visible to the human (600 characters per excerpt), the unprocessed inbox count,
   and how to page the full timeline through `meiva.self.timeline()`.

The Host queues the letter and mechanical snapshot as one inbox entry. Runtime
overrides point to that receipt, and the successor consumes it with its first
successful input, including when a saved session is resumed. If the provider
refuses before submission, the same inbox note remains available for the next
input. An explicit restart can wake the agent with its system note. A quota
fallback delivers the note with runnable work, ahead of the failed input when
it is retried.
See [the switch decision and its addendum](../../../../docs/decisions/agents/graph/2026-11-12-harness-switch-keeps-session-records.md).

## MMHR input composition

MMHR composes the standing context and the Recall notes of every harness:
[Standing context and Recall](recall.md). Free human chat and system notes both enter the
model in the user role.

A new provider session receives standing context with its first input. A resume
of the same Claude session, Codex thread, or Antigravity conversation continues
with its existing context. A resume that reports a different session identity
fails before the Host hands over the input. This keeps queued input tied to
the intended conversation.

A compaction makes the standing context due again; [when each harness gets
it](recall.md#after-a-compaction) differs. Before the next input, the Host compares the latest compaction with the latest
recorded standing-context delivery. That comparison also works across Host
restarts. A resident remembers an accepted note for the same boundary while its
record catches up. Multiple idle compactions before the next input produce one
note. Antigravity uses the `step_index` of `CHECKPOINT` and input rows across
its full and lite transcripts.
The built-in loop reads its memory notes and discipline through its own window
initialization. Its project skill note adds skills outside its SDK skill index.
Handoff letters and per-turn items follow their original delivery rules.

MMHR launches Claude with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, and with
`CLAUDE_CODE_SILENT_TURN_REMINDER=0` because the CLI's reminder to update the user
contradicts MMHR's display rules. It launches Codex app-server
with `-c features.memories=false`, `-c memories.generate_memories=false`, and
`-c memories.use_memories=false`. These launch settings apply to MMHR processes.
Standalone use keeps its own settings. All MMHR agents use
`meiva.memory.SHARED_PATH` and `meiva.memory.PERSONAL_PATH`.

## Managed sessions and their records

The [provider session contract](../../../../base/lm/harness/docs/harness.md)
gives the Host one delivery and event interface across all four harnesses.
The Host uses native input receipts and turn events for live delivery. It
isolates the previous writer before recovering its session, so only one
process can extend a provider record.

The [Host turn projection](../../../agent_host/invocation/docs/projected-turns.md)
uses provider records and sealed native checkpoints to settle inputs and
publish the durable timeline. A live preview can change or disappear before
that record arrives, so draft text and tool activity stay in memory. For
Antigravity, [Connect supplies live background work](../../../../base/lm/harness/antigravity/docs/antigravity.md#background-updates-and-record-reads)
and ACP receipts establish provider acceptance. Transcript evidence determines
what belongs in the recorded conversation.

## No launcher, no birth

Every harness has a launcher in this release. What differs is what a machine has
configured: the birth boundary picks the machine's profile for the harness
(`select_birth_profile`) and refuses one it has no profile for, before any
registry row is written. A profile whose CLI or SDK is missing fails at birth or
on the first turn.

## The availability probe

The local SDK reports installed/sign-in evidence per harness. Probe semantics and
explicit frontend refresh are owned by [Harness Availability](availability.md).

## Which models a harness runs

The model registry owns that matrix: a model declares the external harnesses that
can run it, and `GET /api/models` publishes the answer per model. The spawn form
filters its model column by it.
[Which models a harness runs](harness-models.md).

## Choosing a harness for a new agent

The spawn form reads the last per-machine snapshot and checks a runner only when
Refresh is pressed. See [Harness Availability](availability.md).

The New Agent form (`GET /api/agents/create-options`, `POST /api/agents`) offers
`meiva` wherever the host configures `meiva_harness_executable`. Its models are
the Meiva Harness catalog (`meiva-harness --models`): every spawnable model that
is not superseded, with the model's `effort_levels` and its tuned default effort.
A host that cannot read the catalog lists `meiva` as not launchable with the
reason. A born
`meiva` Agent gets a prefix launch profile; its label
stays in the birth facts. The host prepares its launch configuration when the Agent is
born and again whenever the host provisions it.

## One check of the model and effort

`HarnessRestartCatalogue.check_model` decides whether a machine can run a harness, model and
effort. The New Agent form, `meiva.agents.spawn`, `meiva agents configure` and `self.restart` all
call it before anything is written, also while the Agent is in a turn. It reads the harness's own model list on the machine the Agent
runs on and [caches the result for 15 minutes](../../../agent_host/invocation/host_runtime/provider_settings.py).
A list that cannot be read refuses with the reason, and the next request tries again.
A refusal names the models or efforts available, and another harness on that machine when it
offers the model. A missing effort means the model's own default.

For another machine the parent's host fills in the harness and sends the spawn; only the target
checks it, and its reason comes back to the caller. A cold list can take several seconds to read
(Antigravity), so that call waits `CATALOGUE_CHECK_TIMEOUT_S`.

`configure` checks the whole resulting setting. An Agent whose current model has left the list
keeps running on it, but changing only its effort is refused until the model is changed too.

## Switching harnesses

A harness switch keeps the Agent UUID, alias, workspace, inbox and timeline.
The Host isolates the outgoing provider writer, commits the new runtime and
records the handoff in the existing timeline.

Use `meiva agents configure 101 --harness codex --model gpt-6.3-astra` to
switch an Agent. Pass `--message` to leave a catch-up letter for the
successor. `--clear` restores the birth configuration.

An Agent with the Host SDK enabled can request its own switch with
`meiva.self.restart(message=letter, config_overlay={"harness": "codex",
"llm_model": "gpt-6.3-astra", "reasoning_effort": "high"})`. The Host validates
the target's launch and model, stores the request and applies it after the
outgoing turn ends. New messages wait for the successor from then on.

### A change during a turn

A change asked for while a turn runs, by the user or by the Agent itself, never touches that
turn. The Host checks it at once, stores it next to the present settings and applies it when the
turn ends, before it takes the next input. It survives a Host restart.

- There is one waiting change per Agent, and the last request wins. A request that names no harness
  is about the harness of the next turn: new settings for a waiting switch keep that switch and its
  letter. A request for the harness that runs now drops the switch.
- The reply of `configure` carries it as `pending_runtime`, and so do the roster row and the
  `after_turn` column of `meiva agents ls`.
- The handoff note is written when the switch happens, so it describes the finished turn. The
  timeline shows the reason and the letter; the harness reads the letter once, with its first input.
- If the change is refused when the turn has ended, for example because the other CLI was logged out,
  it is over: the Agent works on with its present settings and a system notice, which the timeline
  shows, says why. The notice opens a turn only after a self-restart, whose Agent has stopped
  working. A catalogue that cannot be read refuses nothing: the switch was checked when it was asked
  for, and a harness that then does not start is reported like any other.
- Until its change is over an Agent does not move to another Host; the move is refused and says so.
- If the change cannot be stored, the next turn waits and the Host tries again;
  `pending_runtime.problem` and the Host log say why.
- A release without waiting changes cannot open the database they are in. Going back to one gives up
  the changes that wait and keeps the present settings
  ([runbook](../../../../docs/conventions/runbook.md), Manual recovery).

[Subscription balances](../../../agent_host/invocation/docs/subscription-balances.md)
are available to operators in Host status. Provider turn failures appear in
the Agent's timeline.

What MMHR adds to a harness's input: [Standing context and Recall](recall.md).
