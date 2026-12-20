# meiva:note
# Real process shutdown after installing, transferring or failing to replace an SDK surface.
import atexit
import os
import sys
from enum import StrEnum
from typing import assert_never

import meiva  # noqa: F401  # pyright: ignore[reportUnusedImport] (importing the SDK is under test)
from base.clock.tests.seeded_rng import seeded_rng
from meiva.boot import process_sampling_owner
from meiva.sdk_surface import install
from meiva.sdk_surface.extensions import load_extensions
from meiva.sdk_surface.installation import NO_SURFACE, installed
from meiva.support.sdk import call_policy
from meiva.support.sdk.call_policy import SamplingPolicyOwner


class Mode(StrEnum):
    INSTALL = "install"
    RELOAD = "reload"
    RELOAD_EXPLICIT = "reload-explicit"
    SERVICE_RELOAD = "service-reload"


owners: list[SamplingPolicyOwner] = []


# meiva:note
# Registered before the root builds an owner, so exit reports its final state after its close.
def report_owner() -> None:
    print("closed" if owners[0].stopped else "open")


atexit.register(report_owner)
mode = Mode(sys.argv[1]) if len(sys.argv) > 1 else Mode.INSTALL
match mode:
    case Mode.SERVICE_RELOAD:
        owner = call_policy.process_sampling_owner(seeded_rng(), environ=os.environ)
    case Mode.INSTALL | Mode.RELOAD | Mode.RELOAD_EXPLICIT:
        owner = process_sampling_owner(seeded_rng(), environ=os.environ)
    case _:
        assert_never(mode)
owners.append(owner)
install.install(
    NO_SURFACE,
    sampling=owner,
)
if mode in {Mode.RELOAD, Mode.RELOAD_EXPLICIT, Mode.SERVICE_RELOAD}:
    if mode is Mode.RELOAD_EXPLICIT:
        load_extensions(sampling=owner)
    else:
        load_extensions()
    replacement = installed()
    assert replacement is not None and replacement.sampling is owner
