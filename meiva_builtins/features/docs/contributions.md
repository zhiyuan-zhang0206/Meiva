# Feature Contributions

A built-in feature does not register anything at import time. Its `agent_runtime.py` exports
`contribute() -> FeatureContributions` (`meiva/support/context/extensions/__init__.py`), a pure
function returning a frozen declaration. `meiva_harness/features/registry.py:builtin_registry()`
lists the features by name and returns an `ExtensionRegistry` (feature id beside its
contributions), so attribution is the registry entry, not a ContextVar. There is no discovery,
manifest, enable switch or reload: the graph is compiled once from the static registry.

## What a Feature Declares

- `system_prompt_sections` — `PromptSection(build, rank=DEFAULT_SECTION_RANK)`; `build(slices: AgentSlices, *, catalog: ModelCatalog) -> str`; an empty string contributes nothing. Lower `rank` sits closer to the top; the default rank (`100`) places feature sections after core framework sections and before `# Capabilities` (`200`).
- `compact_reminder_sections` — section builders for the compact reminder.
- `before_turn` — `Hook` instances (see below).
- `state` — `BaseModel` classes whose fields become graph channels `<feature>__<field>`; the feature keeps its own `PluginStateHandle(cls, feature)` (`meiva_harness/agent/state.py`; see [State Handle and the Exec Slot](../../../meiva_harness/agent/docs/plugin-state-handle.md)).

The exec child supplies its project-context reader and skill roots from
`meiva_harness/features/code/surface.py`, which keeps graph imports lazy.

`HarnessRuntime` (`meiva_harness/runtime.py`) hands one `builtin_registry()` to `build_graph(checkpointer,
extensions)` (hooks, state fields) and to each turn's `MeivaContext.extensions` (prompt sections,
compact reminders); the exec child builds its state class from the same function.
`meiva_harness/tests/test_builtin_features.py` runs a real turn and fails when any of these is
disconnected. `EMPTY` is for tests that want the framework's own sections and hooks only. `build_system_prompt(extensions, slices,
agent_id=...)` reads it. System
prompt builders pass their own `ModelCatalog` to every section; sections never read a host SDK
installation. Registry order and declaration order determine section priority, after the
framework's SDK detail, Conversation, Conduct and Capabilities groups.

## Hooks (`meiva_harness/agent/hooks/_registry.py`)

One hook container node, `before_turn`, sits in the LangGraph execution graph before each Meiva Harness
turn. A feature declares an **instance** of a `Hook` ABC subclass (the base class locks the
signature, subclasses fill the body) rather than a bare function:

```python
from meiva_harness.agent.hooks import Hook
from meiva.support.context.extensions import FeatureContributions

class MyHook(Hook):
    async def __call__(self, state, runtime, config, /) -> dict | None:
        return None  # or return a dict for a state update

def contribute() -> FeatureContributions:
    return FeatureContributions(before_turn=(MyHook(),))
```

The signature is inherited and checked by pyright strict. Instances can carry per-hook state in
`__init__`. At `before_turn`, tool-pairing repair runs first, then feature hooks in registry
order, then the remaining framework hooks. Each hook reads the same original state; its delta is
merged in execution order. The merge is **reducer-aware**: keys with reducers (for example
`messages` with `add_messages`) merge both values; only keys without reducers raise
`RuntimeError`, so no write is silently overwritten. Execution detail:
[Hook Execution](../../../meiva_harness/agent/hooks/docs/hook-execution.md).

## State Fields

Among the framework core keys only `messages` may be declared and written by a feature, with the
exact base annotation (`Annotated[list[AnyMessage], add_messages]`). Declaring any other core key
raises at graph build; writing one via `meiva.state_update` raises at turn end. A feature that
wants to surface notes does so through a hook, never by touching core lifecycle
keys.

## Activation Telemetry

The registry records what a feature declared; `meiva/support/context/extensions/activation.py`
records what fired. A hook that returns a non-empty state update and a system-prompt section that renders non-empty text at build time each emit one
`plugin_activation` event keyed by `(feature, surface, identifier)` plus the model in force.
Framework hooks and sections record nothing. Recording is a side channel: failures are swallowed.
The weekly self-evolution collector counts activations per contribution, the removal evidence
[philosophy](../../../docs/conventions/philosophy.md) rule 6 asks for.
