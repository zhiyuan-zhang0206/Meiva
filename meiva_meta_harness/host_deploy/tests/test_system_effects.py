from __future__ import annotations

from meiva_meta_harness.host_deploy.fs_ops import default_run_subprocess


def test_output_that_is_not_utf8_does_not_hide_how_a_command_ended() -> None:
    script = "printf 'linker: caf\\351 missing' >&2; exit 3"
    code, output = default_run_subprocess(["/bin/sh", "-c", script])
    assert code == 3
    assert output == "linker: caf\ufffd missing"
