"""A gateway home that serves the test authority's data plane."""

from pathlib import Path

import pytest

from base.config.service_read import ConfigAuthority


@pytest.fixture
def served_gateway_home(config_authority: ConfigAuthority) -> Path:
    """Serve the test authority's data plane from one home.

    Build the file from the isolated boot model, never another ambient home.
    Return the home.
    """
    home = config_authority.env_path.parent
    config_authority.env_path.write_text("")
    return home
