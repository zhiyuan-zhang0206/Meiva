# Recovering fenced Codex turns after context compaction

A scheduled turn performed a vault write and then fenced its inbox because the
Owner evidence reader rejected Codex's context replacement row. The native
record retained the original input and terminal event. Replaying the input
would repeat work whose effects had already landed.

A context replacement is an opaque snapshot. Its copied messages cannot
establish what happened in the current turn. Input attribution and completion
continue to come from the native events, and a later turn's attributed start
still defines the successor cut.

Recovery belongs to the current Owner because completing a turn also releases
its inbox fence and may publish a reply. Operators can preview the native
proof through the loopback Owner API before allowing those effects. The
gateway and peer routes do not carry this custody operation.
