# meiva:note
# The helper activation decisions, as values in and a plan out.

from __future__ import annotations

import pytest

from meiva_meta_harness.desktop.permissions_helper import activation_plan as plan


@pytest.mark.parametrize(
    ("plist_changed", "rebuilt", "refusal"),
    [
        (True, False, "stop and unregister"),
        (False, True, "stop and unregister"),
        (True, True, "stop and unregister"),
    ],
)
def test_a_loaded_helper_that_must_change_is_refused(
    plist_changed: bool, rebuilt: bool, refusal: str
) -> None:
    result = plan.activation_plan(loaded=True, plist_changed=plist_changed, rebuilt=rebuilt)

    assert result.refusal is not None and refusal in result.refusal
    assert result.bootstrap is False


def test_a_loaded_helper_that_matches_is_only_observed() -> None:
    result = plan.activation_plan(loaded=True, plist_changed=False, rebuilt=False)

    assert result == plan.Activation(refusal=None, bootstrap=False)


@pytest.mark.parametrize("plist_changed", [False, True])
@pytest.mark.parametrize("rebuilt", [False, True])
def test_an_unloaded_helper_is_bootstrapped(plist_changed: bool, rebuilt: bool) -> None:
    result = plan.activation_plan(loaded=False, plist_changed=plist_changed, rebuilt=rebuilt)

    assert result == plan.Activation(refusal=None, bootstrap=True)


@pytest.mark.parametrize(
    ("plist", "foreign"),
    [
        (
            {"Label": "mine", "EnvironmentVariables": {"MEIVA_PERMISSIONS_HELPER_SOCKET": "/s"}},
            False,
        ),
        (
            {"Label": "stray", "EnvironmentVariables": {"MEIVA_PERMISSIONS_HELPER_SOCKET": "/s"}},
            True,
        ),
        (
            {"Label": "stray", "EnvironmentVariables": {"MEIVA_PERMISSIONS_HELPER_SOCKET": "/o"}},
            False,
        ),
        ({"Label": "stray", "EnvironmentVariables": {}}, False),
        ({"Label": "stray"}, False),
        ({"Label": "stray", "EnvironmentVariables": "not a table"}, False),
    ],
)
def test_only_another_label_on_our_socket_is_foreign(
    plist: dict[str, object], foreign: bool
) -> None:
    assert plan.is_foreign_label_job(plist, label="mine", socket="/s") is foreign


@pytest.mark.parametrize(("length", "too_long"), [(103, False), (104, True), (200, True)])
def test_a_socket_path_must_fit_sun_path(length: int, too_long: bool) -> None:
    assert plan.socket_path_too_long(b"x" * length) is too_long


@pytest.mark.parametrize(
    ("platform", "default", "installed", "keychain", "eligible"),
    [
        ("linux", True, True, True, False),
        ("darwin", True, False, False, True),
        ("darwin", False, False, False, False),
        ("darwin", False, True, False, True),
        ("darwin", False, False, True, True),
    ],
)
def test_automatic_provisioning_is_limited_to_the_standard_home(
    platform: str, default: bool, installed: bool, keychain: bool, eligible: bool
) -> None:
    assert (
        plan.should_converge_helper_on_deploy(
            platform=platform, default_home=default, installed=installed, has_keychain=keychain
        )
        is eligible
    )


def test_missing_record_exposes_unknown_installed_hash() -> None:
    drift = plan.evaluate_build_drift(None, "expected")
    assert drift.helper_outdated and drift.installed_source_hash is None
    assert drift.expected_source_hash == "expected"
