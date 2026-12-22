from base.host.converge.screen_capture import ScreenCaptureState, ScreenCaptureStatus


def test_only_the_available_state_reads_as_available() -> None:
    assert ScreenCaptureStatus(state=ScreenCaptureState.AVAILABLE).available is True
    assert ScreenCaptureStatus(state=ScreenCaptureState.NO_GRANT).available is False
    assert ScreenCaptureStatus(state=ScreenCaptureState.HELPER_UNREACHABLE).available is False
