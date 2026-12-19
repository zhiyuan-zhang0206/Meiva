import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from base.api_contracts.agent_contract import (
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude import OAUTH_TOKEN_ENV

ANTIGRAVITY_SESSION_FILE = ".gemini/antigravity-cli/antigravity-oauth-token"

# meiva:link base/agents/docs/harness/availability.md
_SUBSCRIPTION_ENV: Mapping[Harness, frozenset[str]] = {
    Harness.CLAUDE_CODE: frozenset({OAUTH_TOKEN_ENV}),
}
_ALL_SUBSCRIPTION_ENV = frozenset(name for names in _SUBSCRIPTION_ENV.values() for name in names)


def subscription_credentials(environ: Mapping[str, str]) -> dict[str, str]:
    return {name: value for name in _ALL_SUBSCRIPTION_ENV if (value := environ.get(name))}


def launch_environ(harness: Harness, environ: Mapping[str, str]) -> dict[str, str]:
    own = _SUBSCRIPTION_ENV.get(harness, frozenset())
    return {
        name: value
        for name, value in environ.items()
        if name not in _ALL_SUBSCRIPTION_ENV or name in own
    }


def read_credential_json(path: Path) -> object | None:
    try:
        return object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def credential_value_present(mapping: object, key: str) -> bool:
    if not is_object_dict(mapping):
        return False
    return bool(mapping.get(key))


def nested_credential(value: object, key: str) -> dict[str, object] | None:
    if not is_object_dict(value):
        return None
    inner = value.get(key)
    return inner if is_object_dict(inner) else None


# meiva:link base/agents/docs/harness/availability.md
def credential_revision(
    harness: Harness,
    *,
    home: Path,
    environ: Mapping[str, str],
    cli_login: tuple[str, ...] = (),
) -> str | None:
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN:
        return None
    token = environ.get(OAUTH_TOKEN_ENV) if harness is Harness.CLAUDE_CODE else None
    if token:
        return _fingerprint(harness, [OAUTH_TOKEN_ENV, token])
    tokens = _stored_tokens(harness, home=home, environ=environ)
    if not tokens and not cli_login:
        return None
    return _fingerprint(harness, [*tokens, *cli_login])


def _stored_tokens(harness: Harness, *, home: Path, environ: Mapping[str, str]) -> list[str]:
    match harness:
        case Harness.CLAUDE_CODE:
            directory = (
                Path(environ["CLAUDE_CONFIG_DIR"])
                if environ.get("CLAUDE_CONFIG_DIR")
                else home / ".claude"
            )
            data = nested_credential(
                read_credential_json(directory / ".credentials.json"), "claudeAiOauth"
            )
            keys = ("accessToken", "refreshToken")
        case Harness.CODEX:
            directory = (
                Path(environ["CODEX_HOME"]) if environ.get("CODEX_HOME") else home / ".codex"
            )
            record = read_credential_json(directory / "auth.json")
            data = (
                nested_credential(record, "tokens")
                if not credential_value_present(record, "OPENAI_API_KEY")
                else record
            )
            keys = ("OPENAI_API_KEY", "access_token", "refresh_token")
        case Harness.ANTIGRAVITY:
            data = nested_credential(read_credential_json(home / ANTIGRAVITY_SESSION_FILE), "token")
            keys = ("access_token", "refresh_token")
        case Harness.MEIVA:
            return []
    if not is_object_dict(data):
        return []
    return [token for key in keys if isinstance(token := data.get(key), str) and len(token) >= 16]


def _fingerprint(harness: Harness, evidence: list[str]) -> str:
    return hashlib.sha256(json.dumps([harness.value, *evidence]).encode()).hexdigest()
