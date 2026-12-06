from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ForegroundInput:
    non_human_wake: bool
    user_delivery_baseline: int | None
    direct: bool = False
    check_ordinary_queue: bool = False
    harness_inputs: tuple[dict[str, object], ...] = ()
