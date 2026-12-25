# meiva:note
# LangGraph definition and node implementations (async).
#
# Submodules split by node (one file per node); leading underscore marks
# package-private, no underscore marks a module promoted to a real public door
# (other packages import it directly — plugin registration points, the exec
# child's protocol, etc.). Three node families are subpackages, one package per
# node (`claim/`, `llm/`, `exec/`) — each re-exports its node from `node.py`, so
# callers do not name the file. External harnesses never run on this graph.
# What the nodes read is in `meiva_harness/input_composer/prompt/` (system prompt and context notes):
#
#   - `claim/node.py`      — claim node: pipeline orchestrator (long await + dispatch by inbound kind)
#   - `claim/_routing.py`  — claim lifecycle routing: ClaimGoto + batch winner resolution
#   - `claim/_dispatch.py` — claim per-kind dispatch: batch state, markers, handlers
#   - `claim/_decide.py`   — claim post-dispatch decision → single Command
#   - `claim/_present.py`  — claim display: the claimed chat inputs the host observes
#   - `claim/_chat_inbound.py` — claim chat inbound: row → HumanMessage assembly
#   - `llm/node.py`        — llm node (stream + cancel = discard partial turn)
#   - `llm/_stream.py`     — llm streaming consumption (stall timeouts, non-stream fallback, cache retry)
#   - `llm/_cancel.py`     — llm streaming-vs-cancel race (partial turn discard)
#   - `llm/goto.py`        — the node names the llm node may route to
#   - `llm_stream/`        — one streaming model request: chunk assembly + final-message validation, stall deadlines, error taxonomy
#   - `prompt/_base_prompt.py` — immutable base system prompt + lazily captured `meiva` SDK overview
#   - `exec/node.py`      — exec node (one disposable subprocess per execute_code call)
#   - `exec/output.py`    — code execution output envelope: format / truncate / overflow-to-file
#   - `exec/_*.py`        — exec subprocess machinery: spawn, process domain, stream, result, alerts
#   - `build.py`         — build_graph: assemble the self-cycling topology
#   - `node_log/`        — node enter/exit lifecycle log + publish timeline snapshot + stall probe
#   - `interrupt/`       — durable interrupt watcher (cancel/terminate/restart) and the model-vs-interrupt race
#   - `prompt/system_prompt.py` — system prompt dynamic assembly (base + plugin contributions)
#   - `prompt/capabilities.py`, `prompt/context_notes.py` — the `# Capabilities` index, standing context notes
#
# This package keeps its `__init__.py` empty so importing a light submodule
# (`exec._subprocess`, `node_log`) never drags the heavy node set into the
# importer. Callers import directly from `build.py`, `claim.node`, `exec.node`,
# and `llm.node`.
# meiva:link meiva_harness/agent/graph/docs/graph.md
