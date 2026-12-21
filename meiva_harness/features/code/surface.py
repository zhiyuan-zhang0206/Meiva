"""Project context and skill roots used by the Meiva Harness SDK.

On a file read, project instructions are added to the exec turn's messages.
A direct read marks the file as seen. Compaction resets deduplication, and
oversized files are bounded to the exec output budget.
"""

from __future__ import annotations

import hashlib

__description__ = "Meiva Code conventions — maintains cwd and auto-injects project AGENTS.md / CLAUDE.md (walking up from meiva.files.read paths)"

from pathlib import Path

from base.log import logger
from meiva.sdk_surface import process_context
from meiva.sdk_surface.agent_identity import require_agent_id
from meiva.sdk_surface.installation import SdkSurface
from meiva.support.packages.skills import project_skill_roots

from ._state_access import read_state, update_state
from ._walk import find_context_files_along_path


# ── project-local skill source ───────────────────────────────────────────
# Contribute the working repo's project-skill folders (resolved from cwd at
# scan time) so they surface under `meiva.skills.*` like any other skill. The
# scan runs on every lookup AND once at the system-prompt build, where state
# is not yet bound (cwd still default) — there we contribute nothing.
def _project_skill_source() -> list[Path]:
    if not process_context.in_exec_turn():
        return []
    from meiva import cwd

    return project_skill_roots(cwd.get())


def _process_context_file(
    ctx_file: Path,
    target: Path,
    *,
    injected: set[str],
    hashes: set[str],
    max_chars: int,
) -> bool:
    """Process one candidate context file for auto-injection.

    Returns True when the caller should continue to the next candidate
    (file was handled: injected, skipped via dedup, or errored).
    Returns False when the file was not a context file (should not happen).
    """
    # Agent-runtime half only: reachable when a live state slot exists
    # (a stateful child / the agent process), so these imports stay off the
    # surface boot.
    from meiva.sdk_surface import process_context
    from meiva.sdk_surface import settings as sdk_settings
    from meiva_harness.agent.graph.exec.output import overflow_dir, truncate_both_ends
    from meiva_harness.agent.messages import NoteTag, harness_note_message

    ctx_file_str = str(ctx_file)
    if ctx_file_str in injected:
        return True
    # Primary-path check: if the target read is this context file itself,
    # the content reaches the agent via the return value — do not auto-inject.
    # Still mark into injected to prevent a later sibling read from injecting,
    # and hash the content so a same-content copy from another path is also blocked.
    try:
        is_target = ctx_file.samefile(target)
    except OSError:
        is_target = False
    if is_target:
        injected.add(ctx_file_str)
        try:
            target_content = ctx_file.read_text(encoding="utf-8")
        except (PermissionError, FileNotFoundError, UnicodeDecodeError):
            return True
        hashes.add(hashlib.sha256(target_content.encode()).hexdigest())
        return True
    try:
        content = ctx_file.read_text(encoding="utf-8")
    except (PermissionError, FileNotFoundError) as e:
        logger.warning("[meiva_code] skip context file {p}: {e}", p=ctx_file, e=e)
        return True
    except UnicodeDecodeError as e:
        logger.warning("[meiva_code] context file {p} is not utf-8: {e}", p=ctx_file, e=e)
        return True
    # Skip empty files — no content to surface to the agent.
    if not content.strip():
        return True
    # Hash-based dedup: same content from a different path must not be
    # injected twice (the worktree vs main-repo AGENTS.md case).
    content_hash = hashlib.sha256(content.encode()).hexdigest()
    if content_hash in hashes:
        injected.add(ctx_file_str)
        return True
    # Deliver the context file as a system note in THIS exec's messages
    # delta (in-memory — no side-channel file). Oversized content is
    # truncated head+tail with the full text archived to the workspace
    # .exec_output/ ring, same logic as the exec node's output overflow
    # (files only for archiving / oversized
    # content); the archive path rides in the injected note.
    note_body = content
    if len(note_body) > max_chars:
        clock = sdk_settings.clock()
        note_body = truncate_both_ends(
            note_body,
            max_chars,
            archive_dir=overflow_dir(
                require_agent_id(), home=process_context.current_context().require_meiva_home()
            ),
            now=clock.now().astimezone(clock.explicit_zone()),
        )
    inputs = sdk_settings.timestamp_policy()
    now = inputs.require_now()
    update_state(
        {
            "messages": [
                harness_note_message(
                    content=note_body,
                    heading=f"Project {ctx_file.name} from {ctx_file_str}",
                    tag=NoteTag.CONTEXT,
                    picked_up_at=now,
                    created_at=now,
                    inputs=inputs,
                )
            ]
        }
    )
    hashes.add(content_hash)
    injected.add(ctx_file_str)
    return True


def _read_project_context(path: Path) -> None:
    candidates = find_context_files_along_path(
        path, home=process_context.current_context().require_user_home()
    )

    # 3. Lazy compact reset: each successful compaction bumps compact.version.
    # Compare against the bookmark; if the version advanced,
    # clear injected_paths — the corresponding context-file content in messages
    # has been replaced by a summary and needs to be re-surfaced to the agent.
    # compact is a built-in BaseAgentState sub-state (always present), so read
    # it directly — a missing value is a real bug, not a default-to-0 case.
    from meiva_harness.agent.state import compact_version

    current = read_state()
    compact_v = compact_version()
    if compact_v > current.last_seen_compact:
        injected: set[str] = set()
        hashes: set[str] = set()
        new_bookmark = compact_v
    else:
        injected = set(current.injected_paths)
        hashes = set(current.injected_hashes)
        new_bookmark = current.last_seen_compact

    # 4. Inject / mark walk results. For multiple reads in the same turn,
    # read_state() reflects values updated earlier (update_state
    # synchronously mutates the meiva.state working copy); no extra cache needed.
    from meiva.sdk_surface import settings as sdk_settings

    raw_max: object = sdk_settings.agent_setting("exec_output_max_chars")
    max_chars = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 0
    for ctx_file in candidates:
        _process_context_file(ctx_file, path, injected=injected, hashes=hashes, max_chars=max_chars)

    # 5. Commit state. injected_paths has no reducer, so it follows
    # last-value semantics — this reader is the sole writer, so just pass the
    # full new set.
    update_dict: dict[str, object] = {}
    if injected != current.injected_paths:
        update_dict["injected_paths"] = injected
    if hashes != current.injected_hashes:
        update_dict["injected_hashes"] = hashes
    if new_bookmark != current.last_seen_compact:
        update_dict["last_seen_compact"] = new_bookmark
    if update_dict:
        update_state(update_dict)


def surface() -> SdkSurface:
    """What this feature adds to the SDK of an exec child."""
    return SdkSurface(
        read_project_context=_read_project_context,
        skill_sources=(_project_skill_source,),
    )
