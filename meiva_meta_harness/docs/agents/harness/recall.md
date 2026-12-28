# Standing context and Recall

`agent_host/invocation/composer/` builds the text MMHR puts in front of an Agent's input. All four
harnesses get it from one service, `input_context.py:InputContext`, in this order: standing context,
the handoff after a harness switch, Recall's notes, the Agent's steps in a new window. An adapter only
decides how the text reaches its harness. Reasons:
[one owner](../../../../docs/decisions/agents/context/recall/2026-12-22-mmh-owns-standing-context-and-recall.md),
[Meiva Harness joins it](../../../../docs/decisions/agents/context/recall/2026-12-23-meiva-harness-gets-its-context-from-mmh.md).

## Standing context

`standing.py:window_note` renders one `<system_note>` with a heading per section, in this order: working
rules (`guidelines.py`, one `prompt_*_enabled` switch per section), sharing files, timezone, shared
memory index, Agent id and workspace, workspace files, personal memory index, inherited memory, preloaded skills, project
skills.

The paths of memory and of the workspace go through `base/agents/prompt/profile.py:display_path`. It
writes `~` for the user's home directory, or the full path for a harness whose file tool refuses `~`
(`InputProfile.file_tool_expands_home`; Antigravity).

Its first line spells out Meiva Multi-Harness Runtime (MMHR). A window that follows a compaction gets the same
sections, one sentence that says why, and the request to compare `to_user.md` with the work first.
Recall depends on the input, so each of its notes stays a `<system_note>` of its own. Antigravity has no
system prompt for the SDK guidance and gets it as a note after the standing context.

- **Memory indexes** (`memory_notes.py`): the whole `MEMORY.md` of shared and of personal memory;
  `memory_index_inject_enabled` and `memory_per_agent_inject_enabled` switch them. A personal index
  over `memory_per_agent_index_max_lines` is still sent whole, with a reminder to trim it.
- **Workspace files**: how to keep `to_user.md` and `to_do_better.md`, and what `to_user.md` says now, or
  that it is missing or unreadable. The guidance (`base/agents/prompt/note_text.py`) is also in the
  instructions of the local MCP server, the only text a bridged session gets. A client may cut those at
  2048 characters. [Why](../../../../docs/decisions/agents/context/recall/2026-12-24-workspace-files-belong-to-every-harness.md).
- **[Inherited memory](../../../../meiva_builtins/features/memory/docs/memory-inheritance.md)**: the
  `INHERIT.md` of the Agent's ancestors.
- **Project skills**: those of the workspace's repository. Meiva Harness lists installed skills in its
  own `# Capabilities` index, so a project skill already in that index is left out for it.

`provider/context_window.py:ContextWindow` decides when it is due: on the first input of a fresh
session, and after every compaction. It counts as delivered when the harness accepts the input that
carries it.

After a Host restart the session's own record answers whether the window has it:
`base/lm/system_note.py:has_standing_context` recognizes the first line. A record is never rewritten, so
the headings of earlier versions stay recognized: a session opened before an update is not told
everything again. A note steered into a Codex turn is known by its input key alone
(`is_context_window_key`), so a Host of another version can still check that turn.

### After a compaction

| Harness | Inside the running turn | Why then |
|---|---|---|
| Meiva Harness | at the compaction | the graph waits for it before its next model call |
| Codex | at the compaction | it takes steered input before its next model call |
| Claude Code | at the next tool call | it takes steered input when a tool returns; a note still queued when the turn ends would open a turn of its own |
| Antigravity | never | its compaction is known only from the transcript |

Whatever the turn did not take, the next input carries. A turn the harness began by itself is treated
the same way. Reasons and evidence:
[decision](../../../../docs/decisions/agents/context/recall/2026-12-23-standing-context-inside-the-running-turn.md).

## Recall

| | Skill Recall | Memory Recall |
|---|---|---|
| Module | `skill_recall.py` | `memory_recall.py` |
| Switch | `skill_recall_enabled` (on) | `passive_memory_recall_enabled` (off) |
| Judge | `skill_recall_model` through `decide()` | the Host's two-stage `memory-search` |
| Candidates | installed skills, less the preloaded ones | notes in shared memory |
| Offers | up to `skill_recall_max` skills | up to `memory_recall_inject_max` passages |
| Deadline | `skill_recall_deadline_seconds` | `memory_recall_deadline_seconds` |

**Trigger.** The kinds of the messages in the input decide (`recall.py`). A message from the user, an
answered question or a schedule triggers both. A peer message triggers both too, with
`skill_recall_peer_threshold`, and Skill Recall can be switched off for peers with
`skill_recall_peer_messages`. Notices, such as the one a stop leaves, and background
task results trigger nothing. When messages are batched, one that triggers is enough.

**When a session opens.** Recall for the first input runs while the session starts
(`InputContext.recalling`), from what the Agent's record says it has been offered. If the opened
window turns out to be a new one, that answer is dropped and the input is judged again.

**Peer gate.** Once the Agent has replied in this conversation or been offered a skill, a peer message
is first asked one cheap question: does it request work? A failed gate lets the message through.

**What is judged.** The last six dialogue messages of the timeline, this input included. A notice
batched with a message is left out.

**No repeats.** `recall_record.py:RecallRecords` holds what the current window has been offered. Those
skills are not candidates again. Those notes are excluded from the search, and their passages go to the
reranker so that a redundant note scores low. A skill the Agent opened by itself can still be offered:
MMHR does not see which files an Agent reads.

**Batches.** Skills beyond the model's `max_questions` are asked in concurrent requests. All of them
are measured before the first is sent, and one failure drops the whole result.

**Settings.** All are per Agent and take effect with the next input. The defaults are in
`base/host/env/agent_slices.py`. The two thresholds are both 0.30: an extra suggestion costs one line,
a missed one costs rework. In a replay of past peer messages, 0.30 kept every request for work and
0.70 lost more than a third of them. The peer gate skips a message only when work is at or below
`skill_recall_peer_gate_work_floor` (0.15).

**Failure.** Nothing here can fail an input. Without a key for the model Skill Recall is silently off;
an unknown model, an unreadable credentials file, a provider error or an expired deadline is logged as
`event=skill_recall`. Memory search answers with no hits when it is unavailable.
Any other error is logged with its stack, and the input goes without recall notes.
[Memory Recall](../../../../meiva_builtins/features/memory/docs/memory-recall.md) covers its scores and
thresholds.

Parent: [Agent harness identity](harness.md).
