"""What the user reads when a model call ends their turn.

The text is built from the classified failure and never quotes the provider: a provider's own
message can hold part of a key. The full error goes to the harness's error output, which its Host
passes on to its own.
"""

from __future__ import annotations

from meiva_harness.agent.llm.errors import (
    FatalLLMStreamError,
    FatalProviderError,
    refuses_the_key,
)
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.errors import ErrorClass, classify_error
from meiva_harness.lm.factory import provider_key_map


def _refusal(error: FatalProviderError, provider: str, key_env: str, model: str) -> str:
    code = "" if error.status is None else f" (HTTP {error.status})"
    if error.billing:
        return (
            f"{provider} refused the request{code}: the account is out of credit or quota. Top it "
            "up, then send a message to continue."
        )
    if error.context_overflow:
        return (
            f"{provider} refused the request{code}: the conversation is too long for {model}. "
            "Compact the context, then send a message to continue."
        )
    if error.invalid_key:
        return (
            f"{provider} refused the request{code}: the API key is not valid. Put a valid "
            f"{key_env} in the credentials file of this machine, then send a message to continue."
        )
    match error.status:
        case 403:
            return (
                f"{provider} refused the request{code}: the API key has no permission to use "
                f"{model}. Change the key's permissions or this Agent's model, then send a message "
                "to continue."
            )
        case 404:
            return (
                f"{provider} refused the request{code}: it does not offer the model {model}. "
                "Change this Agent's model, then send a message to continue."
            )
        case _ if error.error_class == ErrorClass.PERMANENT.value:
            return (
                f"{provider} refused the request{code} for the model {model}, and sending it again "
                "would not help. It may not offer this model: change this Agent's model, then send "
                "a message to continue. The full reason is in agent-host.err.log on this machine."
            )
        case _:
            return (
                f"{provider} could not take the request{code}. Send a message to try again later, "
                "or change this Agent's model."
            )


def model_failure_text(error: Exception, *, model: str, catalog: ModelCatalog) -> str | None:
    """The text for a turn that a model call ended; None when something else ended it."""
    provider, key_env = next(
        (
            names
            for prefix, names in provider_key_map(catalog=catalog).items()
            if model.startswith(prefix)
        ),
        ("The provider", "key"),
    )
    if isinstance(error, FatalProviderError):
        return _refusal(error, provider, key_env, model)
    seen = classify_error(error)
    if seen.error_class is ErrorClass.PERMANENT or seen.billing:
        # The summary call of an automatic compaction raises the provider's own error, and so does a
        # turn whose retries are used up. Several providers say with a retryable 429 that the
        # account is out of credit.
        refused = FatalProviderError(
            "",
            error_class=seen.error_class.value,
            status=seen.status,
            context_overflow=seen.context_overflow,
            billing=seen.billing,
            invalid_key=refuses_the_key(seen),
        )
        return _refusal(refused, provider, key_env, model)
    if isinstance(error, FatalLLMStreamError) or seen.error_class is ErrorClass.TRANSIENT:
        return (
            f"{provider} gave no complete answer for {model}. Send a message to try again, or "
            "change this Agent's model."
        )
    return None
