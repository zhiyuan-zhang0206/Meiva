# Workspace files and working rules belong to every harness

## Context

[The Meta-Harness (MMH) owns standing context and Recall](2026-12-22-mmh-owns-standing-context-and-recall.md)
left the sections "Before you act", "Efficient long-running operation" and "Workspace" with Meiva Harness,
as guidance about its own tools. Most of what they say is not about tools. So Claude Code, Codex and
Antigravity were shown the content of `to_user.md` without its name and without being asked to keep it,
and nothing when it was missing. The request to record a lesson in `to_do_better.md` came only with the
reminder Meiva Harness gives before a compaction.

Replies were too long. Of 194 messages shown after a wake that was not the human's, 46% deserved to be
shown but were too long, and 12% should have stayed hidden. The rule on length was off by default, and
the one on when to show a message was itself long.

## Decision

**A rule stays with a harness only when it names something no other harness has.** Every sentence of the
three sections was sorted that way. MMH now says how to keep the two files, when to go on and when to end
a turn, to look for an existing owner, to hand independent work to other Agents, and to use scripts for
mechanical checks. Meiva Harness keeps its capability index, its commands for long work, its relative
paths and its history dump.

**One text for the two files**, `base/agents/prompt/note_text.py:workspace_files_text`. The standing
context carries it with the present content of `to_user.md`. The MCP server of a bridged session carries
it alone, so it is kept short enough for a client that cuts server instructions.

**After a compaction the first request is to compare `to_user.md` with the work.** That is when the Agent
has just lost the detail and the document is most likely behind.

**A displayed message is written for someone who reads only its opening lines**: what came out, what it
means for them and what they have to do. The rule on length is on by default. It says what goes in
`to_user.md` or in a linked file instead, and that a doubt which would change the reader's conclusion stays.

**After a wake that was not the human's, three cases are shown**: something they asked for is finished or
what keeps them waiting is found, something they rely on failed or changed, and an urgent risk or a step
only they can take. The rule names what is not a result.

**A finished result is told as soon as it stands on its own**, also when a peer did the work. The first text
said "when all of it is finished". Agents then kept a result a worker had handed in until the other workers
were done, and the user had to ask for it.

## Alternatives rejected

- **Leave the delegation steps with Meiva Harness**, because an external CLI has rules for its own
  sub-agents. Leads on external harnesses then did the work themselves, one piece after the other.
- **A second, shorter text for bridged sessions.** Two texts drift apart, as the old ones did.
- **Create an empty `to_do_better.md` for every Agent**, as Meiva Harness did. The first lesson creates
  the file, and an empty one says nothing.
- **Show the content of `to_do_better.md` as well.** It grows without a limit. The text asks the Agent to
  read it before similar work.
- **More conditions in the rule on visible messages.** The old rule had them and did not hold.
- **"When unsure, hide" and "only a final result".** In a replay of real wakes they also hid the cause of a
  failure the user was waiting for.
- **A fixed limit of five sentences, without headings or tables.** It gave the shortest replies in the
  replay. The project owner did not want a fixed limit.
- **Drop the paragraph on evidence and confidence that only Gemini gets**, to make its messages shorter. In
  the replay below it did not shorten them once finished results were told at once.
- **Only the change to when a result is told.** The two extra messages made the shown text 35% longer.

## Evidence

The first text cut how often an Agent on Antigravity spoke after a wake that was not the human's, but its
messages did not get shorter. Both changes were then replayed on 16 real wakes with the full standing
context, 10 that deserve a message and 6 that do not. The model wrote only the closing message.

| Antigravity | Shown of 10 | Wrongly shown of 6 | Characters shown |
|---|---|---|---|
| First text | 7 | 0 | 13,088 |
| Finished results at once, two runs | 9, 9 | 0, 0 | 17,658, 18,145 |
| That and the new rule on length | 9 | 0 | 10,889 |

Claude Code and Codex, with three wakes of each kind, went from 2 to 3 of 3 shown, with none wrongly shown
and fewer characters in total for the messages both texts showed. Meiva Harness was not replayed. The samples
are small, the final text ran once per wake, and every message on Antigravity still had more than 450
characters.

## Consequences

- Every window of an external harness is longer by the two sections, less what the shorter reply rules save.
- A bridged session gets the text once, when it connects, and no request after a compaction. The Host
  does not write into its context.
- An Agent without `workspace_in_system_prompt` is told of neither file.

Partly superseded by: [Show what changes the user's expectation](../../../engineering/notifications/2027-01-02-show-what-changes-the-users-expectation.md)
