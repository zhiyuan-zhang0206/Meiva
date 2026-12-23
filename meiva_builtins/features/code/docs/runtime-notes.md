# Runtime state and notes

The host side (`agent_runtime.py`) carries the hooks. The SDK side (`surface.py`) is owned by
the feature's state-access helpers; hooks receive graph state rather
than reading the SDK execution slot. The feature overview owns registration and
the separation from context-file injection.

The hook reads the supplied state through the state handle's view and returns
writes through its delta. Context-file injection runs separately in the exec path.

The project-context reader supplies the current OS user home to the context-file
walker as a required path. The walker uses that path and the repository root
to choose its traversal boundary; it does not read the process home itself.

SDK file, shell, understanding and UI operations resolve their paths against the
logical cwd. Bare Python file operations and subprocess calls retain the
process's startup cwd. Initialization uses the invocation's explicit runtime
identity and distinguishes an absent field from a deliberately persisted value.

An imported or inherited graph state may carry another agent's cwd channel.
Re-homing is limited to the workspaces tree: a repo or checkout the work was
using is kept, because that path is the work's context, not the agent's
identity.

## Context-file discovery

`find_context_files_along_path(target, home=...)` starts at a target directory or
a file's parent. The project-context reader supplies the required user-home path. Among
the repository root and supplied home that are ancestors of the target, the
walker chooses the farthest ancestor. It returns no files if neither boundary
is on that path or the starting directory does not exist. A missing target file
can still discover context from its existing parent.

The walk visits every directory from that boundary through the target's starting
directory, collecting `AGENTS.md` before `CLAUDE.md` at each level. It returns
resolved file paths in that order, removes duplicate resolved paths, and skips
missing context files and directories with those filenames. Global instructions
therefore precede local ones.

For example, a target `/Users/me/proj/sub/foo.py` with repository root
`/Users/me/proj` and supplied home `/Users/me` scans `/Users/me`,
`/Users/me/proj`, then `/Users/me/proj/sub`. The home is the shallower boundary
even though the target also belongs to a repository.
