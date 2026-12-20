from ._registry import Hook, HookName, call_graph_hook, make_hook_runner, merge_result

# meiva:note
# The built-in features have two layers: SDK wraps modify the behavior of the meiva namespace (declared as SdkWrap, applied through meiva/sdk_surface), and graph-edge hooks intervene in the agent execution pipeline (declared through FeatureContributions, run by the hook container nodes).
# meiva:link meiva_harness/agent/hooks/docs/plugin-registration.md

__all__ = [
    "Hook",
    "HookName",
    "call_graph_hook",
    "make_hook_runner",
    "merge_result",
]
