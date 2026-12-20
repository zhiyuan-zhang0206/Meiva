"""Shared fixtures for the meiva SDK tests (registered by `tests/fixtures/path_scopes.py`)."""

# One definition shared with the gateway and integration modules; imported here so it
# registers for this module's paths.

# Registers `pty_service` for the paths this module governs.
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service
