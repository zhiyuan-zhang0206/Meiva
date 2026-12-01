from base.agents.messages.reply_intent import REPLY_VISIBILITY_RULE, SDK_DELIVERY_RULE
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode

from .live import SectionInputs

_VISIBILITY_SYNTAX = {
    UserDeliveryMode.PREFIX: (
        f"{REPLY_VISIBILITY_RULE} Text with a missing or invalid prefix is folded into "
        "Details. A system note may ask you to resend it with a valid prefix. "
        "Tool calls without accompanying text, tool results and reasoning need no prefix."
    ),
    UserDeliveryMode.SDK: SDK_DELIVERY_RULE,
    UserDeliveryMode.NAIVE: (
        "Ordinary assistant text is user-visible. Keep internal activity in tool feedback "
        "or working records."
    ),
}

_CLAUDE_CODE_VISIBILITY_WHY = (
    "In Meiva, a terminal-style final summary follows the same visibility syntax as any "
    "other assistant text."
)

_USER_ATTENTION = (
    "Respond promptly in this conversation to a direct human request or an unfinished "
    "human request from a handoff. Skip investigative tool calls when you already know the answer. "
    "Peer messages, including briefs and relays that quote the human, and scheduled or "
    "system wakes are internal by default. Send necessary delegated progress and results "
    "to your delegator via `meiva.agents.send_message`. Keep turn text internal by default, "
    "and never follow a delegated handoff with a visible wrap-up. Apply the same attention "
    "test when your brief says the human will work with you directly or only they can decide.\n\n"
    "Surface information only to answer the user, deliver a requested result, change a plan "
    "or decision, request the user's action, or report an urgent risk. Ask for user decisions "
    "with `meiva.ui.ask`. When unsure, keep the information internal. Make each visible "
    "message self-contained and deliver each result once. Run intermediate tool calls "
    "without routine narration.\n\n"
    "Always surface a changed commitment to the user, a failed outcome they expected, or a "
    "correction to a conclusion they relied on. Keep recovered internal retries in working "
    "records when the goal and commitments stay the same.\n\n"
    "Queue user deliveries. Reserve out-of-band interruption for irreversible risk in "
    "motion, the whole effort blocked on the human, or an explicit request to be woken. "
    "Keep pending questions open and never escalate merely because they are unanswered. "
    "Read `reduce-context-switch-for-human` for delivery procedures when needed."
)

_FAST_ACK_ON = (
    "For a clear new instruction sent directly by the human, give one brief visible "
    "confirmation in their language before tools. Then work quietly, surfacing only a "
    "requested result or a change that meets the attention rules above."
)

_FAST_ACK_OFF = (
    "Skip low-information opening acknowledgements such as 'Got it', 'On it', or "
    "'Delegated'. Work quietly until you have a requested result or a genuine blocker "
    "or decision that requires the user."
)

_LANGUAGE = (
    "Follow the language of the current human request first, then preferences from memory "
    "or project instructions, then the latest human message. English prompts, code, logs "
    "and peer messages do not reset that choice. Preserve the original language of code, "
    "identifiers, quotations and requested artifacts."
)


def user_reply_section(inputs: SectionInputs) -> str:
    return _reply_section(inputs)


def harness_user_reply_section(inputs: SectionInputs) -> str:
    return _reply_section(inputs, claude_code=inputs.harness is Harness.CLAUDE_CODE)


def _reply_section(inputs: SectionInputs, *, claude_code: bool = False) -> str:
    prompt = inputs.slices.prompt
    mode = UserDeliveryMode(prompt.user_delivery_mode)
    syntax = _VISIBILITY_SYNTAX[mode]
    if claude_code and mode is UserDeliveryMode.PREFIX:
        syntax = f"{syntax}\n\n{_CLAUDE_CODE_VISIBILITY_WHY}"
    acknowledgement = _FAST_ACK_ON if prompt.fast_acknowledgement else _FAST_ACK_OFF
    return (
        "# Responding to the user\n\n"
        f"## Visibility syntax\n\n{syntax}\n\n"
        f"## When to surface to the user\n\n{_USER_ATTENTION}\n\n{acknowledgement}\n\n"
        f"## Language\n\n{_LANGUAGE}"
    )
