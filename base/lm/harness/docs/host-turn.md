# Runner-owned external turns

The host daemon admits a single local inbox operation before dispatch. The
external adapter receives the explicit executable, canonical workspace, provider
home and stable inbox operation key. It launches the normal provider session
transport directly with an explicit child environment. No Postgres, Redis,
or gateway is needed for the dispatch and record read. Provider authentication
and any tools invoked during a turn keep their own dependencies.

The standalone host passes an allowlisted environment. Each provider CLI runs on
the user's default login and config home (`$HOME/.claude`, `$HOME/.codex`,
`$HOME/.gemini`); Meiva supplies no token, API key or config-dir override, and
neither provider adopts an ambient API key. The allowlist carries the
web-search keys (`BRAVE_API_KEY`, `JINA_API_KEY`,
`DEEPSEEK_API_KEY`) from the host credentials file for an SDK child's
`meiva.web` calls; model provider keys stay out. Network proxy settings use the
explicit environment passed to the session. Custom provider endpoints and trust
configuration belong in the provider profile or configured executable.
When the turn carries Meiva SDK tools, the launch also names the SDK
interpreter, the host SDK socket and `MEIVA_HOME` set to the host home, so a
`meiva` process started from the provider's shell resolves the host home rather
than the `~/.meiva` its provider `HOME` would imply. A tools launch without a
host home is refused.

## Chat steering

The agent host offers newly committed local and peer Chat receipts to the
running foreground. The next eligible receipt is reserved before delivery and
becomes visible when the provider confirms it in context. Antigravity and Claude
drain every queued receipt into the active turn as steering prompts, so a later
receipt does not wait for an earlier prompt result; the exact transcript row
bound to a steered input key can confirm its in-context state during the active
turn. The Claude CLI owns its queue: it joins each prompt to the turn at a tool
boundary or runs it as a successor turn, and Claude's reader stays with every
input that revives as a successor turn. Codex keeps one outstanding steering
input. Explicit refusals return
to the queue at the original position. A Claude input that the provider revives
at a turn boundary stays with the same provider process and event reader.

A provider answer receives one publication after the attributed inputs in
that provider turn. The sealed record verifies the sequence of receipts. An
unconfirmed submission holds the inbox for reconciliation after interruption
or daemon restart. Once a Claude turn's CLI is gone (a shutdown, an isolated
writer), the record decides each unconfirmed steered input
(`release_unconsumed` in `invocation/settlement/recovery.py`, reading
`consumed_claude_inputs`): one whose uuid is a user row or a merged
`queued_command` settles with its turn, one the record lacks is released and
delivered again in inbox order, and an unreadable record leaves it to settle
with its turn.

## Operator `/compact` and the context meter

The operator's exact `/compact` composer command on an external agent is not
expanded into a provider prompt. It is committed as a queued chat row, so while
a turn runs it waits like any other queued input instead of steering. When the
row is claimed, the host calls the resident provider session's `compact()`
operation (the same adapter operation the session contract exposes), records a
completed row with no provider reply, and keeps the session for the next turn.
If the resident is running a turn of its own, the host defers the compaction
until that turn ends and then runs it.
An unavailable resident, provider rejection or CLI exit surfaces on that row as
`FAILED(NOT_SUBMITTED)` with the compaction error as its failure detail. The
native Meiva harness keeps its `meiva.self.compact(summary)` path; an external
`meiva.self.compact(summary)` call is refused with a message pointing at
`/compact`.

Every external session's last `ContextUsage` reading is recorded per Agent by
its resident and carried in the live roster snapshot's `context_usage`
(`used_tokens`, `window_tokens`). The built-in Meiva harness records the latest
checkpoint message's input-token occupancy and its configured model window in
the same field, and the Inspector renders used/window from that snapshot for
all four harnesses.

## Claude Code

`HostHarnessConfig.provider_home` is the Claude provider home (the default
`$HOME/.claude`), separate from the workspace. An existing agent supplies its migrated provider session UUID
for the first local turn. Later turns resume the last confirmed session in that
same workspace. A fresh launch gets a deterministic provider UUID in the input
key's namespace. Input and session UUIDs are distinct. An already existing fresh
record or a missing resume record requires reconciliation.

The session driver sends inputs through the SDK's stream-JSON transport and
requires an attributed result. Every turn of an agent runs in that agent's one
resident CLI (`HostClaudeResident`), which stays open after the turn settles so
the CLI's background work and timers keep running; `HostResidents` closes
it by the policy in [background work](background-work.md#when-a-cli-process-is-closed).
A failure before handing the input to the transport can be recorded as
unsubmitted; a resident that died before the input reached it is replaced by a
fresh CLI on the same record and the input is delivered there. A stop request
for a turn whose input reached the CLI is sent in band (a stream-json
`control_request` of subtype `interrupt`); the turn settles
`FAILED(INTERRUPTED)` and the CLI stays, with its background work. If the CLI
does not settle the interrupt in time the host closes it, and the turn still
settles interrupted. A timeout, disconnect or provider failure after dispatch
requires reconciliation, and the resident is closed.

A turn the CLI starts by itself, over a finished background task or a fired
timer, carries no input of ours. The resident proves it from the record and the
host records it as one `host_cli_turns` row, outside the inbox and admission;
its answer is published once and shows on the timeline after the inbox row it
followed. An
input is not held while such a turn runs: the resident writes it to the CLI at
once. If the CLI joins it to its own turn, that turn is the input's turn and is
not reported again. See
[background tasks](../claude/docs/background-tasks.md#outliving-a-host-turn).

The host adapter also requires Claude's JSONL evidence for the input and closing
row. Before resuming it checks the previous local proof, when present, and
captures the known record's byte floor, file identity, and a small boundary
digest. It then reads only the append window after that floor. One fresh or
resumed turn's append is bounded by the shared 16 MiB read budget. A larger
append, including a single row larger than the budget, requires reconciliation
after dispatch. Prior history can exceed this bound.

A reference contains the session and input UUIDs, stop row identity, the byte
span and its SHA-256. The provider record supplies the final assistant message.
Its bytes remain in that record. Later appends preserve earlier references.
A transferred copy verifies under the new canonical workspace when that copy
preserves the sealed bytes and is staged at the provider's project path.
For a published reply, the same span can supply completed Work steps when its
root chain still proves the exact inbox operation. Each displayed step pairs a
tool call with its own terminal result. It exposes only a fixed tool label,
an ordinal and completion status. Unmatched results and sidechain steps
are omitted, and unavailable work evidence leaves the reply available.

The host waits for a provider terminal event without a wall-clock limit on
the foreground turn. Provider request and interrupt timeouts still bound
individual protocol operations. Provider disconnects and results that cannot
be linked to the original input still require reconciliation when the input
may have been submitted.

## Live Chat

An operator on any cluster Node can watch an Agent at its current placement
generation. The gateway uses the cluster-token Node exchange with the active
host and serves one authenticated SSE connection per selected
conversation. The host waits for events in a bounded in-memory queue. No
history import or event broker is needed. A reconnect or expired cursor starts
with a reset, and the browser reloads the committed timeline. Drafts use
separate block and fragment indexes and are never used as durable replies.

The host starts a draft only after seeing a foreground turn for the submitted
input and a matching provider input acknowledgement. A text block must mark
its first line with `MEIVA_DISPLAY_TO_USER`. Claude and Codex receive this
instruction through their provider configuration. Codex also requires a
matched explicit final-answer item. Antigravity requires a block attributed
to this foreground input by the native planner record. Antigravity releases
only portions that satisfy the input acknowledgement gate while the turn is
open, including buffered text once the same block gains planner evidence. Reasoning, tool content, child output, and unmarked commentary stay
outside the stream. Native turns emit timeline updates on commit. Every
durable final reply still requires the sealed provider record or Native checkpoint.
Completed public progress blocks are visible after reconnect during an external
turn. Once the final reply is available, it represents the full public response.

Host Chat records attributed tool steps throughout an external turn. A step
uses a public operation name, an ordinal scoped to the input and the observed
phase. The host confirms the original foreground input before publishing
steps and commits each change before sending a timeline notification. Tool
arguments, outputs, provider identifiers, nested frames, and reasoning stay
out of this projection. A missing result leaves the last observed phase.

## Codex

The host opens the real Codex app-server on stdio in the workspace, on the CLI's
default `$HOME/.codex` home; it never sets `CODEX_HOME`. Every turn of an agent runs in that
agent's one resident app-server (`HostCodexResident`), which stays open after
the turn settles so its `unified_exec` commands and `spawnAgent` child threads
keep running; `HostResidents` closes it by the same policy as a Claude CLI
([background work](background-work.md#when-a-cli-process-is-closed)), and a stop
is sent in band as `turn/interrupt`. Each later turn is proved from a rollout
floor captured before its input. On resume it verifies the thread
reported by the app-server before submitting a new input. Its turn reference
uses the native turn ID, the app-server's input key, and a SHA-256 over the
rollout through the matching `task_complete` row. The rollout must verify that
the app-server input key belonged to that exact native turn. Developer-role
rows (model instructions, skills, permissions, memories, collaboration and tool
updates, Meiva's handoff note) are model context, never a submitted input or a
reply, so the proof ignores them whatever their shape or position. User-role
workspace context before the input must match an observed native row shape and
provenance for the same turn. Tool calls and results remain
part of the sealed turn, and the closing row supplies the final reply.
The host cold-reads the reply from the task completion row when its prefix
still verifies.
Work steps for published replies use terminal native tool items after the
verified inbox operation on that root turn. Raw call mirrors and child-turn
items do not produce steps.

Codex can also complete a root turn with an explicit empty final answer.
The host verifies the submitted client key, the root final item and its
matching empty assistant response row, and a successful terminal
`task_complete` with a null summary. This proof can reopen the same
session without publishing a reply. Other assistant rows still need
attributed output. The general delivery reconciliation scan keeps its
successor requirement for an empty result.

A resumed turn uses the app-server's restored plain rollout after opening
the thread. The host checks the previous local proof when present, captures
the byte floor, and verifies the bounded append. Its SHA-256 covers only that
span. The original session header is verified separately. Plain and compressed
cold readers preserve decompressed byte offsets, including older references
that start at zero. Reading an archived span may stream through preceding
bytes without retaining them. The header and one turn's append each use the
shared 16 MiB read budget. If the app-server cannot restore a plain rollout
before dispatch, the host holds the input for reconciliation without
submitting it.

## Antigravity

The host points the normal ACP transport at the explicitly configured
executable and the user's default home. Antigravity supplies the
conversation UUID through `session/new` or confirms loading that UUID through
`session/load`. The host requires ACP v1 and the transport's configured minimum
Antigravity version. It uses ordinary permission handling.

The foreground host proof requires the submitted input receipts and a recognized
ACP terminal response. The live adapter must attribute a span without relying on
its degraded projection fallback. A span may include multiple planner rows
and intervening native tool rows. The host verifies the input journal and
the live projection's file identity, row offsets and digests, then seals the
native span through its last attributed row. To publish a reply,
the host applies the timeline visibility rule to each attributed planner
text block before joining visible bodies in order. Cold reads check the sealed
bytes and apply the same projection. Earlier single-planner proofs remain readable.
Each proof is bounded to 16 MiB and 512 planner rows.
During a turn, a tool can appear as soon as its ACP call matches an attributed
native planner and the planner's foreground input has an exact durable journal
binding. Only that call and its paired result use this evidence. Antigravity's
ACP prompt result still supplies its normal delivery acknowledgement.
Cold work step replay requires a current input journal binding at the sealed
input, with its row digest, and a unique terminal result at the native step of a
tool declared by an attributed planner. A background command can also settle
through one native completion notice later in that seal. The command's launch,
the notice sender, and the completion heading must identify the same task in
the same conversation. Its exit status comes from the provider's result summary
before command output. Missing or ambiguous steps are omitted.

A proved refusal, permission denial or limit response settles the inbox with
an explicit `provider_status` and retains the provider session for the next
input. If the current input receives a recognized ACP stop in the same
session as a previously sealed turn, the host can end the turn even when
the native projection is missing. It records the turn as interrupted, with
no reply or replay of that input. The previous seal anchors the next input,
and a resident keeps its writer for background work and subsequent turns.
A stop request is sent in band as ACP `session/cancel`; a confirmed
cancel settles the turn interrupted and keeps the process, its writer and its
background work. An unconfirmed cancel closes the process, and a host
shutdown or disconnect after dispatch still requires reconciliation.
A missing projection on a session without a prior seal also holds the queue
for reconciliation, since the host has no durable anchor for the next input.

The standalone host retains Antigravity's ACP session while native
background work runs, and closes an idle one by the shared resident policy
([background work](background-work.md#when-a-cli-process-is-closed)). It watches the provider transcript even when a wake
does not emit a live ACP update. On resume, the transcript prefix must match
before historical rows can be excluded. A verified native notice and its
reply become a separate publication. The host checks the sealed reply span
on read and deduplicates by session and native notice position. It keeps
the last known foreground inbox receipt separately from these publications.

An imported conversation must have a proven current legacy Agent and epoch
binding covering the complete native transcript. The migration must settle
or preserve old pending tasks and copy the provider companion state before
allowing the new host to load that conversation.

## Process verification

`services/agent_runner/agent_host/invocation/provider/tests/test_host_turn.py` invokes the configured executable as a
child of the actual Claude Agent SDK. Its local fixture speaks the stdio protocol,
writes the configured workspace's transcript, and records process launches.
It verifies fresh and resumed argument selection, separate child processes,
matching transcript prefixes, restart-safe stable fresh identity, timeout,
cancellation, disconnect, and a live success missing a durable stop. This
fixture has no credentials and sends no network requests. A Preview can install
it with a shebang pointing to the Preview interpreter and pass it as the
configured Claude executable. Provider behavior against a real account requires
its own isolated provider configuration and acceptance run.

## Persistent user questions

When the Node enables its host SDK, the current Agent can call
`meiva.ui.ask` and `meiva.ui.close_question` from its verified Python
execution process. External providers use their shell tool and
`"$MEIVA_PYTHON"` for CodeAct. Antigravity receives the instruction within its
foreground prompt, so the input journal and transcript proof cover the same
bytes. The host authenticates the process and checks inside the write
transaction that it is still registered for the Agent's current generation. The SDK profile may disable
either operation. Use a stable operation key to retry an ask after an
uncertain result.

The host stores the questions locally by Agent and generation. Browser
answers and skips return in one MMH system note in the user role, with a
`Re: question #id` block for each question. The question panel updates on a
live timeline signal and reads the host's committed state. Withdrawn questions
do not enqueue an input.
