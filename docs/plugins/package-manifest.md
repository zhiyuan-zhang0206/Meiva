# Package Manifest (spec v2)

## What It Declares
Every plugin (a directory with a `plugin.py`) ships an `meiva-plugin.json` at its root, and
`load_manifest` refuses one without it; bare skill and MCP packages may ship one
(`load_optional_manifest`). It declares identity
(name/version/`engines.meiva` range, optional `requires_commit` pin), dependencies (`plugins` /
`pythonPackages` / `hostCapabilities`), contribution surfaces, and lifecycle
shape. Install paths validate it via `base/packages/plugins/manifest.py` (host-axis
checks: the derived host version must satisfy `engines.meiva`, and the checkout
must contain `requires_commit` — [host-versioning.md](../../docs/conventions/engineering/host-versioning.md)); runtime
loading, lifecycle states, and context gates land post-open-source. Full
contract: [docs/conventions/extensions/plugin-spec-v2.md](../../docs/conventions/extensions/plugin-spec-v2.md).

## Console Status Contributions (`contributions.ui`)
`base/packages/plugins/surface/ui_contributions.py` validates plugin status-card
declarations (`stats` and `statsFace`). Each card declares identity and label
only; runtime values live in `plugin_stats`.

Like `skills`/`commands` there is no `register_*` call behind the key, so
`agent/extensions/catalog.py:DECLARATION_ONLY_KEYS` carries it and the
declared-vs-registered diff has no registered side to compare against. The
console reads the declarations itself, through
`GET /api/ui/contributions` (`gateway/extensions/ui_contributions.py`), which
merges the ENABLED plugins' status-card declarations and attributes every entry
to the plugin that declared it.
