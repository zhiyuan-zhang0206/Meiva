# meiva:note
# The pure contract shared by the credential reader and its strict consumers: the closed
# credential-name allowlist and the lazy credential-source Protocol. `base/host/env/credentials.py`
# owns the file reader and its concrete `CredentialSource`; strict modules import these values and
# the structural type from here rather than from the effectful reader.
# meiva:link docs/conventions/data/reachability-and-credentials.md

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Protocol

__all__ = ["CREDENTIAL_NAMES", "CredentialSource", "CredentialValues"]


# meiva:note
# The closed set of credential names the host and its sidecars may read. These are the consumers'
# own variable names: provider keys, provider extras, and web-search keys. Desktop auto-login
# reads the host's separate local token file instead.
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
        "MIMO_API_KEY",
        "MOONSHOT_API_KEY",
        "NACE_API_KEY",
        "OPENAI_API_KEY",
        "TYPESAFE_API_KEY",
        "XAI_API_KEY",
    }
)


class CredentialValues(Protocol):
    """What a credentials source hands to a key consumer."""

    def delivered(self) -> Mapping[str, str]: ...


class CredentialSource(Protocol):
    """A lazy source of host credentials, read on first use."""

    def load(self) -> CredentialValues: ...


# meiva:note
# An external CLI's ambient-auth and config-dir override names. Every external CLI child receives
# an explicit environment (no parent merge), so these names are simply absent from it: Claude then
# resolves its config from `HOME` (`~/.claude`) and the default login slot, exactly as in a
# terminal where `CLAUDE_CONFIG_DIR` is unset.
@dataclass(frozen=True, slots=True)
class AgentAuthEnv:
    names: tuple[str, ...]


# meiva:note
# The per-CLI ambient-auth and config-dir override names (finding 5). Antigravity's list is verified
# from its shipped CLI strings: GEMINI_API_KEY / GOOGLE_API_KEY select API-key mode, ADC mode is
# selected by GOOGLE_APPLICATION_CREDENTIALS plus AGY_ADC_AUTH, and GOOGLE_GEMINI_BASE_URL redirects
# that API-key client.
AGENT_AUTH_ENV: Final[Mapping[str, AgentAuthEnv]] = MappingProxyType(
    {
        "claude_code": AgentAuthEnv(
            names=(
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_CUSTOM_HEADERS",
                "ANTHROPIC_WORKSPACE_ID",
                "CLAUDECODE",
                "CLAUDE_CONFIG_DIR",
            )
        ),
        "codex": AgentAuthEnv(
            names=(
                "OPENAI_API_KEY",
                "CODEX_API_KEY",
                "CODEX_ACCESS_TOKEN",
                "CODEX_HOME",
            )
        ),
        "antigravity": AgentAuthEnv(
            names=(
                "GEMINI_API_KEY",
                "GOOGLE_API_KEY",
                "GOOGLE_APPLICATION_CREDENTIALS",
                "AGY_ADC_AUTH",
                "GOOGLE_GEMINI_BASE_URL",
            )
        ),
    }
)
_AUTH_ENV_NAMES: Final[frozenset[str]] = frozenset(
    name for rule in AGENT_AUTH_ENV.values() for name in rule.names
)
# meiva:note
# Environment-carried names that may never be emitted by the closed builder: every allowlisted
# credential, every external CLI ambient-auth/config-dir override, and the retired cluster secret
# still present on old hosts/plists.
FORBIDDEN_ENV_NAMES: Final[frozenset[str]] = (
    frozenset(CREDENTIAL_NAMES) | _AUTH_ENV_NAMES | frozenset({"MEIVA_CLUSTER_SECRET"})
)
