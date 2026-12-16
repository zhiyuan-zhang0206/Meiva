"""Shared fixtures for the meiva SDK tests (registered by `tests/fixtures/path_scopes.py`)."""

# One definition shared with the gateway and integration modules; imported here so it
# registers for this module's paths.
from base.config.tests.api_keys import mock_api_keys as mock_api_keys

# Registers `pty_service` for the paths this module governs.
from base.sessions.pty.tests.pty_service import pty_service as pty_service
