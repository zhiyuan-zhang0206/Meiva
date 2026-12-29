# Tool Execution — Fault-Isolated Code Execution

## What it is

The agent's sole tool—`execute_code(code: str)`—executes Python code in a disposable child process. This is the agent's only way to interact with the outside world. The process boundary provides cancellation and fault isolation; it is not a security sandbox.

## Core Mechanism

### Execution Flow (`node.py`)
- The LLM outputs one or more `execute_code` tool calls; each is executed sequentially in a fresh child with its own ToolMessage and ordinary graph state commit. Pending calls route `exec -> exec` after that commit. Calls come from LangChain's native `AIMessage.tool_calls`, normalized by `tool_calls.py`; each child receives its own `args["code"]`
- **Child lifecycle**: `run_in_subprocess` (`_subprocess.py`) refuses the call before any request file exists when the interpreter's editable-install records are invalid, then spawns one disposable child per exec (`python -I -X utf8 -m meiva_harness.agent.execution.child`, same venv; the child leads its own session and process group) and polls it every 50ms. A stuck native call is hard-killable without touching the agent process, and persistent `meiva.shell.sessions` live outside the child, so they survive domain close. Two hard timeouts apply (per-code `exec_timeout_seconds` cluster default 300s, overridable per agent via `config_overlay`; graph-level `exec_node_timeout_seconds` default 1200s), and every exit path ends in the same group kill, reap, bounded pipe drain and file cleanup: [Exec Child Lifecycle](child-lifecycle.md)
- **Output streaming and accumulation**: the child's merged stdout/stderr is drained into a `StreamingTextIO`, and `exec_output_accumulation_max_chars` (default 1,000,000) bounds a runaway `print` loop by truncating with a marker rather than killing the exec. The parent finally returns the unchanged accumulator envelope to the LLM ([Output Capture](output-streaming.md))
- `exec_child_boot` measures child setup after imports, immediately before user code. Parent timing covers the complete exec lifecycle.
- `meiva.self.attach()` rides the feature-state result envelope. Ordinary exec merges attachments, appends their media HumanMessage after the result and any context notes, and clears drained attach state. The model sees the media on its next step in the same turn. Claim retains a fallback drain for paths that skip this update, including a compaction.

### Execution Environment
- Each execution uses a fresh `fresh_globals` (`__name__="__agent_code__"`)
- `meiva.*` SDK is available, but **not auto-imported**—agent code must explicitly `import meiva`
- `meiva.cwd` is logical feature state, not a process-global `chdir`: The `files`, `shell` and `understand` APIs resolve it explicitly, while bare `open`, `Path.cwd`, imports, and user subprocesses retain the disposable child's stable OS cwd

### Output Handling
- `meiva_harness/agent/graph/exec/output.py:wrap_code_output()` wraps the result (cancelled/timed_out markers) from an `OutputLimits` value (archive directory, `CropLimits`, timeout, inline cap) and the caller's `now`; it reads no configuration, clock or workspace path
- Soft line previews and the two hard caps are separate limits; see [Exec Output — Soft Previews and Hard Limits](output-preview.md). An archive the current context names is never evicted; otherwise soft archives share a byte budget and hard-overflow files keep the latest 20
- Results are dispatched by sum type (`ExecDone|ExecCancelled|ExecTimedOut|ExecLifecycle|ExecCrashed`, strict `_result.py`; a lifecycle outcome is a closed `ExecLifecycleKind`, so the parent never imports the exception classes). `_dispatch.plan_dispatch` decides, as values, the outcome kind, whether the turn halts, the status, the envelope body (a compaction's note; for a crash, the traceback, or, when the child died or failed without one, a note after whatever the code printed that names the failure) and the markers; `node.dispatch_exec_result` wraps, logs and announces that plan. Runtime imports occur under the child entry guard, so boot/config and user-code exceptions become a `crashed` envelope with their traceback; lifecycle exceptions (terminate/restart/compact) take highest priority
- Each exec-result ToolMessage carries `additional_kwargs["sdk_calls"]` — the run's real top-level `meiva.*` call tally, counted by `meiva.sdk_surface.lifecycle.members.call_counting` (`[]` = ran, called none; omitted = unknown, e.g. a boot crash). The timeline's collapsed-code chip renders these counts only — no source-text scan.

### In-memory system-note injection (`_notes.py`)
- AGENTS.md / CLAUDE.md context notes (meiva_code feature) ride the exec's own messages delta, placed after all of the assistant message's tool results; placement and the wire-contract reason: [Exec Note Injection](exec-notes.md)

## Key Dependencies

- [SDK Surface — meiva.* Tool Overview (Index)](../../../../../meiva/docs/sdk-surface/sdk-surface.md) — The agent calls all `meiva.*` tools through `execute_code`
- [Agent Graph (LangGraph Execution Graph)](../../docs/graph.md) — `exec_node_impl` is the second node of the execution graph
- [System Prompt — System Prompt](../../docs/system-prompt/system-prompt.md) — The system prompt specifies output format (text + optional execute_code)

## Entry Points

- `meiva_harness/agent/graph/exec/node.py:exec_node()` — [child process boundary](process.md) and sum dispatch
- `meiva_harness/agent/graph/exec/_stream.py` — `StreamingTextIO` (bounded output accumulator)
- `meiva_harness/agent/graph/exec/_dispatch.py`, `_poll.py`, `_guard.py`, `_result.py` — the strict decision modules: result dispatch plan, poll-beat plan, editable-install refusal text and the result sum type
- `meiva_harness/agent/graph/tool_calls.py` — Per-call normalization preserving every invocation and result
- `meiva_harness/agent/graph/exec/output.py` — Output envelope formatting
- `meiva_harness/agent/graph/exec/_crop.py` — Soft line previews and bounded, reference-protected archives

## Notes

- Process bootstrap ownership: [Execution Child Bootstrap Ownership](bootstrap.md).
- Long-running operations should not go through `execute_code`: one-time long commands use `meiva.shell.run_background` (auto-reports on completion), a `meiva.shell.run` past its foreground wait [moves there by itself](../../../../../meiva/shell/docs/auto-background.md), interactive/long-lived processes use `meiva.shell.sessions` persistent sessions

Related test premise: [Subprocess test assumptions](subprocess-tests.md).
