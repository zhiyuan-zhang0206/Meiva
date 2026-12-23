"""langchain-google-genai's per-message 'no Gemini parts' warning is dropped.

Bug: `_parse_chat_history` logs one WARNING for every AI message whose content
converts to no Gemini parts, and it logs it again on every later conversion of a
history that contains such a message — so a long agent conversation turns one
benign substitution into a permanent flood. A single long-context agent wrote
2,072 of these records into the file sink and the event stream in one day.

Fix: `install_stdlib_intercept` attaches `GenaiEmptyPartsWarningFilter` to the
root intercept handler. It drops exactly the two warning variants and lets every
other `langchain_google_genai` record through — including the library's own
"cannot be represented as a Gemini part" warning — which is why gating the whole
logger to ERROR was rejected.

The conversion cases below run through the library's own `_parse_chat_history`:
pure message conversion, no credentials, no network.
"""

from langchain_core.messages import AIMessage, HumanMessage
from langchain_google_genai.chat_models import _parse_chat_history

from base.log import (
    install_stdlib_intercept,
)
from base.log.tests.log_records import LogRecords

_MODEL = "gemini-2.5-flash"
_GENAI_CHAT_MODELS_LOGGER = "langchain_google_genai.chat_models"
# Prefix shared by both dropped variants; the pass-through warning below does
# not contain it.
_EMPTY_PARTS_MARKER = "converted to no Gemini parts"


def _messages(loguru_records: LogRecords) -> list[str]:
    """Loguru messages captured by the `loguru_records` fixture."""
    return [
        str(record["message"])  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
        for record in loguru_records
    ]


def _convert(ai_message: AIMessage) -> None:
    """Run the library's real history conversion over one AI message."""
    _parse_chat_history([HumanMessage(content="hi"), ai_message], model=_MODEL)


def test_empty_ai_message_warning_does_not_reach_loguru(loguru_records: LogRecords) -> None:
    """`AIMessage(content=[])` converts to no parts -> the library substitutes
    an empty text part and warns; that warning must not reach loguru."""
    install_stdlib_intercept()
    _convert(AIMessage(content=[]))
    assert not any(_EMPTY_PARTS_MARKER in message for message in _messages(loguru_records))


def test_dropped_content_blocks_warning_does_not_reach_loguru(loguru_records: LogRecords) -> None:
    """The "after all N content block(s) were dropped" variant is dropped too,
    while the library's distinct per-block warning still flows."""
    install_stdlib_intercept()
    _convert(AIMessage(content=[{"type": "not_a_gemini_block", "payload": 1}]))
    messages = _messages(loguru_records)
    assert not any(_EMPTY_PARTS_MARKER in message for message in messages)
    assert any("cannot be represented as a Gemini part" in message for message in messages)
