"""Read provider token counts from Meiva Harness messages."""

from collections.abc import Mapping, Sequence

from langchain_core.messages import AIMessage, AnyMessage


# meiva:note
# A provider's token count as an int: nothing (None, 0, empty) counts as zero, a number or numeric
# text is converted (non-numeric text raises `ValueError`), any other type is refused naming `key`.
def _token_count(value: object, key: str) -> int:
    if not value:
        return 0
    if isinstance(value, int | float | str):
        return int(value)
    raise TypeError(f"token count {key!r} must be a number, got {type(value).__name__}")


def tally_tokens(
    messages: Sequence[AnyMessage],
) -> tuple[int | None, int | None, int | None]:
    tok_in = 0
    tok_out = 0
    tok_cached = 0
    seen = False
    for m in messages:
        if not isinstance(m, AIMessage):
            continue
        meta = m.usage_metadata
        if not meta:
            continue
        seen = True
        tok_in += meta["input_tokens"]
        tok_out += meta["output_tokens"]
        details: Mapping[str, object] = meta.get("input_token_details") or {}
        tok_cached += sum(
            _token_count(value, key)
            for key, value in details.items()
            if key == "cache_read" or key.endswith("_cache_read")
        )
    if not seen:
        return None, None, None
    return tok_in, tok_out, tok_cached
