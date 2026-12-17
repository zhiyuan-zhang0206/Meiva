# Feature and hook registration

`agent/hooks/__init__.py` is the public face of the graph-edge hook layer: it
re-exports `Hook`, `HookName` and `make_hook_runner` from `_registry`. Features
declare hooks through `FeatureContributions`; nothing is discovered. The five
built-in features are listed in `meiva_builtins/features/registry.py` ([Feature
Contributions](../../../meiva_builtins/features/docs/contributions.md)).

Parent: [Hooks](hooks.md).
