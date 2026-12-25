#!/usr/bin/env bash
# -*- shell-script -*-
# The one way to get a development worktree: creates it, then bootstraps it —
# its own real .venv, the locked install, `pnpm install --frozen-lockfile` for
# ui/web, and the shared git-hook / editable-venv guards.
#
#   bash scripts/setup-worktree.sh <task> [--branch NAME] [--base REF]
#       Create <main clone>/.worktrees/<task> on branch dev/meiva-<task> (or
#       dev/<task> when it already starts with meiva-) off a freshly fetched
#       origin/main, then bootstrap it. Run it from the main clone or from any
#       worktree; the new one always lands under the main clone's .worktrees/.
#   bash scripts/setup-worktree.sh
#       Bootstrap the worktree this script lives in (also how to complete a
#       worktree made by another tool, e.g. Claude Code's own under
#       .claude/worktrees/). Refused in the main clone.
#
# Idempotent: an existing worktree is only re-bootstrapped. On success the last
# stdout line is `worktree ready: <absolute path> (branch <branch>)`; a script
# cannot change its caller's directory, so `cd` there afterwards.
set -euo pipefail

die() { echo "✖ $*" >&2; exit 1; }

TASK="" BRANCH="" BASE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --branch) [ $# -ge 2 ] || die "--branch needs a value"; BRANCH="$2"; shift 2 ;;
    --base) [ $# -ge 2 ] || die "--base needs a value"; BASE="$2"; shift 2 ;;
    -h|--help) sed -n '3,19p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die "unknown option: $1 (usage: setup-worktree.sh [<task> [--branch NAME] [--base REF]])" ;;
    *) [ -z "$TASK" ] || die "unexpected argument: $1 (one <task> only)"; TASK="$1"; shift ;;
  esac
done
if [ -z "$TASK" ] && { [ -n "$BRANCH" ] || [ -n "$BASE" ]; }; then
  die "--branch and --base only apply when creating: give a <task>"
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel)"
REPO_ROOT_PHYS="$(cd -P "$REPO_ROOT" && pwd -P)"
COMMON_DIR="$(git -C "$REPO_ROOT" rev-parse --path-format=absolute --git-common-dir)"
MAIN_ROOT="$(cd -P "$(dirname "$COMMON_DIR")" && pwd -P)"  # physical, as `git worktree list` prints it

# Refuse worktree creation or bootstrapping against the production service checkout
# ($MEIVA_HOME/source or ~/.meiva/source), including symlinks and subdirectories.
# shellcheck source=scripts/hooks/prod-source.sh
. "$SCRIPT_DIR/hooks/prod-source.sh"
if prod_phys="$(prod_source_containing "$MAIN_ROOT")"; then
  die "refusing to run against production source checkout ($MAIN_ROOT is in $prod_phys) — switch to your development clone instead: cd ~/Meiva && bash scripts/setup-worktree.sh ${TASK:-<task>}"
fi
if prod_phys="$(prod_source_containing "$REPO_ROOT_PHYS")"; then
  die "refusing to run inside production source checkout ($REPO_ROOT_PHYS is in $prod_phys) — switch to your development clone instead: cd ~/Meiva && bash scripts/setup-worktree.sh ${TASK:-<task>}"
fi

# A shell that leaked another checkout's venv must never steer uv or the guard.
unset VIRTUAL_ENV

for tool in git uv pnpm python3; do
  command -v "$tool" >/dev/null || die "$tool is not on PATH — install it (or use a login shell) before creating a worktree"
done

# Is $1 a registered worktree of this repository? (awk reads everything: no SIGPIPE under pipefail.)
is_worktree() {
  git -C "$MAIN_ROOT" worktree list --porcelain \
    | awk -v want="worktree $1" '$0 == want { found = 1 } END { exit !found }'
}

# The worktree that has branch $1 checked out, if any.
checked_out_at() {
  git -C "$MAIN_ROOT" worktree list --porcelain \
    | awk -v want="branch refs/heads/$1" '/^worktree /{ path = substr($0, 10) } $0 == want && !seen { print path; seen = 1 }'
}

create_worktree() {
  [[ $TASK =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
    || die "task '$TASK' must be a plain directory name (letters, digits, '.', '_', '-'; no slashes)"
  local wanted_branch="$BRANCH" holder current
  if [ -z "$BRANCH" ]; then
    case "$TASK" in meiva-*) BRANCH="dev/$TASK" ;; *) BRANCH="dev/meiva-$TASK" ;; esac
  fi
  WORKTREE="$MAIN_ROOT/.worktrees/$TASK"

  if is_worktree "$WORKTREE"; then
    [ -d "$WORKTREE" ] || die "$WORKTREE is registered as a worktree but its directory is gone — run: git worktree prune"
    current="$(git -C "$WORKTREE" branch --show-current)"
    if [ -n "$wanted_branch" ] && [ "$current" != "$wanted_branch" ]; then
      die "$WORKTREE already exists on branch '${current:-detached HEAD}', not '$wanted_branch' — pick another <task>, or drop --branch"
    fi
    echo "→ worktree $WORKTREE already exists; bootstrapping it"
    return
  fi
  if [ -e "$WORKTREE" ] || [ -L "$WORKTREE" ]; then
    die "$WORKTREE exists but is not a worktree of this repository — move or delete it, or pick another <task>"
  fi
  if git -C "$MAIN_ROOT" show-ref --verify --quiet "refs/heads/$BRANCH"; then
    holder="$(checked_out_at "$BRANCH")"
    [ -z "$holder" ] || die "branch '$BRANCH' is already checked out at $holder — use that worktree, or pick another <task> / --branch"
    die "branch '$BRANCH' already exists (checked out nowhere) — pick another <task> / --branch, or delete the stale branch first: git branch -d $BRANCH"
  fi

  # meiva:note
  # `--no-prune` is not decoration: this machine enables `fetch.prune` globally (in its Git
  # configuration), and a narrow refspec fetch under prune deletes the remote-tracking refs it did
  # not just fetch —
  # including `origin/main` itself, intermittently (three identical
  # `git fetch origin main:refs/remotes/origin/main` runs left the ref present, missing, present;
  # reproduced in a throwaway clone, same alternation). Every push hook then fails with "requires
  # local origin/main" for a reason no reader of the branch could see.
  #
  # And this fetch is the ONLY thing on a production host's checkout that moves `origin/main` forward: no
  # timer, no cron, nothing else writes that ref. So a branch created here is the moment the
  # local base becomes true, and the pre-push hooks that read `merge-base(origin/main, HEAD)`
  # are only correct until the next merge elsewhere. When you need to know what main actually
  # is right now, ask GitHub (`gh api repos/{owner}/{repo}/commits/main --jq .sha`), not this
  # ref; and when a push fails on someone else's commit, that is the stale base, not your code.
  # `scripts/hooks/prepush-base.sh` refreshes it best-effort for the same reason.
  BASE="${BASE:-origin/main}"
  case "$BASE" in
    origin/*)
      echo "→ fetching $BASE …"
      git -C "$MAIN_ROOT" fetch --quiet --no-prune origin "+refs/heads/${BASE#origin/}:refs/remotes/$BASE" \
        || die "cannot fetch $BASE — check the network, or pass --base with a ref you already have"
      ;;
  esac
  git -C "$MAIN_ROOT" rev-parse --verify --quiet "$BASE^{commit}" >/dev/null \
    || die "base '$BASE' is not a commit in this repository"

  echo "→ creating worktree $WORKTREE (branch $BRANCH from $BASE) …"
  git -C "$MAIN_ROOT" worktree add --no-track -b "$BRANCH" "$WORKTREE" "$BASE"
}

bootstrap() {
  cd "$REPO_ROOT"
  trap 'rc=$?; [ "$rc" -eq 0 ] || echo "✖ bootstrap of $REPO_ROOT stopped (exit $rc): fix the error above, then run \`bash scripts/setup-worktree.sh\` inside it — it resumes where it stopped" >&2' EXIT
  local before branch
  before="$(git status --porcelain)"

  echo "→ shared git hook installation check …"
  # Installation belongs to the main clone's stable venv: all worktrees share
  # hooks, and pre-commit stores the installing interpreter in INSTALL_PYTHON.
  python3 "$SCRIPT_DIR/provision/check_git_hooks.py" --strict

  echo "→ editable venv guard …"
  python3 "$SCRIPT_DIR/host_ops/guard_editable_venv.py" "$REPO_ROOT"

  echo "→ locked Python install …"
  # An older Python can link a SQLite the stores refuse: `.venv` on one is rebuilt, never kept.
  local python
  if [ -x .venv/bin/python ] && ! python3 "$SCRIPT_DIR/provision/project_python.py" --check .venv/bin/python; then
    echo "→ rebuilding .venv on a Python that fits …"
    rm -rf .venv
  fi
  # System `python3` on macOS is 3.9 (no `tomllib`), so before `.venv` exists run the
  # stdlib installer under the interpreter `.venv` gets, in a single uncompiled pass.
  if [ -x .venv/bin/python ]; then
    .venv/bin/python "$REPO_ROOT/meiva_meta_harness/cli/python_install.py" --locked --inexact --no-compile-bytecode --no-offline-export
  else
    python="$(python3 "$SCRIPT_DIR/provision/project_python.py")"
    uv run --no-project --python "$python" \
      python "$REPO_ROOT/meiva_meta_harness/cli/python_install.py" --locked --inexact --no-compile-bytecode --no-offline-export --python "$python"
  fi

  # meiva:note
  # `schedules/` is force-included in the wheel, so the install leaves a real directory copy under
  # site-packages -- and site-packages precedes the editable root on `sys.path`, so that copy wins
  # every import. It is only current at the moment of the install: after that, editing a schedule
  # changes nothing for anything that imports it, and the result is a test run that judges the tree
  # as it was when the worktree was created. That read as a broken change twice (a
  # module the source had exported was "missing"), and only the push showed the truth.
  # Of the force-included entries only `schedules` is a package; the rest are data files.
  #
  # The removal proves itself below: a worktree must import its own source, not the copy the
  # install happened to make.
  rm -rf .venv/lib/python3*/site-packages/schedules

  # `pnpm install --frozen-lockfile`, as CI does: it installs the exact graph
  # `ui/web/pnpm-lock.yaml` pins into a hoisted `node_modules` cloned from the
  # shared content-addressed store (`clonefile(2)` on macOS APFS, hardlinks on
  # Linux) and never rewrites the lockfile.
  echo "→ pnpm install --frozen-lockfile (frontend) …"
  (cd "$REPO_ROOT/ui/web" && pnpm install --frozen-lockfile)

  echo "→ verifying …"
  { [ -d .venv ] && [ ! -L .venv ]; } || die ".venv must be a real directory inside $REPO_ROOT, never a symlink"
  [ -x .venv/bin/python ] || die ".venv/bin/python is missing"
  python3 "$SCRIPT_DIR/provision/project_python.py" --check .venv/bin/python \
    || die ".venv is on a Python this checkout cannot use — delete .venv and rerun"
  # meiva:note
  # The Python-side hooks run the TypeScript analyzer, which loads the frontend dependencies of
  # this checkout; without them every hook fails with a module-not-found stack that reads like a
  # regression in the change being checked.
  [ -d ui/web/node_modules ] \
    || die "ui/web/node_modules is missing after the frontend install — run: (cd ui/web && pnpm install --frozen-lockfile)"
  # meiva:note
  # The check, not the intention: `schedules` must come from this worktree's own source file. Three
  # details are what make the assertion able to fail.
  # * It is an equality, not a prefix: the worktree's `.venv` sits *inside* the worktree, so "the
  #   path starts with the root" is true of the site-packages copy as well.
  # * It names the module file, not the package directory: naming only `schedules/` would accept a
  #   namespace package split across both places.
  # * It runs under `-I`: with the working directory or `PYTHONPATH` on `sys.path`, `import
  #   schedules` finds this tree's source for the wrong reason and passes while the copy the install
  #   left still shadows it for every other entry point.
  # The program is one line because anything that logs the command it ran (`$*`, an shim, a trace)
  # would otherwise record a fragment per line and read as several commands.
  prove='import os, sys, schedules.plans.schedule_identity as m; want = os.path.realpath(os.path.join(sys.argv[1], "schedules/plans/schedule_identity.py")); got = os.path.realpath(m.__file__); sys.exit(0 if got == want else "schedules imports " + got + " instead of " + want)'
  .venv/bin/python -I -c "$prove" "$REPO_ROOT" \
    || die "schedules still imports from outside this worktree — this checkout would run code it no longer holds"
  python3 "$SCRIPT_DIR/host_ops/guard_editable_venv.py" "$REPO_ROOT"
  if [ "$(git status --porcelain)" != "$before" ]; then
    git status --short >&2
    die "bootstrap changed tracked files (a rewritten uv.lock or pnpm-lock.yaml?) — inspect the diff above and report it"
  fi

  branch="$(git branch --show-current)"
  echo "worktree ready: $REPO_ROOT (branch ${branch:-detached HEAD})"
}

if [ -n "$TASK" ]; then
  create_worktree
  # Bootstrap with the new worktree's own copy: this one may be a stale checkout's.
  [ -f "$WORKTREE/scripts/setup-worktree.sh" ] \
    || die "$WORKTREE has no scripts/setup-worktree.sh to bootstrap it with — rebase it onto a newer base"
  exec bash "$WORKTREE/scripts/setup-worktree.sh"
fi
if [ "$REPO_ROOT" = "$MAIN_ROOT" ]; then
  die "$REPO_ROOT is the main clone — pass a <task> to create a worktree (bash scripts/setup-worktree.sh <task>), or run this inside an existing worktree"
fi
bootstrap
