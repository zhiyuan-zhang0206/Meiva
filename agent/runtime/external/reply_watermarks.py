from collections.abc import Collection
from dataclasses import dataclass, field

from base.lm.harness import AssistantText, HarnessBridge, TurnStarted
from base.lm.harness.engine import TurnEngine


@dataclass(slots=True)
class ReplyWatermarks:
    answered: int = 0
    submitted: dict[str, int] = field(default_factory=dict)
    opening: dict[str, TurnStarted] = field(default_factory=dict)

    def acknowledgement_turn(
        self, turn_id: str, bridge: TurnEngine
    ) -> tuple[str, TurnStarted] | None:
        opening = self.opening.get(turn_id)
        session = bridge.session_id if isinstance(bridge, HarnessBridge) else None
        if session and opening is not None and opening.generation == bridge.generation:
            return session, opening
        return None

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
            opening = self.opening.get(reply.turn_id)
            if opening is None:
                return False
            keys = frozenset(opening.keys)
            if keys != observed:
                return False
        if not keys <= self.submitted.keys():
            return False
        watermark = max((self.submitted[key] for key in keys), default=0)
        self.answered = max(self.answered, watermark)
        return watermark == accepted
