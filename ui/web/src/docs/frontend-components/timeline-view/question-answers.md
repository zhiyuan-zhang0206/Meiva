# Answers to questions

The Agent reads the user's answers as a system note (`note_type="question_answer"`). In the
conversation they are the user's own words, so `isFromUser` (`model/runs.ts`) treats them as a user
message: a right-aligned bubble between Work Blocks with the same time and Copy band, quoted as the
user, and part of what a reader has seen. An answer given while the Agent works stands below the
running work until the turn reads it, then at the point where it was read, and divides the work
there as a steering message does.

## What the card shows

One submission is one card, with a thin neutral line between questions. Each question shows its
number and title in the muted color, then the labels the user chose, and their note or text in full.
An answer with only a note shows the note alone. A skipped question reads `Skipped`.

`Options (n)` opens the full list with the descriptions and a check at the chosen ones. It is there
only when the card leaves something out: an option that was not chosen, or a description.

## Where the content comes from

The note's payload is the one record of an answer, stored and new alike. `answer_block` in
[answer_text.py](../../../../../../base/api_contracts/harness/answer_text.py) writes it and
`model/question-answer.ts` reads it back. Both sides check the same
[cases](../../../../../../base/api_contracts/tests/fixtures/question_answer_cases.json), so a change
of the form fails a test. The label of an option ends at its first ` — `.

The reader never guesses. A text in another form, or options whose numbers do not run 1, 2, 3 because
a description holds a numbered list, shows whole as Markdown in the same bubble.

## Relationship to Other Nodes

- [Card chrome](card-chrome.md) — the bubble, its time and Copy.
- [Markdown surfaces](../markdown-surfaces.md) — links in titles, options and notes open in Workbench.
- [Questions](../../frontend-state/shared-context/questions.md) — the form the answers come from.
