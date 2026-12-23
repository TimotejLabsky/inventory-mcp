#!/bin/sh
# Install the user-level skill into ~/.claude/skills/inventory.
set -eu
DEST="$HOME/.claude/skills/inventory"
mkdir -p "$DEST"
cp "$(dirname "$0")/SKILL.md" "$DEST/SKILL.md"
echo "installed skill to $DEST"
