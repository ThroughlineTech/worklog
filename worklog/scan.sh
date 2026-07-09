#!/usr/bin/env bash
# scan.sh - runs ON a dev machine (Git Bash on Windows targets, bash on mac) via
#   ssh <target> '<bash> -s -- <SRC_ROOT> <SINCE>' < scan.sh
# and fingerprints every in-window, non-merge commit in every git repo under SRC_ROOT.
#
# Output is a control-char-delimited stream the hub parses (worklog/harvest_git_ssh.py):
#   record separator = 0x1e, field separator = 0x1f, 9 fields per commit:
#     relpath | remote | root | sha | author_email | author_name | authored_iso | committed_iso | subject
# relpath/remote/root are repo-level (repeated per commit) so the hub can derive repo_id
# (remote-first, local:<root> fallback) and resolve/exclude LOCAL-only repos by name.
#
# Purpose: capture commits NOT in the GitHub mirrors (unpushed/local-only) and prove which
# machine holds each sha. Intrinsic requirement on the target: git only. ASCII only.

SRC_ROOT="${1:?usage: scan.sh SRC_ROOT [SINCE]}"
SINCE="${2:-2026-01-01}"

# normalize: drop a trailing slash so relpath stripping is clean
case "$SRC_ROOT" in
  */) SRC_ROOT="${SRC_ROOT%/}" ;;
esac
[ -d "$SRC_ROOT" ] || exit 0

US=$(printf '\037')   # 0x1f field separator
RS=$(printf '\036')   # 0x1e record separator
FMT="${RS}%REPOHDR%${US}%H${US}%ae${US}%an${US}%aI${US}%cI${US}%s"

# Find repos a few levels deep; prune heavy vendor dirs so we do not scan dependencies.
find "$SRC_ROOT" -maxdepth 8 \
     -type d \( -name node_modules -o -name vendor -o -name .venv \) -prune -o \
     -type d -name .git -print 2>/dev/null |
while IFS= read -r gitdir; do
  repo=$(dirname "$gitdir")
  # skip if not a real work tree we can read
  git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 || continue

  remote=$(git -C "$repo" config --get remote.origin.url 2>/dev/null)
  root=$(git -C "$repo" rev-list --max-parents=0 --all 2>/dev/null | sort | head -n1)
  rel="${repo#"$SRC_ROOT"}"
  rel="${rel#/}"

  # repo header (relpath|remote|root) substituted into the format for this repo's commits
  hdr="${rel}${US}${remote}${US}${root}"
  fmt=${FMT/'%REPOHDR%'/$hdr}

  git -C "$repo" log --no-merges --all --since="$SINCE" \
      --pretty="format:${fmt}" 2>/dev/null
done
