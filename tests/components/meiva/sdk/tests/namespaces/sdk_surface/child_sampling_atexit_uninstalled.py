import atexit
import os

from base.clock.tests.seeded_rng import seeded_rng
from meiva.boot import process_sampling_owner
from meiva.sdk_surface import install
from meiva.sdk_surface.installation import NO_SURFACE
from meiva.support.sdk.call_policy import SamplingPolicyOwner

owners: list[SamplingPolicyOwner] = []


# meiva:note
# Registered before the owner exists, so interpreter exit runs it after any close the owner has.
def report_owner() -> None:
    print("closed" if owners[0].stopped else "open")


atexit.register(report_owner)
owners.append(process_sampling_owner(seeded_rng(), environ=os.environ))
install.install(
    NO_SURFACE,
    sampling=owners[0],
)
install.uninstall()
