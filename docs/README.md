# Meiva — Documentation Index

Index of Meiva's package and domain documentation. Each package documents its design in an optional `<package>/README.md` (when a single overview suffices) or in standard Markdown files under `<package>/docs/` beside the source code it describes. Cross-domain concept overviews live under top-level `docs/`, chosen design alternatives live in `docs/decisions/`, incident records live in `docs/postmortems/`, and unimplemented plans live in `future/`.

## Architecture

[Design Principles v2](conventions/architecture/design-principles.md) defines the binding rules for designs and design reviews.

## Domains

| Domain | Description |
|---|---|
| [Feature map](feature-map.md) | Product-level map of all 7 surfaces: user capabilities, invariants, source entries, and verification commands |
| [Agent](../meiva_harness/agent/docs/agent.md) | Agent runtime — LangGraph execution graph, state channels, messages, process lifecycle, and infrastructure such as DB / cache / MCP daemon |
| [Meiva](../meiva/docs/meiva.md) | SDK surface — `meiva.*` single namespace: files / shell / agents / task / memory / skills / mcps / web / self / ui / watcher |
| [Moving an Agent](../meiva_meta_harness/agent_host/moving/docs/moving.md) | Moving an Agent and its history to another machine: what moves, the commit point, finishing or cancelling |
| [CLI](../meiva_meta_harness/cli/docs/cli.md) | CLI — user commands for hosts, agents, schedules, MCP, memory and skills |
| [User interfaces](../ui/README.md) | User interfaces — shared Next.js web console (`ui/web`) and cross-platform Tauri native host shell (`ui/app` for macOS and Android) |
| [Built-ins](../meiva_builtins/docs/meiva_builtins.md) | Built-ins — built-in features, skills and MCP integrations |
| [Base Library](../meiva_meta_harness/docs/base/base.md) | Base library — lm provider abstraction, agents-contract wire protocol, migrations, logging, configuration |
| [Background services](../meiva_meta_harness/docs/services/services.md) | Background services — long-running subsystems such as browser MCP wrapper |
| [External model MCP](../meiva_meta_harness/browser_http/external_mcp/README.md) | Streamable HTTP MCP surfaces, OAuth 2.0 + PKCE, and external agent tools |
| [.github](../.github/README.md) | GitHub Actions surface — backend/frontend and shell CI, cluster/app releases, issue + PR templates |
| [Extensions](extensions/extensions.md) | Extensions — MCP servers and skills are the only extension mechanisms; no dynamic plugin engine |
| [Skill System](skills/skills.md) | Skills — pure markdown instruction bundles, lazily loaded by agents on demand |
| [MCP Integrations](mcps/mcps.md) | MCP integration — built-in chrome + external servers from the machine config (e.g., x), invoked via daemon subprocesses |
| [Test Suite](../tests/docs/tests.md) | Test suite — pytest unit and integration tests |
| [Scripts](../scripts/docs/scripts.md) | Operations scripts — lint / build / install / provision / CI / release toolset |
| [meizel/ — Locality Rules](https://github.com/zhiyuan-zhang0206/meizel/blob/main/meizel/docs/meizel.md) | Locality rules — shared lint scope, file and directory budgets, Python language restrictions |

## Maintenance

Keep package documentation accurate in the same PR as the code change. `scripts/content_lint/check_doc_references.py` validates CLI flags and relative Markdown links across tracked documentation. See [conventions/doc-maintenance.md](conventions/doc-maintenance.md).
