from __future__ import annotations

import json
import sys


def main() -> None:
    root, mode, target_id = sys.argv[1], sys.argv[2], int(sys.argv[3])
    sys.path.insert(0, root)
    import meiva
    from meiva.sdk_surface.installation import installed

    installed_at_import = installed() is not None
    report: dict[str, object] = {"installed_at_import": installed_at_import}

    if mode == "capture_error":
        try:
            _ = meiva.shell.sessions.capture(target_id)
        except BaseException as exc:
            report["error"] = type(exc).__name__
            report["message"] = str(exc)
        else:
            report["error"] = None
        report["installed_after"] = installed() is not None
    elif mode == "config_authority":
        from meiva.sdk_surface.settings import config_authority

        report["default_lines"] = config_authority().service_field_value(
            "shell_capture_default_lines"
        )
        report["installed_after"] = installed() is not None
    else:
        raise ValueError(f"unknown probe mode: {mode!r}")

    print("REPORT " + json.dumps(report))


if __name__ == "__main__":
    main()
