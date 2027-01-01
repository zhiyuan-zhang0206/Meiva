"""LLM provider factory — picks LangChain's chat model by model name prefix.

For test / multi-instance / debug scenarios, a custom factory can be
injected via `MEIVA_LLM_OVERRIDE=mod:factory` env;
if the env is not set, the original path is used.


Current provider matrix:

| prefix       | provider  | LangChain pkg              | API key env         | base_url                          |
|--------------|-----------|----------------------------|---------------------|-----------------------------------|
| `claude-*`   | Anthropic | `langchain-anthropic`      | `ANTHROPIC_API_KEY` | (default)                         |
| `deepseek-*` | DeepSeek  | `langchain-anthropic`      | `DEEPSEEK_API_KEY`  | `https://api.deepseek.com/anthropic` |
| `gemini-*`   | Google    | `langchain-google-genai`   | `GEMINI_API_KEY`    | (default)                         |
| `gpt-*`      | OpenAI    | `langchain-openai`         | `OPENAI_API_KEY`    | (default)                         |
| `grok-*`     | Grok      | `langchain-openai`         | `XAI_API_KEY`       | `https://api.grok.com/v1`         |
| `mimo-*`     | Xiaomi    | `ReasoningContentChatModel`| `MIMO_API_KEY`      | `https://api.xiaomimimo.com/v1`   |
| `kimi-*`     | Moonshot  | `langchain-moonshot`        | `MOONSHOT_API_KEY`  | (default)                         |
| `glm-*`      | Zhipu     | `ReasoningContentChatModel`| `GLM_API_KEY`       | `https://open.bigmodel.cn/api/paas/v4` |
| `qwen*`      | Alibaba   | `ReasoningContentChatModel`| `DASHSCOPE_API_KEY` | provider constant `DASHSCOPE_BASE_URL` |

kimi uses `ChatMoonshot` (`langchain-moonshot`) and captures reasoning in
`additional_kwargs["reasoning_content"]` (not canonical content blocks) — the
stream observer (`StreamObserver`) and timeline (`meiva_harness/history/timeline.py`)
handle that style. Its binding lives in `meiva_harness/lm/providers/moonshot`.

glm / mimo / qwen use `ReasoningContentChatModel` (`meiva_harness/lm/compat/openai_reasoning.py`), a
ChatOpenAI subclass folding `reasoning_content` deltas into canonical
`{"type":"thinking", ...}` blocks — none has a suitable community package
(`langchain-zhipuai` unmaintained; `langchain_zhipu` needs `langchain<0.3.0`;
MiMo has none at all; Alibaba ships a `dashscope` SDK that is not a LangChain
client and its own docs drive the OpenAI-compatible endpoint with the OpenAI SDK).
Their bindings live in the corresponding `meiva_harness/lm/providers/<vendor>/` packages.

**deepseek-* goes through ChatAnthropic, not langchain-deepseek**:
langchain-deepseek 1.0.1 on the thinking + tool calls + streaming path
intermittently produces broken AIMessage (all metadata empty), and the next
turn 400s with "reasoning_content must be passed back" killing the process.
Upstream issue #34166 is still OPEN, three fix
PRs closed without merging. DeepSeek's
anthropic-compatible endpoint (`https://api.deepseek.com/anthropic`) speaks
the Anthropic Messages protocol instead (thinking in `content[type=thinking]`
blocks with signature, echoed transparently) — ChatAnthropic handles it out
of the box, bypassing the broken reasoning_content roundtrip entirely.

Adding a provider means adding a `meiva_harness/lm/providers/<vendor>/provider.py` and listing it in
`meiva_harness/lm/providers/registry.py` (`meiva_harness/docs/lm/model-providers.md`; contract in
`meiva_harness/lm/provider_api.py`).

**`max_tokens` + reasoning effort dispatching** — per-model facts (output caps,
effort vocabularies) live in `base/api_contracts/harness/model/model_catalog.py` (`ModelSpec`, held by the catalog); the
per-model effort validation lives in the companion module `base/api_contracts/harness/model/reasoning_effort.py`
(its docstring has the detail). In short: the two anthropic-protocol branches
pin max_tokens explicitly to the model's documented output cap
(`ModelSpec.max_output_tokens`) and fail fast on unregistered models —
langchain-anthropic's bundled profile table falls back to a legacy 4096 default
for unknown ids. max_tokens is the server-side
output cap, not a budget — setting to cap does not increase generation. The
OpenAI-style branches leave it unset (those APIs default to the model's own
cap). The reasoning effort (the `reasoning_effort` setting through `resolve_setting`:
the agent's or the cluster's explicit value, else the model's registry default, else the
provider default) is validated against the selected model's declared options.
`validate_effort` preserves supported values and rejects unsupported or unknown
strings at build time; it never substitutes another graded effort.

Usage: every provider's class mixes in `BilledChat`, which keeps the checked reading of a call's usage
on the reply (`usage_of`); a streamed reply gets it with one last chunk. LangChain's `usage_metadata`
stays empty.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Protocol
from uuid import UUID

if TYPE_CHECKING:
    # Annotation-only at module scope (`_LLMFactory`, `build_chat_model`);
    # the runtime isinstance check in `resolve_override` imports it at the
    # call site. Keeps the chat-model stack off the provider-registration path
    # (exec-child boot; `_TYPE_CHECKING_ALLOWED`).
    from langchain_core.language_models.chat_models import BaseChatModel
from loguru import logger

from base.api_contracts.harness.model.model_catalog import (
    attach_modalities_for_model as attach_modalities_for_model,  # re-exported resolution
)
from base.api_contracts.harness.model.model_catalog import (
    media_types_for_model as media_types_for_model,  # re-exported resolution
)
from base.api_contracts.harness.model.model_catalog import (
    resolve_available_model,
    resolve_setting,
)

# Per-model facts and the media-capability resolution live in
# base/api_contracts/harness/model/model_catalog.py and are re-imported here so factory stays the
# catalog import surface for callers and tests.
from base.host.env.agent_slices import ModelOverrides, PromptCacheTtl
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm import provider_api
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.provider_api import ThinkingConfig


class _LLMFactory(Protocol):
    """Contract for the callable that `MEIVA_LLM_OVERRIDE=mod:factory` points to.

    Newly written fake factories should conform to this signature: take
    model name and explicit agent id (None outside an agent), return a
    BaseChatModel subclass. `resolve_override` runs
    isinstance(BaseChatModel) validation at the end; bad factories blow up
    at build time rather than crashing deep in the graph.
    """

    def __call__(self, model: str, *, agent_id: UUID | None) -> BaseChatModel: ...


def provider_key_of_model(model: str, *, catalog: ModelCatalog) -> str | None:
    """Provider key for a model name, or None for an unregistered prefix.

    Each registered provider's explicit provider key or stripped dispatch
    prefix. None means the model id matches no registered provider.
    """
    return catalog.provider_key_of(model)


# meiva:note
# This process's provider keys: the composition-root door.
#
# A root (the gateway, an agent host, a daemon, the SDK installation) calls it where it hands
# keys to a model build or a launch check; everything below takes the `ProviderKeys` value. The
# launcher delivers the keys in the process environment; no home `.env` is read.
def process_provider_keys(catalog: ModelCatalog, *, environ: Mapping[str, str]) -> ProviderKeys:
    return ProviderKeys.read(catalog.key_envs, environ=environ)


# meiva:note
# Provider dispatch prefix/key → (display name, key env var).
#
# Names the key a provider failure message points at.
def provider_key_map(*, catalog: ModelCatalog) -> dict[str, tuple[str, str]]:
    return {
        binding.provider_key or prefix: (binding.display_name, binding.key_env)
        for prefix, binding in catalog.bindings.items()
    }


def _reject_decision_model(model: str, *, catalog: ModelCatalog) -> None:
    """A decision model answers typed questions; it is not a chat model on any path."""
    if model in catalog.decisions.models:
        raise ValueError(
            f"{model!r} is a decision model, not a chat model — it cannot be used as an agent "
            "or chat model; call base.lm.decision.call.decide() instead"
        )


def resolve_override(override: str, model: str, *, agent_id: UUID | None = None) -> BaseChatModel:
    """Parse `MEIVA_LLM_OVERRIDE=mod:factory` env; report failure errors in four
    classes hierarchically ("format / module not found / factory not found /
    return type wrong"), so the user can pinpoint."""
    module_path, sep, factory_name = override.partition(":")
    if not sep or not module_path or not factory_name.isidentifier():
        raise ValueError(
            f"MEIVA_LLM_OVERRIDE={override!r}: requires 'module.path:factory_name' form "
            f"(factory_name must be a valid Python identifier)"
        )
    try:
        module = importlib.import_module(module_path)
    except ImportError as e:
        raise ImportError(
            f"MEIVA_LLM_OVERRIDE={override!r}: cannot find module {module_path!r} ({e})"
        ) from e
    factory: _LLMFactory | None = getattr(module, factory_name, None)
    if factory is None:
        raise AttributeError(
            f"MEIVA_LLM_OVERRIDE={override!r}: module {module_path!r} has no attribute {factory_name!r}"
        )
    from langchain_core.language_models.chat_models import BaseChatModel

    result = factory(model, agent_id=agent_id)
    if not isinstance(result, BaseChatModel):
        raise TypeError(
            f"MEIVA_LLM_OVERRIDE={override!r}: factory returned {type(result).__name__!r}, "
            f"not a BaseChatModel subclass"
        )
    return result


# meiva:note
# Exactly one layer owns a call's llm_usage row. Every build is metered by default, so a
# model built and called directly cannot spend money invisibly; a caller that emits its own
# row (the turn loop, compaction, the shared request helpers, the labeler, reply suggestions)
# builds with meter=False or strips an injected build with unmeter(), and the meter's
# message stamp stops a second row for the same response.
# meiva:link meiva_harness/lm/usage/README.md
def _metered(
    client: BaseChatModel, *, meter: bool, model: str, catalog: ModelCatalog
) -> BaseChatModel:
    if not meter:
        return client
    from meiva_harness.lm.usage.metering import install_usage_meter

    return install_usage_meter(client, model_name=model, catalog=catalog)


# meiva:note
# Pick the provider by model name prefix and return the corresponding ChatModel.
#
# The returned ChatModel does not have tools bound — the caller binds them
# at use site via `llm.bind_tools([execute_code])`. This way paths that
# don't need tools (compaction etc.) can use the same ChatModel instance.
#
# Dispatches to a registered provider binding (each documents its own
# key / thinking / reasoning-effort wiring). The
# cross-provider resolution shared by every branch happens here:
# `MEIVA_LLM_OVERRIDE`, the streaming default, and the reasoning-effort knob
# (`resolved_effort` — explicit env/.env/overlay value wins, else the model's
# registry default, else the provider default).
#
# Args:
#     model: e.g. `claude-sonnet-5` / `deepseek-flash`.
#     agent_id: explicit owner for an override factory. None for non-agent
#         callers; real provider construction does not use this metadata.
#     thinking: cross-provider thinking switch (Anthropic Messages API
#         shape). `{"type": "disabled"}` turns reasoning off where the
#         provider supports it (short-text paths like label generation —
#         thinking is slow/expensive and turns content into list-of-blocks);
#         it also skips reasoning-effort injection where both would conflict
#         (deepseek 400) or contradict intent (claude / glm / gemini /
#         mimo / qwen). kimi-k3 / kimi-k3.1-pro* cannot disable reasoning — logged
#         and ignored. `{"type": "enabled", "budget_tokens": N}` is manual
#         extended thinking — see the claude helper for the per-model rules.
#         None = provider default.
#     reasoning_effort: overrides the resolved effort for this call. Graded
#         values must be exact members of the model's `effort_levels`.
#         Provider-specific thinking switches retain their native on/off
#         conversion; unsupported grades never change to another grade.
#     streaming: whether to enable LLM streaming. None (default) resolves
#         from the model's registry entry (`ModelSpec.streaming` — True for
#         every spawnable model). Explicit True/False overrides the model
#         default; this is a construction-time default, not a retry policy
#         (`_consume_llm`'s fatal-provider-error fallback stays active
#         regardless).
#
#     timeout: per-request wall-clock ceiling passed to the provider
#         client (request_timeout on anthropic-protocol providers,
#         timeout elsewhere). None = the provider SDK's own default. The
#         agent's streaming path deliberately leaves it None (its own
#         TTFT / inter-chunk timeouts govern); the non-streaming SDK
#         paths (meiva.understand / meiva.web.fetch answer) pass
#         settings.lm.llm_invoke_timeout_seconds so a wedged provider
#         surfaces in tens of seconds instead of the SDK default (~600s).
#
#     media_resolution: media-path only (meiva.understand) — the Gemini
#         low/medium/high resolution setting, mapped onto Google's
#         MediaResolution enum by the gemini branch; ignored by other
#         providers. None = the SDK default.
#     media_thinking_level: media-path only (meiva.understand) — the Gemini
#         thinking_level vocabulary carried explicitly (the media path maps
#         `effort` itself, including the `max` → configured-knob special
#         case) instead of the resolved cross-provider effort; also keeps
#         include_thoughts at the SDK default, matching the media path's
#         historic wire shape. Ignored by other providers.
#     base_url: media-path only (meiva.understand) — endpoint override for
#         the gemini branch (e.g. a self-hosted relay / provider mirror);
#         None = the SDK default official endpoint. Ignored by other
#         providers.
#     overrides: the agent's explicit tuning values (its slices' `overrides`): the
#         reasoning effort and the thinking budget the model is built with.
#     keys: the process's provider API keys; the binding takes its own from them.
#
# Raises:
#     ValueError: model prefix did not match — prompts to add a branch.
#     MissingProviderKeyError (a RuntimeError): a provider path needs its API key env; if
#         missing, blows up immediately rather than reaching a server 401.
def build_chat_model(
    model: str,
    *,
    agent_id: UUID | None = None,
    thinking: ThinkingConfig | None = None,
    reasoning_effort: str | None = None,
    streaming: bool | None = None,
    timeout: float | None = None,
    media_resolution: str | None = None,
    media_thinking_level: str | None = None,
    base_url: str | None = None,
    overrides: ModelOverrides,
    meter: bool = True,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
) -> BaseChatModel:
    return build_chat_model_bound(
        model,
        agent_id=agent_id,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        streaming=streaming,
        timeout=timeout,
        media_resolution=media_resolution,
        media_thinking_level=media_thinking_level,
        base_url=base_url,
        overrides=overrides,
        meter=meter,
        catalog=catalog,
        keys=keys,
        llm_override=llm_override,
    )[0]


def _provider_model_ids(catalog: ModelCatalog, prefix: str) -> tuple[str, ...]:
    """The binding's registered IDs, retained in explicit validation diagnostics."""
    return tuple(sorted(name for name in catalog.models if name.startswith(prefix)))


def build_chat_model_bound(
    model: str,
    *,
    agent_id: UUID | None = None,
    thinking: ThinkingConfig | None = None,
    reasoning_effort: str | None = None,
    streaming: bool | None = None,
    timeout: float | None = None,
    media_resolution: str | None = None,
    media_thinking_level: str | None = None,
    base_url: str | None = None,
    overrides: ModelOverrides,
    cache_ttl: PromptCacheTtl = "5m",
    prompt_cache_key: str | None = None,
    meter: bool = True,
    catalog: ModelCatalog,
    keys: ProviderKeys,
    llm_override: str,
) -> tuple[BaseChatModel, provider_api.ProviderBinding | None]:
    """Internal companion: return the client and binding selected by this build.

    `cache_ttl` is the Anthropic prompt-cache lifetime. The turn model passes the agent's
    `claude_cache_ttl`; every other caller sends its prefix once and keeps the cheaper "5m".
    `prompt_cache_key` is a conversation-scoped affinity key for providers that accept one.
    """
    # Process tests can inject a fake chat model via MEIVA_LLM_OVERRIDE;
    # if set, warn loudly — a dev accidentally leaving it in .env would route
    # all agents through a fake LLM, and production observability must be fail-loud.
    override = llm_override
    if override:
        logger.warning(
            f"MEIVA_LLM_OVERRIDE active: model={model!r} does not go through real LLM, routed via {override!r}"
        )
        return (
            _metered(
                resolve_override(override, model, agent_id=agent_id),
                meter=meter,
                model=model,
                catalog=catalog,
            ),
            None,
        )

    # The composition root supplies a complete catalog, including for services
    # that never load the agent runtime.

    requested_model = model
    _reject_decision_model(model, catalog=catalog)
    model = resolve_available_model(model, models=catalog.models)
    if model != requested_model:
        logger.warning(
            f"{requested_model} is temporarily unavailable; using its registered fallback {model}"
        )

    # Resolve streaming: explicit kwarg overrides model default, model default
    # overrides the fallback True (kimi defaults to True — streaming-first with
    # a non-streaming fallback on 429).
    spec = catalog.models.get(model)
    if streaming is None:
        streaming = spec.streaming if spec is not None else True
    disable_streaming = not streaming

    # The cross-provider reasoning-effort knob, resolved per model: explicit
    # env/.env/overlay value wins, else the model's registry default, else "".
    resolved_effort: str = resolve_setting(
        "reasoning_effort", model=model, models=catalog.models, explicit=overrides.reasoning_effort
    )

    # The prefix map is flat (no nesting, collisions rejected at registration),
    # so at most one binding matches. Every builder receives the shared
    # cross-provider context defined in provider_api.py.
    for prefix, binding in catalog.bindings.items():
        if model.startswith(prefix):
            client = binding.build(
                provider_api.BuildContext(
                    model=model,
                    spec=spec,
                    provider_model_ids=_provider_model_ids(catalog, prefix),
                    thinking=thinking,
                    resolved_effort=reasoning_effort or resolved_effort,
                    disable_streaming=disable_streaming,
                    timeout=timeout,
                    effort_levels=binding.effort_levels,
                    keys=keys,
                    media_resolution=media_resolution,
                    media_thinking_level=media_thinking_level,
                    base_url=base_url,
                    overrides=overrides,
                    cache_ttl=cache_ttl,
                    prompt_cache_key=prompt_cache_key,
                    thinking_budget_tokens=resolve_setting(
                        "claude_thinking_budget_tokens",
                        model=model,
                        models=catalog.models,
                        explicit=overrides.claude_thinking_budget_tokens,
                    ),
                )
            )

            return _metered(client, meter=meter, model=model, catalog=catalog), binding

    raise ValueError(
        f"Unknown model {model!r} — add a {model.split('-', maxsplit=1)[0]}-* "
        "provider (meiva_harness/lm/provider_api.py)"
    )
