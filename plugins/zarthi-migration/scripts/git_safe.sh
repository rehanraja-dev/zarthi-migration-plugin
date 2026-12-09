#!/usr/bin/env bash
# Safe git writes for the zarthi-migration plugin.
#   git_safe.sh branch-check
#   git_safe.sh pr-base-check                              (fetches the current parent and checks ancestry)
#   git_safe.sh status
#   git_safe.sh commit --message-file F -- <paths...>   (paths must be in the active manifest allowlist)
#   git_safe.sh push                                     (needs a granted `push` approval; consumed on success)
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
ZM() { python3 -I "$DIR/zmlib.py" "$@"; }

REPO="$(ZM app-repo)" || exit 2
cd "$REPO" || exit 75

branch_check() {
  local br pat
  br="$(git branch --show-current)"
  pat="$(ZM branch-pattern)" || return 2
  case "$br" in
    ""|development|production|production-baseline|main|master)
      echo "git_safe: refusing on branch '${br:-detached}'" >&2; return 1 ;;
  esac
  base="$(ZM base-ref)"; base="${base#origin/}"
  if [ "$br" = "$base" ]; then echo "git_safe: refusing on base branch '$br'" >&2; return 1; fi
  if ! printf '%s\n' "$br" | grep -Eq -- "$pat"; then
    echo "git_safe: branch '$br' does not match branch_pattern $pat" >&2; return 1
  fi
  echo "branch ok: $br"
}

pr_base_check() {
  local br parent remote_ref
  br="$(git branch --show-current)"
  parent="${br%%--*}"
  if [ -z "$parent" ] || [ "$parent" = "$br" ]; then
    echo "git_safe: could not identify this branch's task parent" >&2
    return 1
  fi
  remote_ref="refs/remotes/origin/$parent"
  git fetch --no-tags origin "+refs/heads/$parent:$remote_ref" || return 75
  if ! git merge-base --is-ancestor "$remote_ref" HEAD; then
    echo "git_safe: $br is not based on the current origin/$parent" >&2
    echo "If the parent was rewritten, cut a new branch and cherry-pick only the migration commits." >&2
    return 1
  fi
  echo "current PR parent: $parent ($(git rev-parse --short "$remote_ref"))"
}

cmd="${1:-}"; [ $# -gt 0 ] && shift
case "$cmd" in
  branch-check)
    branch_check; exit $? ;;
  pr-base-check)
    branch_check >/dev/null || exit 1
    pr_base_check; exit $? ;;
  status)
    echo "branch: $(git branch --show-current)"
    git status --short --untracked-files=all | head -150
    ZM event git_safe_status >/dev/null 2>&1
    exit 0 ;;
  commit)
    msg=""
    while [ $# -gt 0 ]; do
      case "$1" in
        --message-file) msg="${2:-}"; shift 2 ;;
        --) shift; break ;;
        *) echo "usage: git_safe.sh commit --message-file F -- <paths...>" >&2; exit 2 ;;
      esac
    done
    [ -n "$msg" ] && [ -f "$msg" ] && [ $# -gt 0 ] || { echo "usage: git_safe.sh commit --message-file F -- <paths...>" >&2; exit 2; }
    branch_check >/dev/null || exit 1
    ZM attribution-check "$msg" || exit 1
    ZM commit-paths "$@" || exit 1
    pre="$(git diff --cached --name-only)"
    if [ -n "$pre" ]; then
      for f in $pre; do
        found=0; for p in "$@"; do [ "$p" = "$f" ] && found=1; done
        [ $found -eq 1 ] || { echo "git_safe: index already has unrelated staged file $f; unstage it first" >&2; exit 1; }
      done
    fi
    git add -- "$@" || exit 1
    echo "staged:"; git diff --cached --name-only | sed 's/^/  /'
    git commit -q -F "$msg" || exit 1
    echo "committed $(git rev-parse --short HEAD)"
    ZM event git_safe_commit decision=allow >/dev/null 2>&1
    exit 0 ;;
  push)
    branch_check >/dev/null || exit 1
    ZM approval push >/dev/null || exit 77
    pr_base_check || exit $?
    br="$(git branch --show-current)"
    git push -u origin "$br" || exit 75
    ZM approval push --consume >/dev/null
    ZM event git_safe_push decision=allow >/dev/null 2>&1
    echo "pushed $br"
    exit 0 ;;
  -h|--help|"")
    sed -n '2,6p' "$0"; [ -n "$cmd" ] && exit 0 || exit 2 ;;
  *)
    echo "git_safe: unknown subcommand $cmd" >&2; exit 2 ;;
esac
