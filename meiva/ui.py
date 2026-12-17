"""User questioning and progress namespace — ask questions and show progress steps."""

from __future__ import annotations

__all_for_meiva__ = [
    "ask",
    "close_question",
    "set_steps",
]

from uuid import uuid4

from meiva.sdk_surface import attachment_transport, process_context


def ask(questions: list[dict[str, object]], *, operation_key: str | None = None) -> list[int]:
    """Ask the user one or more persistent questions without ending your turn.

    questions is a non-empty list; each item has title, optional content, optional
    type (text by default, single_select or multi_select), options for the choice
    types (ordered, each with id, label and optional description) and an optional
    note_suggestion. Text questions have one answer field; choices keep an optional
    Note, and note_suggestion offers a candidate answer or Note that the user must
    explicitly apply before submitting. Any item that is invalid rejects the whole
    call. Returns one question id per item, in the order given.
    The user answers all of your open questions in one reply (each answered or
    skipped), which arrives as one message with a "Re: question #<id>" block per
    question. Questions do not expire; close_question closes one you no longer
    need, and a question cannot be edited. The user is notified once per agent.
    Pass the same operation_key when retrying the same ask across calls. When
    omitted, the runtime supplies one.
    """
    from base.api_contracts.ask import parse_ask_items

    body = parse_ask_items(questions)
    host = attachment_transport.require_node_host_client("meiva.ui.ask")
    context = process_context.bound_context()
    key = (
        context.sdk_operation_uid()
        if operation_key is None and context is not None
        else operation_key
    )
    return host.ask(body, operation_key=str(uuid4()) if key is None else key)


def close_question(question_id: int) -> None:
    """Close one of your own unanswered questions; the user is no longer asked it.

    Takes an id that ask returned. The question's notification is withdrawn and
    nothing is delivered to you. Closing a question that is already closed returns
    quietly. A question that does not exist or is not yours raises LookupError. A
    question the user already answered or dismissed raises ValueError: it is not
    open to close. The runtime owns retry identity.
    """
    if isinstance(question_id, bool) or not isinstance(question_id, int):
        raise TypeError("question_id must be an int")
    attachment_transport.require_node_host_client("meiva.ui.close_question").close_question(
        question_id
    )


def set_steps(
    steps: list[dict[str, object]], *, operation_key: str | None = None
) -> dict[str, object]:
    """Replace the user-visible progress checklist shown beside your conversation.

    Pass the full ordered list of high-level steps (pass [] to clear). Each item is a dict
    with ``title`` (concise phrase), ``status`` (``pending``, ``in_progress``, ``done``,
    ``blocked``, or ``skipped``), and ``blocked_reason`` (required when ``status == "blocked"``,
    omitted otherwise). Update at stage transitions, replans, completion, or cross-turn waits —
    not on every tool call. Returns the updated checklist snapshot.
    """
    from base.api_contracts.user_delivery import parse_steps_items

    items = parse_steps_items(steps)
    host = attachment_transport.require_node_host_client("meiva.ui.set_steps")
    context = process_context.bound_context()
    key = (
        context.sdk_operation_uid()
        if operation_key is None and context is not None
        else operation_key
    )
    snapshot = host.set_steps(items, operation_key=key)
    return snapshot.model_dump(mode="json")
