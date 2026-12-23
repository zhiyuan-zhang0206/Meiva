# Tool output is capped near 2,000 tokens

## Context

A tool result stays in the context until compaction and is billed again on every
later model call. `exec_output_max_chars` was 30,000 characters, so one long
output could add about 7,500 tokens to each remaining call of the window.

HarnessTax ([arXiv 2612.05657](https://arxiv.org/abs/2612.05657), section 8.3)
capped each Codex tool output at 2,000 tokens, head and tail. Cost per run fell
26% with GPT-5.6 Luna (95% interval 12% to 36%) and 14% with Sol (6% to 21%),
with no statistically detectable change in success rate. The study covers 30
Terminal-Bench tasks and two models, starts from Codex's 10,000-token default and
discards the middle for good, so it supports the direction, not an exact saving
for Meiva.

In native exec logs, outputs long enough to exceed 8,000 characters are rare, yet
capping there removes a noticeable share of the output characters a 30,000 cap lets
through.

## Decision

- `exec_output_max_chars` is 8,000 characters: 4,000 of head and 4,000 of tail,
  with the whole output in a file the result names.
- An overflow file the current context names is never evicted. With a lower cap
  the 20-file ring turns over faster, and a preview whose file is gone has lost
  its middle.
- Project instructions (`AGENTS.md`, `CLAUDE.md`) keep 30,000 characters under
  their own setting, `context_file_max_chars`. They borrowed the exec cap before.

## Alternatives rejected

- **Count tokens.** The tokenizer differs per provider and the cap runs on every
  exec. Characters are exact and cheap; the price is that Chinese text gets more
  tokens through the same cap.
- **Shorten old tool results later.** It rewrites the cached prefix, so the next
  call pays a full cache write.
- **Discard the middle, as the study did.** The file costs nothing in context.

## Consequences

An agent that prints a long file, including a `SKILL.md` over 8,000 characters,
sees both ends and must read the rest in ranges. `execute_code`'s description says
so. `[exec output chars]` still logs the true length of every output, for tuning.
