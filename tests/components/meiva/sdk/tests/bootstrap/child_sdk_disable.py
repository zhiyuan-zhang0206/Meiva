"""Child process for the `MEIVA_SDK_DISABLE` tests: import `meiva`, install the SDK surface, run a scenario.

The disable machinery runs as the first step of the SDK install (`meiva.sdk_surface.lifecycle.install`), not
at `import meiva`: a real agent child reaches the load itself, so a bare script loads explicitly.
Usage: `child_sdk_disable.py <scenario>`; the parent sets `MEIVA_SDK_DISABLE`.
"""

import sys
from collections.abc import Callable
from typing import cast

import meiva

meiva.ensure_sdk_surface_installed()


def module_hides_from_parent() -> None:
    assert not hasattr(meiva, "schedules"), "schedules should be gone from meiva package"
    assert "schedules" not in meiva.__all_for_meiva__
    # Import succeeds and returns the disabled sentinel.
    import meiva.schedules as w

    # meiva:note
    # The disabled sentinel module has no `anything` attribute, which is the point of the test.
    try:
        _ = cast("object", w.anything)  # pyright: ignore[reportAttributeAccessIssue]
    except AttributeError as e:
        msg = str(e)
        assert "disabled by MEIVA_SDK_DISABLE" in msg, msg
        assert "'schedules'" in msg, msg
        print("ok")
    else:
        raise AssertionError("attribute access on disabled module did not raise")


def attribute_keeps_module() -> None:
    assert hasattr(meiva, "self"), "meiva.self module should remain"
    assert hasattr(meiva.self, "compact"), "compact should remain"
    assert not hasattr(meiva.self, "attach"), "attach should be gone"
    try:
        _ = meiva.self.attach
    except AttributeError:
        print("ok")


def apply_is_cumulative() -> None:
    from meiva.sdk_surface.lifecycle.members.sdk_disable import apply_sdk_disable

    # meiva:note
    # The env baseline disabled schedules at install time.
    assert not hasattr(meiva, "schedules")
    assert hasattr(meiva, "agents"), "agents still present before second call"
    apply_sdk_disable(["agents"])
    assert not hasattr(meiva, "agents"), "agents should be gone after second call"
    assert not hasattr(meiva, "schedules"), "schedules should remain gone"
    assert hasattr(meiva, "files"), "files should remain"
    print("ok")


def help_with_skills_disabled() -> None:
    assert not hasattr(meiva, "skills"), "skills should be gone from meiva package"
    meiva.help(meiva.files)
    meiva.help(meiva)
    print("ok")


def noop() -> None:
    """Nothing beyond the install itself: the parent asserts how the install behaved."""


def runtime_refuses_framework_module() -> None:
    from meiva.sdk_surface.lifecycle.members.sdk_disable import apply_sdk_disable

    for entry in ("sdk_surface", "sdk_surface.context.process.agent_identity.agent_id"):
        try:
            apply_sdk_disable([entry])
        except ValueError as exc:
            print("refused", entry, "framework module meiva.sdk_surface" in str(exc))


SCENARIOS: dict[str, Callable[[], None]] = {
    "module_hides_from_parent": module_hides_from_parent,
    "attribute_keeps_module": attribute_keeps_module,
    "apply_is_cumulative": apply_is_cumulative,
    "help_with_skills_disabled": help_with_skills_disabled,
    "noop": noop,
    "runtime_refuses_framework_module": runtime_refuses_framework_module,
}

SCENARIOS[sys.argv[1]]()
