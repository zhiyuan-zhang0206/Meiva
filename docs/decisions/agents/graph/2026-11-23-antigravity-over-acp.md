# Antigravity runs over ACP, with one transport for every input

## Context

The Antigravity adapter first drove the CLI in print mode (`--input-format stream-json`), because `agy` 1.4.2
had no ACP ([external harness adapters, §12](2026-10-19-external-harness.md)). Print mode has no request
ids. A cancel could only be `SIGINT`, which ended the process and its scheduled tasks. An image had to follow
its message through a non-public RPC. A tool that the policy denied still ended the turn as a success.

`agy acp` appeared later. On 1.5.6 it solved these, but a second `session/prompt` during a turn preempted the
first: the first returned `end_turn` with its answer unfinished, and only the second was answered. On 1.5.14
the same second prompt keeps the running tool and both inputs.

## Decision

The adapter speaks ACP only, and requires `agy` 1.5.14 or later. Every input is a `session/prompt`: an idle
conversation's input, and one that joins a running turn. Images are content blocks of the same prompt. Cancel is
`session/cancel`, and the process stays. A denied permission is the tool's own `failed` status.

The non-public local RPC stays for reads only. It never delivers an input.
[The bridge's document](../../../../base/lm/harness/antigravity/docs/antigravity.md) has the current contract.

## Alternatives rejected

- **Stay in print mode.** Each fault above needs its own workaround, and killing the process on interrupt has none.
- **ACP for turns, the local RPC to inject into a running turn.** This was the plan on 1.5.6, where the RPC was the
  only way to add to a turn without preempting it. It means two delivery paths with different rules: an RPC message
  sent to a conversation that has just gone idle opens a turn that ACP does not show, and the next prompt replays it
  and pays for it. The check "is it running" and the write cannot be made one step. 1.5.14 removed the need.
- **Support versions before 1.5.14 as well.** The two behaviours of a second prompt need two delivery models.

## Consequences

- ACP has no durable id for a client's input, so the adapter keeps the binding between an input and its transcript
  row in its own ledger beside the transcript.
- A CLI version that preempts again would lose a steered input's turn. The version check at session start is the
  guard, and it only knows the lower bound.
