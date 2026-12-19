# Agent harness identity

A **harness** is the shell that runs the agent loop; the **model** and its
**provider** are separate choices. `base/agents/birth/harness.py` owns the
vocabulary and the two rules that settle a value: `resolve_birth_harness` decides
what a birth gets, `probe_local_harnesses` reports what this machine can run.

## The value set and where it lives

`Harness` (`base/api_contracts/agent_contract.py`) is the source of truth for the
four legal values: `meiva` (the built-in runtime), `claude_code`, `codex` and
`antigravity`. It is locked to the `agents_meta.harness` CHECK by
`tests/contracts/test_db_check_enum_sync.py`; adding a harness means editing the
enum, the column and its CHECK together, while retiring a harness follows
expand-contract (`kimi_code` remains in the DB CHECK in phase 1 so historical
rows are not rewritten or rejected on upgrade).

## Typed harness facts

`base/api_contracts/agent_contract.py` owns the adapter and capability facts.
`HarnessAdapterFacts` (`HARNESS_ADAPTER_FACTS`) names the adapter kind
(`built_in` or `external_cli`) and launchability. `HarnessCapabilities`
(`HARNESS_CAPABILITIES`) declares the feature grid every caller reads for gates and help visibility
(`can_fork`, `can_compact`, `can_attach`, `can_restart_while_running`,
`has_context_meter`); fork locality is derived from the adapter kind, so every
external CLI source forks only on its own machine.
The composer `/compact` command and the live context-usage meter are no longer
gated by `can_compact` or `has_context_meter`: every harness offers `/compact`
(the external host runs the resident session's compaction, while `meiva.self.compact`
stays native-only and points external callers at `/compact`) and the Inspector
meter reads the snapshot for all four harnesses. The leftover booleans remain
only for the native-only `attach`/`compact` SDK help and call-time refusal until
their follow-up deletion.
`UNKNOWN_HARNESS_CAPABILITIES` answers a caller whose harness name this build does not know.
`HARNESS_BILLING` owns billing. Prompt
profile facts (file tool, prompt tone variant, built-in timeout note) live in
`INPUT_PROFILES` (`meiva/input_composer/profile.py`).

Adapter and capability gates read these typed facts instead of comparing
harness names. Per-CLI behavior (binary lookup, login probes, record parsing,
prompt and provider-home settings) still matches its own harness value. The
remaining built-in and adapter-kind gates are:

- `agent/runtime/native/turn.py:37` and `agent/runtime/native/seal.py:90`
  (native turn and checkpoint binding; move with the native runtime change
  N1)
- `base/agents/epochs/native_slice.py:12,30` (the native epoch slice filters
  `Harness` values against the built-in harness name)
- `base/agents/birth/harness.py:349`,
  `base/agents/birth/harness_cli_login.py:160` and
  `base/agents/birth/harness_credentials.py:102` (exhaustive `match` arms
  assert the built-in harness has no external CLI login or stored credential)
- `base/agents/runtime_events/host_resume.py:93` (hardcoded external-harness
  tuple for provider resume bindings)
- `services/agent_runner/agent_host/invocation/host_runtime/config.py`
  (`Harness.MEIVA` at lines 184, 201, 349 and 398; host config validation,
  touched by `s4/env-to-launch-specs`)
- `services/agent_runner/agent_host/invocation/provider/host_turn.py:120`
  (host-harness admission; owned by `s4/env-to-launch-specs`)
- `services/agent_runner/agent_host/invocation/host_runtime/interactions/operator_contracts.py:70`
  (fallback ordering; owned by `feat/steer-or-queue`)
- `services/agent_runner/agent_host/invocation/host_turn.py:463,647,656,731`,
  `services/agent_runner/agent_host/invocation/host_native.py:110,120,339,360,376`
  and
  `services/agent_runner/agent_host/invocation/host_runtime/interactions/usage_ledger.py:293,652`
  (`"meiva"` result and native-binding checks; owned by
  `n1/meiva-harness-process`)
- `services/agent_runner/agent_host/invocation/host_runtime/interactions/external_mcp_bridge.py:106,498`
  (hardcoded default `available_harnesses`; owned by
  `s35/slice5b-peer-effects`)

The remaining harness-name literals are value definitions and defaults
(`DEFAULT_HARNESS`, the adapter/capability/billing tables, `INPUT_PROFILES`,
`NATIVE_HARNESS`, `_PRE_FIELD_HARNESS`, type literals and CLI choices) or
per-CLI implementation dispatch, not adapter-kind gates.

Record-read eligibility is owned by the dispatcher in
`base/agents/history/transcript_timeline/record/harness.py`.

## How a harness bills

`HarnessBilling` (`api` / `subscription`) sits beside the enum; `HARNESS_BILLING`
maps every harness to one and raises at import on a gap. The built-in runtime is
metered, the external CLIs are subscriptions: a subscription pays nothing per
token, and one model costs differently per loop (2026-10-20).

`agents_meta.harness` is `NOT NULL DEFAULT 'meiva'`. Every row that predates the
column was born on the built-in runtime, which is exactly what the default and
migration `20261019T092549_agents-meta-harness.sql` record.

The birth boundary carries the value: `create_agent_row(harness=...)` takes a
plain spawn's requested harness (None = the built-in runtime) and lets a fork
inherit its source's, then `insert_agent_birth` writes it and raises
`ForkHarnessMismatch` for a cross-harness fork.

## One key in the overlay, one column in the row

A caller names the harness as `config_overlay["harness"]`, at spawn and at restart alike.
It is declared in `COLUMN_OVERLAY_KEYS` (`base/agents/model/overlay_columns.py`) and is
deliberately not a framework `Settings` field: it has no cluster default, no `.env` alias, no
lifecycle class, and no copy in `agents_meta.config_overlay` or `birth_config`.
`agents_meta.harness` stays the only place it is stored. Every reader takes the key out with
`split_overlay_columns`, which returns the parsed `Harness` (None when the key is absent, so each
caller keeps its own default: native for a plain spawn, the spawner's for an agent spawn, the
source's for a fork, the stored one for a restart) and the remaining config fields. An unknown
value, a non-string or a null raises `InvalidConfigOverlay`. `SpawnAgentRequest` does this at
validation (HTTP 422), so its `config` holds config fields only and `harness` is a derived value;
the config-field validators reject a `harness` key that was not taken out first as an unknown key.
## Switching and the first input

An agent can run on whichever harness fits the task or has available subscription
quota. Its UUID and workspace persist across switches, and only one harness runs it
at a time. Use `meiva.self.restart(letter, config_overlay=...)` inside a running turn,
naming the target harness and model. MMH records the request, waits for the turn to
settle, and applies it before taking the next queued input. Operators use
`meiva agents configure` with `--harness`, `--model`, and an optional `--message`
for an idle agent.

**A switch shares no conversation.** The target starts with its own history and prompt.
Returning to a harness resumes its own saved session when one exists. The switch
does not replay an earlier transcript or call a model to summarize it. The first
input carries these MMH system notes in order:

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

## MMH input composition

[`meiva/input_composer`](../../../../meiva/input_composer/README.md) owns inbox
framing and MMH standing and per-turn notes for the built-in and provider harnesses.
Both free human chat and system notes enter the model in the user role. Standing
input includes portable guidance and reply visibility, timezone, agent identity,
registered context notes in cache-rank order, and project and preloaded skills.
The memory feature contributes the shared and personal indexes, the ancestors'
`INHERIT.md` files, and the Meiva write discipline.

A new provider session receives standing context with its first input. A resume
of the same Claude session, Codex thread, or Antigravity conversation continues
with its existing context. If a resume reports a different identity before
input submission, the Host opens a fresh session and includes standing context
with its first input.

Claude's `system/compact_boundary` and Codex's completed `contextCompaction` item
trigger one standing-context note through the active turn's steering interface.
Before the next input, the Host compares the latest compaction with the latest
recorded standing-context delivery. That comparison also works across Host
restarts. A resident remembers an accepted note for the same boundary while its
record catches up. Multiple idle compactions before the next input produce one
note. Antigravity uses the native `step_index` of `CHECKPOINT` and input rows across
its full and lite transcripts. It receives the note with the next input.
The built-in loop reads its memory notes and discipline through its own window
initialization. Its project skill note adds skills outside its SDK skill index.
Handoff letters and per-turn items follow their original delivery rules.

MMH launches Claude with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and Codex app-server
with `-c features.memories=false`, `-c memories.generate_memories=false`, and
`-c memories.use_memories=false`. These launch settings apply to MMH processes.
Standalone use keeps its native settings. All MMH agents use
`meiva.memory.SHARED_PATH` and `meiva.memory.PERSONAL_PATH`.

## The fork rule

A fork keeps its source's harness. `meiva`, `claude_code`, `codex` and `antigravity`
sources fork (an external one only onto its own machine, because the CLI session it
clones is a local file; see
[forking an external harness agent](../../../lm/harness/docs/fork.md); Antigravity
requires `agy` 1.5.23 or later on its first start). Naming another harness on a
fork or forking an external source onto another machine raises
`ForkHarnessMismatch` (`fork_harness_mismatch`, HTTP 400) in prechecks and the birth
transaction, rolling the birth back; the locality rule is derived from the adapter
kind and requires the target on that source host.
A source with no launcher raises `HarnessNotLaunchable`.

## No launcher, no birth

Recording a harness no launcher serves would make the column a claim about a
runtime loop that is not running, so such an agent could not run until it was
switched onto another loop. The birth boundary refuses it, and two run-time
gates keep rows born before the rule inert. The set, both gates and what
"launchable" does not promise:
[launchable harnesses and the birth gate](launchable-and-birth.md).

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

## Subscription quota fallback

An Agent Host can keep an ordered fallback list in an Agent's runtime override.
The switch keeps the Agent UUID, alias, workspace, inbox and timeline. The Host
ends and isolates the outgoing provider writer, commits the new runtime, and
admits later inputs on the new harness. Failed chat inputs from a quota-ended
turn get fresh delivery keys and are retried in their original order before new
chat when a provider terminal establishes that no model steps or tools ran.
Successful results and their records stay on the timeline.

Set the current model and ordered fallback with the local Host CLI:

```sh
meiva agents configure 405 --model claude-sonnet-4-6 \
  --quota-fallback '[{"harness":"codex","model":"gpt-6.3-astra","reasoning_effort":"high"},{"harness":"antigravity","model":"gemini-3.1-pro","reasoning_effort":"high"}]'
```

Omit `--quota-fallback` to preserve it or pass `[]` to remove it. The list
can name each harness once. A running Agent only considers entries after its
current harness if it appears in the list. When the current harness is absent
from the list, selection starts at its beginning. The Host checks the target's
launch and model catalogue and skips exhausted accounts, unsupported models or
efforts, and harnesses without a usable launch configuration. The API-billed
`meiva` harness may appear last. An agent configured for an external harness uses
its `native_fallback` launch profile with a prefix thread and its own model API
key file. An agent configured for Meiva uses its native launch profile.

An Agent with an ordered fallback pauses when its subscription is exhausted
and no configured destination is available. An Agent without a list continues
normal turn admission.
Resetting a subscription does not move an Agent back to it. The Host records
each switch and its reason as a lifecycle note in the Agent's existing timeline.
At 90% used, a running Agent gets a quota note on its timeline. If the
Host first warns an Agent as it starts a turn, the note accompanies that
turn's input. Each Agent gets at most one note per account window. A note
can name the next available fallback and help the Agent prepare a catch-up
letter. Warnings expire at the account reset and never start a turn.

While its current account still has quota, an Agent whose Host SDK is enabled
can leave a catch-up letter and schedule its own switch with
`meiva.self.restart(message=letter, config_overlay={"harness": "codex",
"llm_model": "gpt-6.3-astra", "reasoning_effort": "high"})`. The Host validates
the target, stores the request, and applies it when the outgoing turn is done.
The pending restart and the active pin refer to the handoff inbox receipt.
See [Host-local subscription balances](../../../../services/agent_runner/agent_host/invocation/docs/subscription-balances.md)
for account binding, exhaustion and the warning window.
