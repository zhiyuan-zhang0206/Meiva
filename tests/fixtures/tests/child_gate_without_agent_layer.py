import sys

from meiva.sdk_surface import install
from meiva.sdk_surface.installation import NO_SURFACE
from tests.fixtures.plugin_registrations import plugin_registrations_present

assert "meiva_harness.agent.state" not in sys.modules, (
    "the fresh interpreter must start without the agent layer"
)
assert not plugin_registrations_present()
install.install(NO_SURFACE)
assert plugin_registrations_present()
assert "meiva_harness.agent.state" not in sys.modules, "asking must not load the agent layer"
