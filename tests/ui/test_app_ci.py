from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci-app.yml"


def _workflow() -> str:
    return _WORKFLOW.read_text()


def test_desktop_matrix_compiles_on_every_supported_host_platform() -> None:
    text = _workflow()
    assert "macos-26" in text
    assert "ubuntu-24.04" in text


def test_macos_desktop_lane_smoke_builds_and_verifies_adaptive_icon() -> None:
    text = _workflow()
    assert "python3 ui/app/macos/bundle_icons.py compile" in text
    assert "cargo tauri build --debug --bundles app --no-sign" in text
    assert "python3 ui/app/macos/bundle_icons.py verify" in text


def test_android_job_builds_an_apk_after_applying_the_overlay() -> None:
    text = _workflow()
    assert "python3 ui/app/android/apply_overlay.py" in text
    assert "cargo tauri android build --apk" in text


def test_tauri_cli_is_exactly_pinned() -> None:
    import re

    text = _workflow()
    match = re.search(r"TAURI_CLI_VERSION: '([^']+)'", text)
    assert match is not None
    assert re.fullmatch(r"\d+\.\d+\.\d+", match.group(1))
