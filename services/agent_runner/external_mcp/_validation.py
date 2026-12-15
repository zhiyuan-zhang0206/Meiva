from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Final

from base.host.boundary.json_values import is_object_dict, is_object_list

_ASK_ALLOWED_KEYS: Final[frozenset[str]] = frozenset(
    {"title", "content", "type", "options", "note_suggestion"}
)
_ASK_OPTION_KEYS: Final[frozenset[str]] = frozenset({"id", "label", "description"})
_ASK_TYPES: Final[frozenset[str]] = frozenset({"text", "single_select", "multi_select"})
_WORK_STEP_KINDS: Final[frozenset[str]] = frozenset(
    {"agent_reasoning", "agent_code", "code_output"}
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


def validate_relative_memory_path(raw_path: str) -> str:
    cleaned = raw_path.strip()
    if not cleaned or cleaned.startswith(("/", "~")) or "\\" in cleaned:
        raise ValueError("memory_read path must be a relative path inside the shared memory vault")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError("memory_read path must not traverse outside the shared memory vault")
    return cleaned
