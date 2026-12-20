"""Delivery batch validation and input preparation."""

from collections.abc import Callable, Sequence

from base.api_contracts.harness.arp.commands import HarnessInput

type InputPreparation = Callable[[HarnessInput], HarnessInput]


# meiva:note
# A batch is delivered in order and its keys name its members, so a repeated key would make two
# inputs indistinguishable in every later event.
def validated_batch(inputs: Sequence[HarnessInput]) -> tuple[HarnessInput, ...]:
    batch = tuple(inputs)
    if not batch:
        raise ValueError("a delivery needs at least one input")
    keys = [item.key for item in batch]
    if len(set(keys)) != len(keys):
        raise ValueError("input keys in one delivery must be unique")
    return batch
