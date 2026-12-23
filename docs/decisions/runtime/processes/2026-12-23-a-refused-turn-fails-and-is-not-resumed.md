# A refused turn fails and is not resumed

## Context

A wrong API key ends the Meiva Harness session. A Host that takes this for a stop writes stop notes
and runs the turn again, and the timeline never says why. An Antigravity prompt error that the adapter
reports as a lost input makes the Host offer it again without end. A CLI that dies before it reads its
input is also started without end.

## Decision

1. **The typed event decides.** `TurnFaulted` means the turn failed: the Host records a failed turn
   with its reason and does not run it again. A session that ends under a turn is a stop and gets the
   note of [every stop leaves one note](2026-12-23-every-stop-leaves-one-note.md). No text is matched.
2. **The Meiva Harness writes its text from the classified error.** It names the provider, the HTTP
   status and what to do, and never quotes the provider, whose message can hold part of a key. The
   other harnesses only give a text; key shapes in it are masked before it is stored.
3. **A failure stands in the conversation.** Every failed-turn line is shown, not folded into the
   work of the turn.
4. **An input that no session reads has four tries,** the same count as interrupted work.

## Rejected

- **Retry a refused call later.** Only the user can change a key, a balance or a model.
- **A new note kind or style for these lines.** The failed line exists and says the right thing.

## Consequences

- A transient model error that outlasts the harness's own retries is a failure too, and waits for a
  message instead of a stop note.
