from collections.abc import Collection
from dataclasses import dataclass, field

from base.lm.harness import AssistantText


@dataclass(slots=True)
class ReplyWatermarks:
    answered: int = 0
    submitted: dict[str, int] = field(default_factory=dict)
    opening: dict[str, frozenset[str]] = field(default_factory=dict)

    def apply(
        self,
        reply: AssistantText,
        in_context: Collection[str],
        *,
        process_generation: int,
        accepted: int,
    ) -> bool:
        observed = frozenset(in_context)
        if reply.input_keys:
            if reply.generation <= 0 or reply.generation != process_generation:
                return False
            keys = frozenset(reply.input_keys)
            if not keys <= observed:
                return False
        else:
            keys = self.opening.get(reply.turn_id)
            if keys is None or keys != observed:
                return False
        if not keys <= self.submitted.keys():
            return False
        watermark = max((self.submitted[key] for key in keys), default=0)
        self.answered = max(self.answered, watermark)
        return watermark == accepted
