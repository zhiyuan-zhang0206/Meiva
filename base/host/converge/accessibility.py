"""What the permissions helper reports about its Accessibility grant.

The measurement itself is NOT here: the signed permissions helper is the
process that posts synthetic input and reads the accessibility tree, so its
Accessibility grant is the only one that matters. The helper reports that fact
through ``meiva_meta_harness.host.permissions_helper.client.check_accessibility``. A probe in
the calling process would instead report the inherited grant of whatever
started that process, which is a different fact entirely.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class AccessibilityState(StrEnum):
    """What the helper's Accessibility probe learned.

    A helper that did not answer has an unread grant, not a missing one. The
    two unavailable states have different fixes, so they stay distinct.
    """

    GRANTED = "granted"
    NOT_GRANTED = "not_granted"
    HELPER_UNREACHABLE = "helper_unreachable"


@dataclass
class AccessibilityStatus:
    state: AccessibilityState
    diagnostic: str = ""

    @property
    def available(self) -> bool:
        return self.state is AccessibilityState.GRANTED
