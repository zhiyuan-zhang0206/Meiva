"""The dedicated profile of the shared headed Chrome (meiva-browser).

The browser daemon runs Chrome against a profile at `$MEIVA_HOME/chrome-profile`, isolated from
the user's daily Chrome. It starts empty and the user signs it in once. An existing profile
directory is never overwritten or cleared.
"""

from __future__ import annotations

import os
from pathlib import Path


# meiva:note
# The agent's dedicated Chrome profile (`<home>/chrome-profile`).
def profile_dir(home: Path) -> Path:
    return home / "chrome-profile"


# meiva:note
# Return a warning for unsafe-looking `Local State`, without reading it.
#
# Chrome owns this file's encrypted metadata. Startup only validates its existence, ordinary read
# permission, and mtime (against `now`, epoch seconds); it never parses, copies, rewrites, or
# deletes it. A warning remains non-fatal because Chrome is the only component that can
# authoritatively interpret its own state.
def validate_local_state(profile: Path, *, now: float) -> str | None:
    local_state = profile / "Local State"
    try:
        metadata = local_state.stat()
    except FileNotFoundError:
        return f"Local State is missing at {local_state}"
    except OSError as exc:
        return f"Local State could not be inspected at {local_state}: {exc}"
    if not metadata.st_mode & 0o444 or not os.access(local_state, os.R_OK):
        return f"Local State is not readable at {local_state}"
    if metadata.st_mtime > now + 300:
        return f"Local State mtime is unexpectedly in the future at {local_state}"
    return None
