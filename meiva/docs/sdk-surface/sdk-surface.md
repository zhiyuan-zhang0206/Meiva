# SDK Surface — meiva.* Tool Overview (Index)

An agent has only one tool—`execute_code(code: str)`—but obtains all capabilities through the `meiva.*` Python namespace. Each submodule corresponds to a separate concept file.

`meiva.help()` reads current module source for constant annotations and attribute
documentation. Reloading a module in place updates this view; unavailable source
is retried on the next discovery instead of being retained as an empty result.

The SDK's pytest parent import boundary is documented in [SDK test package import identity](../test-imports.md).

## Module Index

SDK operations read configuration from the `ConfigAuthority` retained by their
existing SDK surface installation. Web requests, understanding calls, neighbor
defaults and shell capture defaults retain their operation-time reads; changing
that installation's configuration affects subsequent reads, while explicit
arguments take precedence. Missing
required installation inputs fail at first use. A launched script captures
startup's delivered environment once when its first parent import composes the
context and SDK surface installation; neither cold client owner repeats dotenv
delivery, mutates the environment, or opens connections at construction.
Explicit process roots retain their supplied configuration owner and overlays.

Host capabilities (agents, schedules, questions, memory search and born-chain
reads) go through the host SDK socket named by the bound context's environment
(`MEIVA_HOST_SDK_SOCKET`, or `MEIVA_HOST_SCHEDULE_SDK_SOCKET` in a host schedule
process); `attachment_transport.py` resolves the client. A call with no socket
fails before it does anything. Borrowed identity jitter revalidates its lease
before using the agent ID.

The decisions of the surface are strict modules under `meiva/sdk_surface/pure/`: the surface-load plan and the batch `max_concurrent` contract (`plans/`), the installation slot, wrap and carry-over rules (`plans/installation/`), the recorder and call identity of metering (`plans/metering/`), the caller identity and actor rules, the media-registration gate, refusals and file facts (`media/attach/`), and the stub text of a signature (`render/`). `agent_identity.py` reads the process, builds facts and executes the answer; `attachment_transport.py`, `batch.py`, `extensions.py`, `install.py`, `metering.py` and `wraps.py` are `none` shells that run a plan against threads, files or the live `meiva` module.

### Files & Shell
- [meiva.files — File System](../files.md) — File read/write: read / write / edit / delete / glob / append
- [meiva.shell — Shell Operations](../../shell/docs/shell.md) — Shell commands: run() / run_background() (auto-report on completion) + sessions (new / send / capture / kill)

### Agent Interop
- [Harness attach](../../self/harness/docs/harness-attach.md) — external process attachment to an agent identity, bound on the first read that needs one
- [meiva.agents — Agent Interop](../../agents/docs/agents.md) — spawn / send_message / interrupt / get_status / get_last_message / list_agents

### Tools & External
- [MCP Server System](../../mcps/docs/mcps.md) — MCP tool servers (determined by config; built-in chrome + servers from the machine config beyond core)
- [meiva.web — Web Access](../../web/docs/web.md) — Web access: search + fetch (concurrent)
- [meiva.understand — Multimodal Understanding Primitive](../../understand/README.md) — Multimodal understanding primitive: understand(targets) → list[str], each target carrying prompt + text|paths
- [schedules](../../schedules/__init__.py) — Declarative at / cron / every triggers with bounded payloads

### Context

Execution bootstrap binds request identity, machine, clients and the
configuration owner's clock before loading the SDK surface. External attachment
bootstrap supplies its own or borrowed machine, while the installation's
fallback event clients are separate cold clients that live until process exit; detaching
closes only the attachment's clients. Surface loading and runtime faces upgrade
each happen once. Agent-launched bare scripts complete context and SDK surface
composition before the first parent import returns, so framework and built-in feature
from-imports obtain installed interfaces and re-importing retains them. Formal
execution children initialize after request validation, attachments after lease
validation, and hosts keep explicit caller contexts.
- `meiva.context` — framework-internal access, not part of the agent-visible surface (not in `__all_for_meiva__` or `help()`; agents reach cluster data through the Meiva Guide topic `cluster-data`; see the [decision](../../../docs/decisions/agents/sdk/2026-11-12-meiva-context-not-agent-visible.md)). It is the `MeivaContext` this process runs as: `meiva.context.identity` (`agent_id`, `owns_loop`, `actor`). The exec child rebuilds the host's context from the exec request envelope before surface loading and user code; a launched script derives it from `MEIVA_AGENT_ID`. It raises `AttributeError` in the agent host and bare scripts, as `meiva.state` does outside an exec turn. `meiva.context.sql` / `.redis` / `.gateway` are lazy connections released at process exit (`meiva.DB` / `meiva.REDIS` alias them). Free functions such as `meiva.agents.*` read identity and clients from this entry across all threads without a ContextVar. The shared host supplies dependencies explicitly and never binds a current agent to the SDK module. Context and exec-turn state live in `meiva/sdk_surface/process_context.py` (`meiva.context` / `meiva.state` / `meiva.state_update` delegate there across reloads). `meiva/boot.py` builds lazy clients (`process_clients`), launched-script context, and surface load (`ensure_sdk_surface_installed`, `initialize_context`); its boot entry fixes a shared-host purpose before surface or graph work so inherited `MEIVA_AGENT_ID` cannot turn it into a launched child or allow attachment, and context bind/release cannot clear that purpose. An external controller may bind one attachment and restores the prior context on detach. Lifecycle writes with an omitted source require an established actor before HTTP.

### Self & User
- [self](../../self/README.md) — Agent self (**core** meiva.self): AGENT_ID / MACHINE_SPEC / attach / set_label / compact / restart / terminate
- [meiva.ui — User Interface](../ui.md) — User interface: ask / close_question / set_steps
- [meiva.memory — Long-term Memory Pool](../../../meiva_builtins/features/memory/docs/memory-api.md) — Long-term memory pool: semantic search
- [Skill System](../../skills/README.md) — Skill registry: meiva.help(meiva.skills.<name>)

Installation lifetime — the retained clock, event clients and the
atexit owner that `uninstall()` removes — is in [SDK installation lifetime — retained clock, event clients and atexit owner](install-lifetime.md).

The Fleet launched-boot probe uses a fresh interpreter with environment and
cluster configuration pinned before its first `import meiva`. It checks one boot
read, preserved context/installation identity on reload, and that the listed
SQL, Redis, Gateway and event clients plus the sampler remain unstarted. This
is a lazy-resource boundary, not a claim that imports have no side effects.
