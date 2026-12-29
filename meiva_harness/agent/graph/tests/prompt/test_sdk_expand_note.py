# meiva:note
# The note that tells an agent its own SDK-expand configuration named entries this window's SDK
# reference could not carry. Without it the only trace is a host-side warning: the agent whose
# prompt lost a section cannot learn it, correct it, or open the member on demand.
from __future__ import annotations

from base.api_contracts.harness.values import NoteTag
from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.clock.tests.fakes import system_clock
from base.host.env.tests.configuration import defaults, fixture_slices
from base.paths import meiva_home
from base.tests.agent_ids import agent_uuid
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.input_composer.prompt.context_notes import sdk_expand_note
from meiva_harness.input_composer.prompt.sdk_adapter import read_expand_warnings
from meiva_harness.lm.providers.registry import build_model_catalog


def _context(expand: list[str], *, disable: list[str] | None = None) -> HarnessContext:
    return HarnessContext(
        identity=AgentIdentity(agent_id=agent_uuid(7), owns_loop=True),
        agent=fixture_slices(
            {
                "sdk_expand_in_system_prompt": expand,
                "sdk_disable": disable or [],
            },
            default_reader=defaults(),
        ),
        catalog=build_model_catalog(home=meiva_home()),
        clock_factory=system_clock,
    )


# meiva:note
# One entry that renders (a namespace), one `meiva.help` documents no value of (the live context),
# one whose namespace exists but whose member does not: the note names the two that will not render,
# under the path the configuration wrote, and leaves the one that rendered out of the list.
def test_names_each_entry_that_will_not_render() -> None:
    ctx = _context(["shell", "context", "shell.no_such_member"])
    note = sdk_expand_note(ctx, read_expand_warnings(ctx.require_agent()))

    assert note is not None
    content = str(note.content)  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    assert "meiva.context" in content
    assert "meiva.shell.no_such_member" in content
    assert "- meiva.shell:" not in content
    assert note.additional_kwargs["meiva_note_tag"] == NoteTag.SDK_EXPAND  # pyright: ignore[reportUnknownMemberType]
