"""What the permissions helper reports about its Screen Recording grant.

The measurement itself is NOT here: OS-level screen capture is performed by the
signed permissions helper, so the only Screen Recording grant that matters is the
helper's, and the only way to read it is to ask the helper
(``meiva_meta_harness.host.permissions_helper.client.check_screen_capture``). A preflight inside the
calling process would report the grant of whatever started that process -- a
terminal session started over SSH holds none -- which is a different fact entirely.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ScreenCaptureState(StrEnum):
    """What the probe learned. "Could not tell" is not "no permission".

    Both non-available states break OS-level capture, but they are different
    faults with different fixes -- a grant is flipped in System Settings, a dead
    helper is a launchd problem -- so they are never collapsed into one bit.
    """

    AVAILABLE = "available"  # the helper answered and holds the Screen Recording grant
    NO_GRANT = "no_grant"  # the helper answered and does NOT hold the grant
    HELPER_UNREACHABLE = "helper_unreachable"  # no answer, so the grant is unknown


@dataclass
class ScreenCaptureStatus:
    state: ScreenCaptureState
    diagnostic: str = ""  # user-facing explanation + fix; empty when available

    @property
    def available(self) -> bool:
        return self.state is ScreenCaptureState.AVAILABLE
