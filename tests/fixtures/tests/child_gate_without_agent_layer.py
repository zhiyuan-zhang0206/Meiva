import sys

from base.agents.sdk.tests.sampling_owners import fixed_sampling_owner
from meiva.sdk_surface import install
from meiva.sdk_surface.installation import NO_SURFACE
from tests.fixtures.plugin_registrations import plugin_registrations_present

assert "agent.state" not in sys.modules, "the fresh interpreter must start without the agent layer"
assert not plugin_registrations_present()
install.install(NO_SURFACE, sampling=fixed_sampling_owner())
assert plugin_registrations_present()
assert "agent.state" not in sys.modules, "asking must not load the agent layer"
