# meiva:note
# The pure contract shared by the credential reader and its strict consumers: the closed
# credential-name allowlist and the lazy credential-source Protocol. `base/host/credentials.py`
# owns the file reader and its concrete `CredentialSource`; strict modules import these values and
# the structural type from here rather than from the effectful reader.
# meiva:link docs/conventions/data/reachability-and-credentials.md

from __future__ import annotations

from collections.abc import Mapping
from typing import Final, Protocol

__all__ = ["CREDENTIAL_NAMES", "CredentialSource", "CredentialValues"]


# meiva:note
# The closed set of credential names the host and its sidecars may read. These are the consumers'
# own variable names: provider keys, provider extras, web-search keys, and the EmbeddingGemma
# bearer token. Desktop auto-login reads the host's separate local token file instead.
CREDENTIAL_NAMES: Final[frozenset[str]] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_WORKSPACE_ID",
        "BASETEN_API_KEY",
        "BRAVE_API_KEY",
        "DASHSCOPE_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GLM_API_KEY",
        "JINA_API_KEY",
        "LIQUID_API_KEY",
        "LOCAL_DECISION_API_KEY",
        "MEIVA_EMBEDDINGGEMMA_API_KEY",
        "MIMO_API_KEY",
        "MOONSHOT_API_KEY",
        "NACE_API_KEY",
        "OPENAI_API_KEY",
        "TYPESAFE_API_KEY",
    }
)


class CredentialValues(Protocol):
    """What a credentials source hands to a key consumer."""

    def delivered(self) -> Mapping[str, str]: ...


class CredentialSource(Protocol):
    """A lazy source of host credentials, read on first use."""

    def load(self) -> CredentialValues: ...
