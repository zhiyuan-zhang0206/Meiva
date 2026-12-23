from __future__ import annotations

import sys

from base.paths import meiva_home
from meiva_harness.lm.attach.context_budget import resolve_context_budget
from meiva_harness.lm.providers import registry


def emit(text: object) -> None:
    sys.stdout.write(f"{text}\n")


def budget(model: str) -> None:
    assert not hasattr(registry, "_STATE")
    catalog = registry.build_model_catalog(home=meiva_home())
    result = resolve_context_budget(model, catalog=catalog)
    emit(result.max_context_tokens)


if __name__ == "__main__":
    budget(sys.argv[2])
