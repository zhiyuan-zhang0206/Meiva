from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Final

from base.api_contracts.user_delivery import SetStepsRequest
from base.host.boundary.json_values import is_object_dict, is_object_list

MCP_INBOX_EVENT_NAME: Final[str] = "inbox.message_received"
EXTERNAL_HARNESSES: Final[frozenset[str]] = frozenset(
    {"antigravity", "chatgpt", "claude_code", "claude_duet", "codex", "external_mcp"}
)
DEFAULT_SUBSCRIPTION_TTL_MS: Final[int] = 24 * 60 * 60 * 1000
MIN_SUBSCRIPTION_TTL_MS: Final[int] = 60_000
MAX_SUBSCRIPTION_TTL_MS: Final[int] = 30 * 24 * 60 * 60 * 1000
MAX_WEBHOOK_EVENT_BYTES: Final[int] = 256 * 1024

_ASK_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"title", "content", "type", "options", "note_suggestion"}
)
_ASK_OPTION_KEYS: Final[frozenset[str]] = frozenset({"id", "label", "description"})
_ASK_TYPES: Final[frozenset[str]] = frozenset({"text", "single_select", "multi_select"})
_WORK_STEP_KINDS: Final[frozenset[str]] = frozenset(
    {"agent_reasoning", "agent_code", "code_output"}
)
_RUNTIME_STATUS_VALUES: Final[frozenset[str]] = frozenset({"online", "running", "idling"})
_SUBAGENT_STATUS_VALUES: Final[frozenset[str]] = frozenset({"running", "idling"})
_SUBAGENT_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"external_id", "label", "status", "started_at", "last_active_at", "active_workers_count"}
)
_WORK_STEP_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {
        "item_id",
        "kind",
        "payload",
        "summary",
        "source",
        "created_at",
        "started_at",
        "ended_at",
        "activity_pending",
    }
)


class McpArgs:
    @staticmethod
    def external_harness(raw: str | None) -> str:
        if raw is None:
            return "external_mcp"
        cleaned = raw.strip().lower()
        if cleaned not in EXTERNAL_HARNESSES:
            raise ValueError(
                f"Unsupported external harness {raw!r}; expected one of {sorted(EXTERNAL_HARNESSES)}"
            )
        return cleaned

    @staticmethod
    def req_str(args: Mapping[str, object], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Expected non-empty string for {key!r}")
        return value

    @staticmethod
    def str_allow_empty(args: Mapping[str, object], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str):
            raise TypeError(f"Expected string for {key!r}")
        return value

    @staticmethod
    def opt_str(args: Mapping[str, object], key: str) -> str | None:
        value = args.get(key)
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError(f"Expected string for {key!r}")
        return value

    @staticmethod
    def req_int(args: Mapping[str, object], key: str) -> int:
        value = args.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"Expected integer for {key!r}")
        return value

    @staticmethod
    def opt_int(args: Mapping[str, object], key: str) -> int | None:
        value = args.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"Expected integer for {key!r}")
        return value

    @staticmethod
    def opt_bool(args: Mapping[str, object], key: str) -> bool | None:
        value = args.get(key)
        if value is None:
            return None
        if not isinstance(value, bool):
            raise TypeError(f"Expected boolean for {key!r}")
        return value

    @classmethod
    def bool_val(cls, args: Mapping[str, object], key: str, *, default: bool) -> bool:
        value = cls.opt_bool(args, key)
        return default if value is None else value

    @staticmethod
    def opt_str_list(args: Mapping[str, object], key: str) -> tuple[str, ...] | None:
        value = args.get(key)
        if value is None:
            return None
        if not is_object_list(value):
            raise TypeError(f"Expected array of strings for {key!r}")
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise TypeError(f"{key!r} entries must be strings")
            out.append(item)
        return tuple(out)

    @staticmethod
    def target(args: Mapping[str, object], key: str) -> int | str:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise ValueError(f"Expected integer alias or UUID string for {key!r}")

    @classmethod
    def opt_target(cls, args: Mapping[str, object], key: str) -> int | str | None:
        if args.get(key) is None:
            return None
        return cls.target(args, key)

    @classmethod
    def runtime_state(
        cls,
        args: Mapping[str, object],
    ) -> tuple[str | None, list[dict[str, object]] | None]:
        unknown = set(args) - {"status", "subagents"}
        if unknown:
            raise ValueError(f"Unknown report_runtime_state argument keys: {sorted(unknown)}")
        raw_status = args.get("status")
        status: str | None = None
        if raw_status is not None:
            status = cls.req_str(args, "status").strip()
            if status not in _RUNTIME_STATUS_VALUES:
                raise ValueError(f"status must be one of {sorted(_RUNTIME_STATUS_VALUES)}")
        raw_subagents = args.get("subagents")
        subagents: list[dict[str, object]] | None = None
        if raw_subagents is not None:
            if not is_object_list(raw_subagents):
                raise TypeError("subagents must be an array of objects")
            subagents = [
                _validate_runtime_subagent(item, idx) for idx, item in enumerate(raw_subagents)
            ]
        if status is None and subagents is None:
            raise ValueError("report_runtime_state requires status or subagents")
        return status, subagents


def _validate_ask_options(raw_options: object, index: int) -> list[dict[str, object]]:
    if not is_object_list(raw_options) or not 1 <= len(raw_options) <= 20:
        raise ValueError(f"questions[{index}].options must contain 1 to 20 options")
    seen_ids: set[str] = set()
    options: list[dict[str, object]] = []
    for opt_idx, raw_opt in enumerate(raw_options):
        if not is_object_dict(raw_opt):
            raise TypeError(f"questions[{index}].options[{opt_idx}] must be an object")
        unknown = set(raw_opt) - _ASK_OPTION_KEYS
        if unknown:
            raise ValueError(
                f"questions[{index}].options[{opt_idx}] has unknown keys: {sorted(unknown)}"
            )
        opt_id = McpArgs.req_str(raw_opt, "id").strip()
        if opt_id in seen_ids:
            raise ValueError(f"questions[{index}] has duplicate option id {opt_id!r}")
        seen_ids.add(opt_id)
        label = McpArgs.req_str(raw_opt, "label").strip()
        entry: dict[str, object] = {"id": opt_id, "label": label}
        if "description" in raw_opt and raw_opt["description"] is not None:
            entry["description"] = McpArgs.req_str(raw_opt, "description").strip()
        options.append(entry)
    return options


def _validate_single_ask_question(raw: object, index: int) -> dict[str, object]:
    if not is_object_dict(raw):
        raise TypeError(f"questions[{index}] must be an object")
    unknown = set(raw) - _ASK_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"questions[{index}] has unknown keys: {sorted(unknown)}")
    title = McpArgs.req_str(raw, "title").strip()
    if len(title) > 1000:
        raise ValueError(f"questions[{index}].title exceeds 1000 characters")
    qtype = McpArgs.opt_str(raw, "type") or "text"
    if qtype not in _ASK_TYPES:
        raise ValueError(f"questions[{index}].type must be one of {sorted(_ASK_TYPES)}")
    item: dict[str, object] = {"title": title, "type": qtype}
    content = McpArgs.opt_str(raw, "content")
    if content is not None:
        if len(content) > 100_000:
            raise ValueError(f"questions[{index}].content exceeds 100000 characters")
        item["content"] = content
    if qtype == "text":
        if raw.get("options") is not None:
            raise ValueError(f"questions[{index}] of type 'text' cannot specify options")
    else:
        item["options"] = _validate_ask_options(raw.get("options"), index)
    if raw.get("note_suggestion") is not None:
        note = McpArgs.req_str(raw, "note_suggestion").strip()
        if len(note) > 2000:
            raise ValueError(f"questions[{index}].note_suggestion exceeds 2000 characters")
        item["note_suggestion"] = note
    return item


def validate_ask_questions(raw_questions: object) -> list[dict[str, object]]:
    if not is_object_list(raw_questions) or not raw_questions:
        raise ValueError("questions must be a non-empty array of question objects")
    return [_validate_single_ask_question(raw, index) for index, raw in enumerate(raw_questions)]


def _validate_work_step(raw: object, index: int) -> dict[str, object]:
    if not is_object_dict(raw):
        raise TypeError(f"steps[{index}] must be an object")
    unknown = set(raw) - _WORK_STEP_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"steps[{index}] has unknown keys: {sorted(unknown)}")
    item_id = McpArgs.req_str(raw, "item_id").strip()
    kind = McpArgs.req_str(raw, "kind").strip()
    if kind not in _WORK_STEP_KINDS:
        raise ValueError(f"steps[{index}].kind must be one of {sorted(_WORK_STEP_KINDS)}")
    payload = McpArgs.opt_str(raw, "payload")
    if payload is None:
        payload = McpArgs.opt_str(raw, "summary")
    if payload is None:
        raise ValueError(f"steps[{index}] requires 'payload' (or 'summary') string")
    step: dict[str, object] = {"item_id": item_id, "kind": kind, "payload": payload}
    for key in ("source", "created_at", "started_at", "ended_at"):
        val = McpArgs.opt_str(raw, key)
        if val is not None:
            step[key] = val
    pending = McpArgs.opt_bool(raw, "activity_pending")
    if pending is not None:
        step["activity_pending"] = pending
    return step


def validate_work_steps(raw_steps: object) -> list[dict[str, object]]:
    if not is_object_list(raw_steps) or not raw_steps:
        raise ValueError("steps must be a non-empty array of work step objects")
    return [_validate_work_step(raw, index) for index, raw in enumerate(raw_steps)]


def validate_set_steps(args: Mapping[str, object]) -> list[dict[str, object]]:
    unknown = set(args) - {"steps"}
    if unknown:
        raise ValueError(f"Unknown set_steps argument keys: {sorted(unknown)}")
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list):
        raise TypeError("steps must be a list of step objects")
    req = SetStepsRequest.model_validate({"steps": raw_steps})
    return [item.model_dump(mode="json") for item in req.steps]


def _normalize_aware_iso(raw: object, field: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{field} must be a non-empty ISO-8601 timestamp string")
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO-8601 timestamp") from exc
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone offset")
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _validate_runtime_subagent(raw: object, index: int) -> dict[str, object]:
    if not is_object_dict(raw):
        raise TypeError(f"subagents[{index}] must be an object")
    unknown = set(raw) - _SUBAGENT_ALLOWED_KEYS
    if unknown:
        raise ValueError(f"subagents[{index}] has unknown keys: {sorted(unknown)}")
    external_id = McpArgs.req_str(raw, "external_id").strip()
    if len(external_id) > 128:
        raise ValueError(f"subagents[{index}].external_id exceeds 128 characters")
    sub_status = McpArgs.req_str(raw, "status").strip()
    if sub_status not in _SUBAGENT_STATUS_VALUES:
        raise ValueError(
            f"subagents[{index}].status must be one of {sorted(_SUBAGENT_STATUS_VALUES)}"
        )
    out: dict[str, object] = {"external_id": external_id, "status": sub_status}
    if (raw_label := raw.get("label")) is not None:
        if not isinstance(raw_label, str):
            raise TypeError(f"Expected string for 'subagents[{index}].label'")
        label = raw_label.strip()
        if label:
            out["label"] = label[:256]
    for ts_field in ("started_at", "last_active_at"):
        if (raw_ts := raw.get(ts_field)) is not None:
            out[ts_field] = _normalize_aware_iso(raw_ts, f"subagents[{index}].{ts_field}")
    if (workers_count := McpArgs.opt_int(raw, "active_workers_count")) is not None:
        if workers_count < 0:
            raise ValueError(f"subagents[{index}].active_workers_count must be >= 0")
        out["active_workers_count"] = workers_count
    return out


def validate_relative_memory_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned or cleaned.startswith(("/", "~")) or "\\" in cleaned:
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    return cleaned


class McpEventParams:
    @staticmethod
    def decode_secret(secret: str) -> bytes:
        if not secret.startswith("whsec_"):
            raise ValueError("Webhook delivery.secret must start with 'whsec_'")
        encoded = secret.removeprefix("whsec_")
        padded = encoded + ("=" * ((-len(encoded)) % 4))
        try:
            raw = base64.b64decode(padded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Webhook delivery.secret must have valid base64 payload") from exc
        if not 24 <= len(raw) <= 64:
            raise ValueError("Webhook delivery.secret must decode to 24..64 bytes")
        return raw

    @staticmethod
    def parse_arguments(raw_args: object) -> str | None:
        if raw_args is None:
            return None
        if not is_object_dict(raw_args):
            raise TypeError("events arguments must be an object")
        unknown = set(raw_args) - {"agent_uuid"}
        if unknown:
            raise ValueError(f"Unknown event argument keys: {sorted(unknown)}")
        raw_uuid = raw_args.get("agent_uuid")
        if raw_uuid is None:
            return None
        if not isinstance(raw_uuid, str):
            raise TypeError("arguments.agent_uuid must be a string")
        stripped = raw_uuid.strip()
        return stripped if stripped else None

    @classmethod
    def parse_delivery(
        cls, raw_delivery: object, *, require_secret: bool
    ) -> tuple[str, str | None]:
        if not is_object_dict(raw_delivery):
            raise TypeError("delivery must be an object")
        mode = raw_delivery.get("mode")
        if mode != "webhook":
            raise ValueError("delivery.mode must be 'webhook'")
        raw_url = raw_delivery.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ValueError("delivery.url must be a non-empty string")
        if not require_secret:
            return raw_url.strip(), None
        raw_secret = raw_delivery.get("secret")
        if not isinstance(raw_secret, str):
            raise TypeError("delivery.secret must be a string")
        _ = cls.decode_secret(raw_secret)
        return raw_url.strip(), raw_secret

    @staticmethod
    def parse_ttl(params: Mapping[str, object], now: datetime) -> str | None:
        if "ttlMs" not in params:
            granted_ms = DEFAULT_SUBSCRIPTION_TTL_MS
        else:
            raw_ttl = params["ttlMs"]
            if raw_ttl is None:
                return None
            if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int):
                raise TypeError("ttlMs must be a positive integer or null")
            if raw_ttl <= 0:
                raise ValueError("ttlMs must be a positive integer")
            granted_ms = min(max(raw_ttl, MIN_SUBSCRIPTION_TTL_MS), MAX_SUBSCRIPTION_TTL_MS)
        expires_dt = now.astimezone(UTC) + timedelta(milliseconds=granted_ms)
        return expires_dt.isoformat().replace("+00:00", "Z")

    @staticmethod
    def subscription_id(
        principal: str, url: str, name: str, arguments: Mapping[str, object]
    ) -> str:
        canonical = json.dumps(
            {
                "principal": principal,
                "url": url,
                "name": name,
                "arguments": dict(arguments),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return f"sub_{hashlib.sha256(canonical).hexdigest()[:24]}"

    @classmethod
    def build_webhook_body(
        cls,
        event_id: str,
        timestamp: str,
        agent_uuid: str,
        payload: Mapping[str, object],
        *,
        max_bytes: int = MAX_WEBHOOK_EVENT_BYTES,
    ) -> bytes:
        raw_content = payload.get("content")
        content = raw_content if isinstance(raw_content, str) else str(raw_content or "")
        encoded = _encode_envelope(event_id, timestamp, agent_uuid, payload, content)
        if len(encoded) <= max_bytes:
            return encoded
        suffix = "... [truncated]"
        low, high = 0, len(content)
        best = _encode_envelope(event_id, timestamp, agent_uuid, payload, "")
        while low <= high:
            mid = (low + high) // 2
            candidate_text = content[:mid] + suffix if mid > 0 else ""
            candidate = _encode_envelope(event_id, timestamp, agent_uuid, payload, candidate_text)
            if len(candidate) <= max_bytes:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best


def _encode_envelope(
    event_id: str,
    timestamp: str,
    agent_uuid: str,
    payload: Mapping[str, object],
    content: str,
) -> bytes:
    raw_inbox_id = payload.get("inbox_id")
    inbox_id = (
        raw_inbox_id if isinstance(raw_inbox_id, int) and not isinstance(raw_inbox_id, bool) else 0
    )
    raw_agent_alias = payload.get("agent_alias")
    agent_alias = (
        raw_agent_alias
        if isinstance(raw_agent_alias, int) and not isinstance(raw_agent_alias, bool)
        else None
    )
    raw_from_alias = payload.get("from_alias")
    from_alias = (
        raw_from_alias
        if isinstance(raw_from_alias, int) and not isinstance(raw_from_alias, bool)
        else None
    )
    raw_created_at = payload.get("created_at")
    created_at = raw_created_at if isinstance(raw_created_at, str) and raw_created_at else timestamp
    envelope: dict[str, object] = {
        "eventId": event_id,
        "name": MCP_INBOX_EVENT_NAME,
        "timestamp": timestamp,
        "data": {
            "inbox_id": inbox_id,
            "agent_uuid": agent_uuid,
            "agent_alias": agent_alias,
            "from_principal": str(payload.get("from_principal") or ""),
            "from_alias": from_alias,
            "content": content,
            "created_at": created_at,
        },
        "cursor": None,
    }
    return json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
