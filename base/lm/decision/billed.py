"""Read the token count a decision response says was billed."""

from collections.abc import Mapping

from base.host.boundary.json_values import is_object_dict, token_count
from base.lm.pricing import Unpriced


def billed_input_tokens(body: Mapping[str, object], key: str = "input_tokens") -> int | Unpriced:
    """The input tokens ``body`` says were billed. The answer beside them stands without them."""
    usage = body.get("usage")
    count = token_count(usage.get(key)) if is_object_dict(usage) else None
    if count is None:
        return Unpriced("bad_usage", f"no token count in usage.{key}: {usage!r}")
    return count
