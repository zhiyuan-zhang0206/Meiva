from base.host.converge.accessibility import AccessibilityState, AccessibilityStatus


def test_only_granted_is_available() -> None:
    assert AccessibilityStatus(state=AccessibilityState.GRANTED).available is True
    assert AccessibilityStatus(state=AccessibilityState.NOT_GRANTED).available is False
    assert AccessibilityStatus(state=AccessibilityState.HELPER_UNREACHABLE).available is False
