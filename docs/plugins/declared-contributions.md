# Plugin Declared Contributions

A plugin does not register hooks, state, system prompt sections or context notes: its `agent_runtime.py` exports
`contribute() -> PluginContributions` (`base/packages/plugins/extensions.py`), a pure function returning a
frozen declaration.

- `system_prompt_sections` — `PromptSection(build, rank=DEFAULT_SECTION_RANK)`; `build(slices: AgentSlices, *, catalog: ModelCatalog) -> str`; an empty string contributes nothing. Lower `rank` sits closer to the top; default rank (`100`) places plugin behavior sections after core framework sections and before `# Capabilities` (`200`).
- `context_notes` — `ContextNote(build, on_fork, rank)`; `build(ctx: MeivaContext)` returns a `HumanMessage` or `None` when it has
  nothing to say. Lower `rank` sits closer to the SystemMessage; `on_fork` also grafts the note onto a fork.
- `after_init` / `before_llm` / `before_exec` / `after_exec` — `Hook` instances ([Plugin Graph-Edge Hooks](graph-edge-hooks.md)).
- `state` — `BaseModel` classes whose fields become channels `<plugin>__<field>`; the plugin keeps its own
  `PluginStateHandle(cls, plugin)`.
- `metrics` — `MetricSpec` entries declared by the plugin's `metrics.py` (see below).
- The SDK surface, declared by `plugin.py`: `sdk_namespaces` (`SdkNamespace(name, module, expand)`), `sdk_expansions` (dotted paths promoted into the
  prompt's expanded SDK reference), `sdk_wraps` (`SdkWrap(target, wrapper)`) and `skill_sources`.
- `config`, declared by the plugin's `default_config.py` (the config face): one frozen BaseModel bound from
  `~/.meiva/configs/<plugin>/config.json`, schema drift points at `update_all_disk_images`.
- `flags`, also declared by the pure config face: non-sensitive `<domain>.<field>` Core dependencies.
  Config-face admission and SDK installation validate every key. A service reads a dependency through
  `read_declared_flag(key, contributions.flags, read_field)` using that declaration directly, with the field reader its
  root builds from the environment it holds (`environment_field_reader`); there is no separate flag registry. Unknown or
  sensitive keys and undeclared reads fail.

`base/packages/plugins/loading/registry.py:build_registry()` calls `contribute()` on every enabled plugin's loaded face, in plugin name
order, and returns an `ExtensionRegistry` — plugin name beside its contributions, so attribution is the entry,
not a ContextVar. It is also the load-time gate: a plugin is admitted only if `contribute()` returns a
`PluginContributions`, its state validates (`plugin_state_schema`), and the `meiva-plugin.json` it must ship (a
missing or invalid one refuses it) — the
manifest's `hooks` / `systemPromptSections` keys match what `contribute()` provides in both directions. Otherwise the
plugin is a load failure (reported, left out). Nothing is registered anywhere: a new registry is the whole of a reload.

The agent host builds the registry once, after the full plugin load, and hands that one value to the checkpoint
serde (state classes), `build_graph(checkpointer, extensions)` (hooks, state fields) and each turn's
`MeivaContext.extensions` (default `EMPTY`: the framework's own sections, notes and hooks only). The graph is compiled
once, so a changed plugin set takes effect on the next host start (the plugin directory watchdog); there is no
in-process swap.
`build_system_prompt(extensions, slices, agent_id=...)`, `context_notes(extensions, ctx)` and
`fork_notes(extensions, ctx)` read it. Context-note builders receive the actual turn context,
including its identity and clients; they never read `meiva.context` in the shared host. The attribution catalog (`agent/extensions/catalog.py`) reads each plugin's declaration records and compares them with the `meiva-plugin.json` contribution keys.

System-prompt builders pass their own `ModelCatalog` to every section. Sections never read a host
SDK Installation. External sections using the old one-argument signature must add the required
`catalog` keyword; the builder does not inspect signatures or retry an incompatible call. Plugin
name and declaration order determine section priority, after the framework's SDK detail,
Conversation, Conduct and Capabilities groups.

## The SDK install

`meiva` is a singleton module that agent code reaches by attribute access, so it cannot be passed around as a value; its
surface installation is concentrated in `meiva/sdk_surface/install.py:install(registry, config_images=...)`. The execution bootstrap separately initializes the disposable child's `context`, `state` and `state_update` slots before agent code runs. Per plugin, in
registry (plugin name) order: namespaces, expansions, wraps (a target may be a namespace just added),
skill sources, flags, config. Only explicit declaration refusals (`RegisterNamespaceError`,
`WrapTargetError`, `PluginFlagError`, config `SchemaDriftError` / `InvalidConfigData`) isolate one plugin:
its already-applied pieces are undone newest-first, the refusal is reported, and it is absent from the
returned registry. Rollback must succeed. Unknown programming, I/O or binding errors abort the whole
installation, including earlier admitted plugins, and propagate with their original identity. A config
write conflict escaping its binder (`PluginConfigChangedError`) and duplicate config binding are fatal;
the installer does not retry them. Every undo is attempted; cleanup failure is fatal, or becomes a
standard exception note when a primary failure already exists.

The SDK-usage recorder (`metering`) is installed last so it sits outermost over every wrap layer, and
`uninstall()` takes it off first and undoes every layer newest-first. A second `install` without
`uninstall` is an error; a reload is a new registry and a new install, and nothing triggers one at runtime.
`meiva.ensure_plugins_loaded()` propagates errors escaping the loader in both launched and execution
children. Its existing installation slot distinguishes in-flight work from failure: later calls re-raise
the original error without retrying, and runtime faces are marked loaded only after success. A truly
reentrant Python import defers until the loader module finishes initializing.

## Faces and registries

A declaration lives in the face the consuming process loads: `plugin.py`, `default_config.py` and `agent_runtime.py` for the agent host (the registry above),
`metrics.py` for processes with no agent runtime. Each exports `contribute()` with only its own
field filled. The gateway (per-agent inspector panels) and the Grafana supply (dashboard render, repo and
installed plugins) build a **data registry** with `base/packages/plugins/data_registry.py`: `load_declaration` imports a
face fail-soft, `build_data_registry` validates and admits each plugin whole (query validation, metric names unique
across plugins, `plugin` filled from the entry). The metrics face is gated on the
`metrics` manifest key (`base/packages/plugins/gate.py`). A refused or unloadable face costs only that plugin and
leaves no partial state.

Why: [docs/decisions/extensions/plugins/2026-10-03-plugins-declare-the-framework-registers.md](../../docs/decisions/extensions/plugins/2026-10-03-plugins-declare-the-framework-registers.md).
