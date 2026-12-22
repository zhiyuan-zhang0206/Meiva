# meiva:link meiva_meta_harness/docs/agents/harness/recall.md

from collections.abc import Iterable
from itertools import islice

QUERY_MESSAGES = 6
QUERY_CHAR_CAP = 2000


def recall_query(newest_first: Iterable[str]) -> str:
    recent = list(islice((text for raw in newest_first if (text := raw.strip())), QUERY_MESSAGES))
    return "\n".join(reversed(recent))[-QUERY_CHAR_CAP:]
