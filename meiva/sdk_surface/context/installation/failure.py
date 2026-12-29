from meiva.sdk_surface.context.installation.plans.attempt_plan import load_failure
from meiva.sdk_surface.context.installation.state import slot


def raise_load_failure() -> None:
    """Propagate a prior load failure before a caller uses SDK resources."""
    failure = load_failure(slot())
    if failure is not None:
        raise failure
