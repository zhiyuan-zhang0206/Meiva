# meiva:note
# Pure credential parsing functions for meiva_usage.
# meiva:link meiva_builtins/plugins/meiva_usage/README.md

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TypeGuard

from base.host.boundary.untyped import object_of
from meiva_builtins.plugins.meiva_usage.types import (
    ClaudeOAuthCredentials,
    UsageProbeError,
    parse_timestamp_opt,
)


def _is_mapping(val: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(val, Mapping)


def parse_claude_oauth_blob(data: Mapping[str, object] | str) -> ClaudeOAuthCredentials:
    parsed: Mapping[str, object]
    if isinstance(data, str):
        try:
            raw = object_of(json.loads, data)
        except Exception as exc:
            raise UsageProbeError("Invalid Claude credentials JSON") from exc
        if not _is_mapping(raw):
            raise UsageProbeError("Invalid Claude credentials format")
        parsed = raw
    elif _is_mapping(data):
        parsed = data
    else:
        raise UsageProbeError("Invalid Claude credentials format")

    oauth_raw = parsed.get("claudeAiOauth")
    oauth_obj: Mapping[str, object] = oauth_raw if _is_mapping(oauth_raw) else parsed

    token = oauth_obj.get("accessToken")
    if not isinstance(token, str) or not token.strip():
        raise UsageProbeError("Claude credentials missing claudeAiOauth.accessToken")

    expires_raw = oauth_obj.get("expiresAt")
    return ClaudeOAuthCredentials(
        access_token=token.strip(), expires_at=parse_timestamp_opt(expires_raw)
    )
