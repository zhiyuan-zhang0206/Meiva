import hashlib
import json
from collections.abc import Mapping
from pathlib import Path

from base.api_contracts.agent_contract import Harness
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


def credential_revision(harness: Harness, *, home: Path, environ: Mapping[str, str]) -> str | None:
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
            return None
    if not is_object_dict(data):
        return None
    tokens = [token for key in keys if isinstance(token := data.get(key), str) and len(token) >= 16]
    if not tokens:
        return None
    return hashlib.sha256(json.dumps([harness.value, *tokens]).encode()).hexdigest()
