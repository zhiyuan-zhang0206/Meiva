# LLM Compatibility Layers

- `anthropic_thinking.py`: `HistorySafeChatAnthropic` — ChatAnthropic subclass shared by claude/deepseek. For claude-* it rewrites each outgoing message (drops foreign thinking blocks, caps images at 3000 px) as a function of that message alone: claude 5.6 / Fable 5.2 reject a request whose earlier messages changed after a thinking block ([prefix check](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/prefix-checks)), so no rewrite here may depend on what comes later in the history.
  A claude history that fails that check anyway (for example, a release changes the tool docstring mid-session) is recovered by the provider's `providers/anthropic/prefix_recovery.py`, and the llm node adds one `thinking_dropped` note to the history and timeline.
- `openai_reasoning.py`: `ReasoningContentChatModel` — ChatOpenAI subclass folding delta `reasoning_content` into canonical thinking blocks; **used by glm / mimo / qwen**. kimi uses `langchain-moonshot`; reasoning lands in `additional_kwargs["reasoning_content"]`, handled by fan-out + timeline.

## Provider SDK imports (`provider_sdks/`)

One module per model SDK — `anthropic_sdk.py`, `openai_sdk.py`, `genai_sdk.py` — each a single root
import (`import anthropic`, `import openai`, `from google import genai`) plus the names that package
exposes only through `__getattr__` (`genai.APIError`). Beside them, `usage_frames.py` takes usage
and service receipts out of the wire frames before an SDK parses them, and lists what each protocol may leave
out; `billed_chat.py` puts the reading on the reply, and `openai_chat.py` is OpenAI's class with it
([decision](../../../docs/decisions/llm/2026-12-24-pricing-answers-instead-of-raising.md)). A new provider's
chat class mixes in `BilledChat`; without it every call is booked unpriced (`no_usage`). Every other site reaches a provider SDK through
that module and at the package root, never through a submodule of its own.

The module body is the mechanism: the first thread holds that module's import lock until the SDK is
complete, so a second thread waits instead of reading a half-built package. It matters because
`agent_host` builds a runtime per turn while the same process runs other work on executor threads
(`asyncio.to_thread`, the ops pool). CPython waits for a second *root* import of a package, but not
for a *submodule* import: its parent is already in `sys.modules`, so it runs against a package whose
`__init__` is still executing, and the `from ... import name` behind it reads a half-built module.
A submodule import that races the first import drops the
hosted turn with `ImportError: cannot import name 'DEFAULT_MAX_RETRIES' from partially initialized
module 'anthropic._base_client'`; `anthropic_thinking.py`'s `from anthropic.types import ...` in a
per-turn provider build is such a path.

A site that needs one symbol imports the owner and names it off that module
(`anthropic.APIError`, `genai.types.MediaResolution`); a new SDK gets its own module here and an entry
in this package's `exports`. `meiva_harness/lm/tests/test_provider_sdk_imports.py` holds the regression: a cold
process per production path, a cold process running them from eight threads at once, and a scan that
refuses a new submodule import in `base/lm` or `meiva_builtins`.
