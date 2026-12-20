#!/usr/bin/env bash
set -euo pipefail

# Installs the Room for every AI CLI on this device. Safe to run again after an update.
#   ./install.sh            install
#   ./install.sh --dry-run  show what it would do
#
# It writes only these: ~/.local/bin/aigc-room, the `room-voice` agent for Antigravity, and the `aigc-room`
# skill (one copy in ~/.agents/skills, linked into Claude Code, Codex and Antigravity).

DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN="$HOME/.local/bin/aigc-room"
AGENT="$HOME/.gemini/config/agents/room-voice/agent.md"
SKILL="$HOME/.agents/skills/aigc-room"
SH="$(command -v sh)"
PY="$(command -v python3)" || { echo "python3 is required." >&2; exit 1; }

if [[ "$BIN" == *[[:space:]\(\)]* ]]; then
  echo "Your home folder has a space or bracket in its path, which Antigravity's permission rules can't match." >&2
  exit 1
fi

# write_file <path> <mode>: content from stdin, replaced in one step
write_file() {
  if [[ "$DRY_RUN" -eq 1 ]]; then cat >/dev/null; echo "[dry-run] write $1"; return; fi
  mkdir -p "$(dirname "$1")"
  cat > "$1.new" && chmod "$2" "$1.new" && mv -f "$1.new" "$1"
  echo "    $1"
}

fill() { sed "s|@AIGC_ROOM@|$BIN|g" "$1"; }

echo "==> Command"
# A wrapper with full paths: Termux has no /usr/bin/env, and an app's shell may not have python3 on PATH.
write_file "$BIN" 755 <<WRAP
#!$SH
exec "$PY" "$DIR/aigc_room.py" "\$@"
WRAP

echo "==> Voice assistant (Antigravity)"
fill "$DIR/agents/agy/room-voice/agent.md" | write_file "$AGENT" 644

echo "==> Skill (Claude Code, Codex, Antigravity)"
fill "$DIR/skills/aigc-room/SKILL.md" | write_file "$SKILL/SKILL.md" 644
for target in "$HOME/.claude/skills" "$HOME/.codex/skills" "$HOME/.gemini/skills" "$HOME/.gemini/config/skills"; do
  link="$target/aigc-room"
  if [[ -e "$link" && ! -L "$link" ]]; then
    echo "    skipped $link: it exists and isn't a link"
  elif [[ "$DRY_RUN" -eq 1 ]]; then
    echo "[dry-run] link $link -> $SKILL"
  else
    mkdir -p "$target" && ln -sfn "$SKILL" "$link" && echo "    $link"
  fi
done

[[ "$DRY_RUN" -eq 1 ]] && exit 0
echo "==> Check"
command -v agy >/dev/null 2>&1 || [[ -x "$HOME/.local/bin/agy" ]] || echo "    agy not found: the voice assistant needs it, the Room doesn't"
"$BIN" status 2>&1 | sed 's/^/    /' || true
cat <<DONE

Done.
  Talk:                     $BIN voice      then press F6
  Any AI with a shell here: tell it to run  $BIN guide
DONE
