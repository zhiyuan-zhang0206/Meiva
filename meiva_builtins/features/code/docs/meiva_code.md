# meiva_code — Coding Convention

## What it is

`meiva_code` is Meiva's built-in coding convention feature. It contributes two system-prompt sections (`coding_tools_section`, and `engineering_workflow_section` when `system_prompt_extra` names `meiva_code_workflow`), the `MeivaCodeState` graph state, and the project-context reader that surfaces `AGENTS.md` / `CLAUDE.md` during `meiva.files.read`. It declares no hook.

## What it declares

### Context file auto-injection (in-memory, inside the exec turn)

- `surface.py:_read_project_context` runs inside `meiva.files.read` in an exec child: it walks from the resolved path up to the git root or `$HOME` (whichever is farther) and collects `AGENTS.md` / `CLAUDE.md` along the way
- Each context file becomes a CONTEXT **system note** in the exec's messages delta via the declared base `messages` channel (`update_state`) — **no side-channel file**
- The `exec` node (`meiva_harness/agent/graph/exec/node.py`) merges that delta **after** the exec-result ToolMessage: the Anthropic-compat wire contract requires an AIMessage's `tool_use` to be immediately followed by its `tool_result` (DeepSeek anthropic endpoint 400s on interleaved text), and the dangling-tool_use repair hook would otherwise synthesize a fake `[interrupted]` result every turn
- Oversized context files (over the agent's `context_file_max_chars`, 30,000 characters, read once per `meiva.files.read` through `meiva.sdk_surface.context.settings.agent_setting`) are injected truncated head+tail with the full text archived to the workspace `.exec_output/` — the same overflow logic as exec output (`truncate_both_ends`); the archive path is reported in the note
- Deduplication: `injected_paths` + `injected_hashes` (content hash, prevents same content different path from being re-injected); after compact, reset lazily by `compact.version` (built-in `CompactState` sub-state) to resurface
- A direct read of `AGENTS.md` returns the content itself, so the file is only marked, not injected again
- Host-side cwd and project-skills note delivery: [Meiva Code runtime state and notes](runtime-notes.md).

### State declaration

`contribute()` declares `state=(MeivaCodeState,)`. The class lives in `_state.py`; the SDK surface (`surface.py`) reads and writes it through `read_state()` / `update_state(delta)` in `_state_access.py`.

- `MeivaCodeState` declares the base `messages` channel (exact `BaseAgentState` annotation — the delivery channel for context notes) and the injection dedup state (`injected_paths` / `injected_hashes` / `last_seen_compact`)
- The exec child writes these keys and the graph validates them, so both build their state class from the same `builtin_registry()`. A graph without them fails the session on the first read below an `AGENTS.md`
- `cwd` is a framework channel, read and written via `meiva.cwd.get() / set()`. It is purely logical LangGraph state: `set()` never mutates the parent or disposable child's OS cwd
- SDK operations (`meiva.files.read/edit/write/append/delete/glob`, `meiva.shell.run`, `meiva.understand`) resolve relative paths using cwd (for `meiva.understand` each target's paths use the same resolution)

### Logical cwd

- `meiva.cwd.get()` → returns the current logical working directory
- `meiva.cwd.set(path)` → changes the logical working directory (relative path resolved against the current logical value, `~/...` expanded). The `files`, `shell` and `understand` APIs read it explicitly; bare `open`, `Path.cwd`, imports, and user subprocesses retain their Python process cwd.
- Cwd initialization and repair: [Meiva Code runtime state and notes](runtime-notes.md).

## Key dependencies

- [System Prompt — System Prompt](../../../../meiva_harness/agent/graph/docs/system-prompt/system-prompt.md) — system prompt construction
- [Agent Hooks](../../../../meiva_harness/agent/hooks/docs/hooks.md) — hook system
- [Tool Execution — Fault-Isolated Code Execution](../../../../meiva_harness/agent/graph/exec/docs/exec.md) — fault-isolated code execution

## Configuration

- Project-local skills: discovered when `meiva.cwd.set` at git root's `.claude/skills` (Claude Code compatible), `.agents/skills` (open Agent Skills standard) and `.meiva/skills` (Meiva repo local — last, so it takes priority) (`base/packages/skills/indexing/project_roots.py:project_skill_roots`)

## Notes

- This feature is crucial for coding agents — removing it means the agent is not told about AGENTS.md or the worktree/PR workflow, and that reads surface no project context
- The framework owns cwd initialization and repair (`meiva_harness/agent/graph/hooks/cwd.py`); thereafter the agent can change its saved logical cwd through `meiva.cwd.set`
