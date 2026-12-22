#!/usr/bin/env bash
# Make the session-archiver skill available to every agent on this machine (idempotent).
#   ~/.agents/skills  Codex, Cursor, Antigravity (agy), GitHub Copilot
#   ~/.claude/skills  Claude Code
# Only creates or refreshes symlinks; never replaces a real file or folder.
set -euo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)/skills/session-archiver"
rc=0
for dir in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
  dst="$dir/session-archiver"
  if [ -e "$dst" ] && [ ! -L "$dst" ]; then echo "SKIPPED $dst: exists and is not a symlink" >&2; rc=1; continue; fi
  mkdir -p "$dir"; ln -sfn "$SRC" "$dst"; echo "linked $dst"
done
exit $rc
