# Exec output previews

`wrap_code_output` preserves the output envelope and timeout/cancel markers. It returns the text plus the offset where the body begins. The header is `Code execution output after running for <elapsed> [<stop marker>] [<timestamp>]:` — elapsed wall-clock (`1min 53s`) is always present, also for cancelled and timed-out runs (the time before the stop) and with `message_timestamps` off; the stop marker is `[cancelled by <reason>]` (user or system) or `[timeout after Ns]`. The run is also recorded on the message as `meiva_exec_status`, `meiva_exec_started_at`, `meiva_exec_ms` and `meiva_exec_body_start`; no code parses the header.
Before its hard character limit, `_crop.py` can replace long multiline
output with its first and last lines plus a real recovery path. It does not
change tool execution, automatically rerun code, or call a model.

## Configuration

The node supplies explicit accumulation and inline budgets, timeout, `CropLimits`,
the archive directory (together an `OutputLimits` value), the archive instant
`now` (already in the configured timezone) and an optional rendered timestamp. Formatter and
stream components never read global settings. Both subprocess ownership paths
receive the same accumulation budget. The fields
are the `sandbox` settings of the agent slices (`base/host/env/agent_slices.py`).

## Recoverability and space

Full soft-cropped output is written before returning the preview, atomically
(a complete owner-only file or none, through `base/host/atomic_io`), under a filename
that is the first 128 bits of the SHA-256 of the output, in the agent workspace:
`.exec_output/crop_<digest>.txt`. The same output archived again is the same file,
rewritten in place and counted once against the byte budget. The agent can read or
grep that exact path. These files are independent of the
hard-overflow `exec_*.txt` files, so repeated hard overflows cannot remove a soft archive.

The Meiva Harness exec node passes its current messages explicitly to the formatter;
the parent does not read the exec child's `meiva.state` slot. Archives referenced
by those messages (including reasoning and structured `execute_code` arguments), or by the
new output itself, are protected. Only unreferenced
soft archives are evicted, oldest first, to fit the byte budget. After compaction
drops a reference, that file is eligible for eviction; a summary that keeps its
path continues to protect it. This is a per-agent current-context guarantee,
not permanent retention of every historical or cross-agent reference.

If protected files plus the new output do not fit, soft cropping is skipped.
Storage failures likewise leave the output inline, subject to the hard limits,
and emit a diagnostic; no preview claims an archive that failed to write.
The 16 MiB budget is not an allocation, and the writer does not grow an unlimited
ring. Only serial Meiva Harness exec formatting writes this soft archive namespace.

## Hard limits

`exec_output_max_chars` is 8,000 characters, about 2,000 tokens of English text
or code (more for Chinese). On hard overflow, `truncate_both_ends` keeps
`max_chars // 2` characters at each end, archives the text into
`.exec_output/exec_*.txt` and names that path in the result. The result is capped
once, when it is created; an earlier tool result is never shortened later, so the
cached prompt prefix stays intact. If the archive cannot be written (a full or
unwritable disk), the result still carries both ends and says the middle is lost: the
code has already run, and an error out of the exec node would end the session. Why 8,000:
[Tool output is capped near 2,000 tokens](../../../../../docs/decisions/agents/context/2026-12-22-tool-output-cap.md).

The exec node keeps the latest 20 `exec_*.txt` files and every older one the
current context still names, by the same reference scan as soft archives. A
compaction that drops the reference makes the file evictable.

The meiva_code feature injects oversized `AGENTS.md` / `CLAUDE.md` files with the
same head, tail and archive shape, under its own `context_file_max_chars`
(30,000): they are instructions the agent must follow, injected once per
compaction, not tool output.

`exec_output_accumulation_max_chars` remains 1,000,000 characters and must be at
least the inline limit. While code runs, the accumulator keeps its first and
last halves and drops the middle. A `StreamCap` carries the true produced length
to the envelope, which names only a **surviving output** archive and states the
dropped middle is unrecoverable. Soft previews are disabled for such results;
they never call an already incomplete archive the full output.

## Test scenarios

Output tests build their `OutputLimits` value over a `tmp_path` archive directory
and pass a fixed `now`, so archive names are deterministic; they patch nothing. The
hard-ring case writes more than the production 20-file capacity and checks that
exact limit. Crop cases `replace` the fixture's limits. The storage-failure case
puts a regular file where the archive directory belongs, a fault the disk produces,
and asserts that the output (for a hard overflow, both its ends) survives without a
false recovery path.

## Dependencies

- [Tool Execution — Fault-Isolated Code Execution](exec.md) — Meiva Harness exec lifecycle and result dispatch
- `base/host/env/agent_slices.py` — owning sandbox defaults and per-agent pins
- `meiva_harness/agent/graph/exec/tests/test_exec_output_crop.py` — previews, real file recovery and bounded retention
