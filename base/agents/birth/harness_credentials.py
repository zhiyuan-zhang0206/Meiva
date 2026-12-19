import hashlib
import json
from pathlib import Path

from base.api_contracts.agent_contract import (
    Harness,
    HarnessAdapterKind,
    harness_adapter_facts,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

ANTIGRAVITY_SESSION_FILE = ".gemini/antigravity-cli/antigravity-oauth-token"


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
    cli_login: tuple[str, ...] = (),
) -> str | None:
    if harness_adapter_facts(harness).kind is HarnessAdapterKind.BUILT_IN:
        return None
    tokens = _stored_tokens(harness, home=home)
    if not tokens and not cli_login:
        return None
    return _fingerprint(harness, [*tokens, *cli_login])


def _stored_tokens(harness: Harness, *, home: Path) -> list[str]:
    match harness:
        case Harness.CLAUDE_CODE:
            data = nested_credential(
                read_credential_json(home / ".claude" / ".credentials.json"), "claudeAiOauth"
            )
            keys = ("accessToken", "refreshToken")
        case Harness.CODEX:
            data = nested_credential(read_credential_json(home / ".codex" / "auth.json"), "tokens")
            keys = ("access_token", "refresh_token")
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
