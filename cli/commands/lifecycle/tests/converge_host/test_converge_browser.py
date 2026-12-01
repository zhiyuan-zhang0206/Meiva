# meiva:note
# Converge browser step: what it does on a capable, an incapable and a switched-off host.

from __future__ import annotations

import io
import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.config.tests.configuration import snapshot_process_config
from cli.commands.converge.plans.browser_plan import (
    BrowserDisabled,
    BrowserIncapable,
    BrowserNotApplicable,
    OfferProfileSeed,
    plan_browser,
)
from cli.commands.converge.spec import ConvergeCtx
from cli.commands.lifecycle import converge_host as cv
from cli.commands.lifecycle.tests.converge_host.context_inputs import capable_mac
from cli.database.runtime import Terminal
from services.desktop.browser.profile import profile_dir

_NO_DISPLAY = "no display (headless server)"
_NO_CHROME = "no Chrome (install it or set MEIVA_CHROME_BINARY)"
_NO_NPX = "no npx (install Node.js for chrome-devtools-mcp)"


# meiva:note
# --- the decision (pure) ------------------------------------------------------------


def test_a_switched_off_browser_is_not_probed() -> None:
    assert plan_browser(enabled=False, incapability=None, interactive=True) == BrowserDisabled()
    assert plan_browser(enabled=False, incapability=_NO_NPX, interactive=True) == BrowserDisabled()


# meiva:note
# Watchdog respawns and rollout-driven starts have no terminal, so they never block.
@pytest.mark.parametrize("interactive", [True, False])
def test_a_capable_host_offers_the_profile_seed_to_a_person_at_the_terminal_only(
    interactive: bool,
) -> None:
    plan = plan_browser(enabled=True, incapability=None, interactive=interactive)

    assert plan == OfferProfileSeed(interactive=interactive)


def test_a_headless_host_gets_an_informational_notice_not_a_warning() -> None:
    plan = plan_browser(enabled=True, incapability=_NO_DISPLAY, interactive=True)

    assert plan == BrowserNotApplicable(_NO_DISPLAY)


@pytest.mark.parametrize("reason", [_NO_CHROME, _NO_NPX])
def test_a_repairable_gap_is_a_warning_and_never_offers_the_profile_seed(reason: str) -> None:
    plan = plan_browser(enabled=True, incapability=reason, interactive=True)

    assert plan == BrowserIncapable(reason)


# meiva:note
# --- the step on a host -------------------------------------------------------------


# meiva:note
# An agent-runner mac with the browser on and a configured Chrome, with or without npx.
def _browser_ctx(ctx: ConvergeCtx, *, npx: bool) -> ConvergeCtx:
    mac = replace(ctx, host=capable_mac(programs={"npx": "/usr/bin/npx"} if npx else None))
    mac.config.set_field("browser_enabled", True)
    mac.config.set_field("chrome_binary", "/Applications/Chrome")
    return mac


def test_a_capable_host_runs_the_preflight_quietly(
    ctx: ConvergeCtx, capsys: pytest.CaptureFixture[str]
) -> None:
    cv.ensure_browser(_browser_ctx(ctx, npx=True))

    assert capsys.readouterr().err == ""


# meiva:note
# The offer speaks over the invocation's terminal and names the daily profile of the captured
# session, not the process HOME: the prompt appears on the terminal the step was handed, and the
# answer 'new' leaves an empty profile behind.
def test_profile_offer_uses_the_captured_session_home(
    ctx: ConvergeCtx, tmp_path: Path, default_home: Path
) -> None:
    source = tmp_path / "captured-session" / "Library/Application Support/Google/Chrome"
    source.mkdir(parents=True)
    asked = io.StringIO()
    ready = _browser_ctx(ctx, npx=True)
    session = replace(ready.session, user_home=tmp_path / "captured-session", interactive=True)
    ready = replace(
        ready, session=session, terminal=Terminal(io.StringIO("new\n"), asked, io.StringIO())
    )
    assert session.user_home != default_home

    cv.ensure_browser(ready)

    assert str(source) in asked.getvalue()
    assert not profile_dir(ready.meiva_home).exists()


# meiva:note
# The offer stands down for a profile that already exists, and the profile it looks for is the one
# under the context's home. With the daily profile present and a person at the terminal, the step
# reaches the prompt unless that exact profile exists, so the home here is neither the process's nor
# the session's: only a step that names the context's home finds the profile and stays silent.
def test_profile_offer_stands_down_for_the_profile_under_the_context_home(
    ctx: ConvergeCtx, tmp_path: Path, default_home: Path
) -> None:
    session_home = tmp_path / "captured-session"
    (session_home / "Library/Application Support/Google/Chrome").mkdir(parents=True)
    context_home = tmp_path / "context-home"
    asked = io.StringIO()
    ready = replace(
        _browser_ctx(ctx, npx=True),
        session=replace(ctx.session, user_home=session_home, interactive=True),
        meiva_home=context_home,
        terminal=Terminal(io.StringIO(), asked, io.StringIO()),
    )
    assert context_home != default_home
    profile_dir(context_home).mkdir(parents=True)

    cv.ensure_browser(ready)

    # meiva:note
    # The terminal is empty: had the step prompted, `ask` would have raised on the first read.
    assert asked.getvalue() == ""


# meiva:note
# No person at the terminal, and a daily profile that could be copied: the step asks nothing and
# leaves no profile behind. The decision is the session's -- the same terminal the prompt would
# speak over is a live buffer here, so a step that asked would write to it.
def test_no_one_at_the_terminal_is_never_asked(
    ctx: ConvergeCtx, tmp_path: Path, default_home: Path
) -> None:
    source = tmp_path / "captured-session" / "Library/Application Support/Google/Chrome"
    source.mkdir(parents=True)
    asked = io.StringIO()
    ready = _browser_ctx(ctx, npx=True)
    ready = replace(
        ready,
        session=replace(ready.session, user_home=tmp_path / "captured-session", interactive=False),
    )
    ready = replace(ready, terminal=Terminal(io.StringIO("copy\n"), asked, io.StringIO()))
    assert ready.session.user_home != default_home

    cv.ensure_browser(ready)

    assert asked.getvalue() == ""
    assert not profile_dir(ready.meiva_home).exists()


# meiva:note
# A repairable dependency gap keeps converge's existing warn-not-raise path.
def test_enabled_with_missing_npx_prints_the_repair_box_and_does_not_raise(
    ctx: ConvergeCtx, capsys: pytest.CaptureFixture[str]
) -> None:
    cv.ensure_browser(_browser_ctx(ctx, npx=False))

    err = capsys.readouterr().err
    assert "Install Node.js" in err
    assert "meiva-browser will not start on this host" in err


def test_a_switched_off_browser_prints_nothing(
    ctx: ConvergeCtx, capsys: pytest.CaptureFixture[str]
) -> None:
    off = replace(ctx, host=capable_mac())
    off.config.set_field("browser_enabled", False)

    cv.ensure_browser(off)

    assert capsys.readouterr().err == ""


def test_steps_read_their_context_owner_and_later_overlay(
    ctx: ConvergeCtx, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _browser_ctx(ctx, npx=False)
    second_config = snapshot_process_config()
    second = replace(first, config=second_config, machine=ConfiguredMachineIdentity(second_config))
    first.config.set_field("browser_enabled", False)
    second.config.set_field("browser_enabled", True)
    second.config.set_field("chrome_binary", "/Applications/Chrome")

    cv.ensure_browser(first)
    # meiva:note
    # its own owner says the browser is off
    assert capsys.readouterr().err == ""
    cv.ensure_browser(second)
    # meiva:note
    # another owner says it is on
    assert "Install Node.js" in capsys.readouterr().err
    assert first.config is not second.config

    # meiva:note
    # a later overlay on the first owner
    first.config.set_field("browser_enabled", True)
    cv.ensure_browser(first)
    assert "Install Node.js" in capsys.readouterr().err


def test_context_read_failure_keeps_the_original_error(ctx: ConvergeCtx) -> None:
    broken = ConfigBoot(
        environment={
            "MEIVA_HOME": str(ctx.meiva_home),
            "MEIVA_CONFIG_FETCH": "skip",
            "MEIVA_BROWSER_ENABLED": "not-a-boolean",
        }
    )
    broken.prepare()
    failing = replace(ctx, config=broken)
    with pytest.raises(ValidationError, match="MEIVA_BROWSER_ENABLED"):
        cv.ensure_browser(failing)


def test_step_registered_agent_runner_only() -> None:
    step = next(s for s in cv.CONVERGE_STEPS if s.name == "browser capability")
    assert step.roles == frozenset({"agent-runner"})
    assert step.requires_unit_config is True


def test_plugin_config_images_converge_on_a_pure_gateway(ctx: ConvergeCtx) -> None:
    image = ctx.meiva_home / "configs" / "lm_typesafe" / "config.json"
    image.parent.mkdir(parents=True)
    image.write_text('{"local_endpoint": "", "local_models": {}, "retired_setting": false}')
    step = next(s for s in cv.CONVERGE_STEPS if s.name == "plugin config images")
    cv.run_converge(replace(ctx, roles=frozenset({"gateway"})), (step,), prod_install=False)
    assert json.loads(image.read_text()) == {"local_endpoint": "", "local_models": {}}


def test_plugin_image_reconcile_failure_blocks_a_pure_gateway(ctx: ConvergeCtx) -> None:
    image = ctx.meiva_home / "configs" / "lm_typesafe" / "config.json"
    image.parent.mkdir(parents=True)
    image.write_text("not JSON")
    step = next(s for s in cv.CONVERGE_STEPS if s.name == "plugin config images")
    with pytest.raises(RuntimeError, match=r"plugin config images: .*lm_typesafe"):
        cv.run_converge(replace(ctx, roles=frozenset({"gateway"})), (step,), prod_install=False)
