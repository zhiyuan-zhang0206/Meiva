# Exec Output Capture and Accumulation Cap

## Responsibility

Between the child's pipe and the `ToolMessage` the model reads, the parent owns
one accumulator. This node records how output is drained and bounded
while the code runs; the child lifecycle, timeouts and cleanup are in
[Tool Execution](exec.md), and the final
envelope and previews are [Exec Output — Soft Previews and Hard Limits](output-preview.md)'s.

## Capture

- The child writes stdout/stderr line-buffered onto the pipe (chronological merge); the parent drains the pipe into a `StreamingTextIO` (`_stream.py`), decoding UTF-8 incrementally so a character split between two reads stays whole, and finally returns the unchanged accumulator envelope to the LLM

## Accumulation cap

- **Accumulation cap** (`exec_output_accumulation_max_chars`, default 1,000,000): the accumulator pins its first half and rolls its last half, dropping the middle **as the code runs**, so a runaway `print` loop cannot grow the child until it is OOM-killed. Execution is **not** killed — the output is truncated with an explicit marker and the model self-corrects; the result taxonomy is unchanged

## Entry Points

- `meiva_harness/agent/graph/exec/_stream.py` — `StreamingTextIO` (bounded output accumulator)
- `meiva_harness/agent/graph/exec/_poll.py` — the poll-beat decision to stop on cancel or deadline

Parent: [Tool Execution](exec.md).
