#!/usr/bin/env bash
set -euo pipefail

# Idempotent installer for the solo agent-browser CLI workflow across:
#   - Antigravity / Gemini CLI (~/.gemini/)
#   - Claude Code (~/.claude/)
#   - Codex CLI (~/.codex/)
#
# Usage:
#   ./install.sh            # Install skills (symlinked from ~/.agents/skills) + native agents
#   ./install.sh --dry-run  # Preview actions without modifying files

DRY_RUN=0
if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CANONICAL_SKILLS="$HOME/.agents/skills"

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

link_skill() {
  local skill="$1"
  local target_dir="$2"
  run mkdir -p "$target_dir"
  run ln -sfn "$CANONICAL_SKILLS/$skill" "$target_dir/$skill"
}

echo "==> 1. Installing shared skills into $CANONICAL_SKILLS"
run mkdir -p "$CANONICAL_SKILLS"
for skill_path in "$SCRIPT_DIR"/skills/*; do
  [[ -d "$skill_path" ]] || continue
  skill="$(basename "$skill_path")"
  run rm -rf "$CANONICAL_SKILLS/$skill"
  run cp -a "$skill_path" "$CANONICAL_SKILLS/$skill"

  # Symlink into all 3 CLI skill discovery directories
  link_skill "$skill" "$HOME/.claude/skills"
  link_skill "$skill" "$HOME/.codex/skills"
  link_skill "$skill" "$HOME/.gemini/skills"
  link_skill "$skill" "$HOME/.gemini/config/skills"
  echo "    installed & linked skill: $skill"
done

echo "==> 2. Installing native browser-ops agent per CLI"

# Antigravity (~/.gemini/config/agents/browser-ops/agent.md)
run mkdir -p "$HOME/.gemini/config/agents/browser-ops"
run cp -f "$SCRIPT_DIR/agents/agy/browser-ops/agent.md" \
          "$HOME/.gemini/config/agents/browser-ops/agent.md"
echo "    Antigravity: ~/.gemini/config/agents/browser-ops/agent.md"

# Claude Code (~/.claude/agents/browser-ops.md)
run mkdir -p "$HOME/.claude/agents"
run cp -f "$SCRIPT_DIR/agents/claude/browser-ops.md" \
          "$HOME/.claude/agents/browser-ops.md"
echo "    Claude Code: ~/.claude/agents/browser-ops.md"

# Codex CLI (~/.codex/agents/browser-ops.toml)
run mkdir -p "$HOME/.codex/agents"
run cp -f "$SCRIPT_DIR/agents/codex/browser-ops.toml" \
          "$HOME/.codex/agents/browser-ops.toml"
echo "    Codex CLI:   ~/.codex/agents/browser-ops.toml"

echo "==> 3. Checking prerequisites"
if command -v agent-browser >/dev/null 2>&1; then
  echo "    agent-browser: $(agent-browser --version 2>&1 | head -n1)"
else
  echo "    WARN: agent-browser not found on PATH. Install via: npm i -g agent-browser && agent-browser install"
fi

cat <<'EOF'

Done!
- Skills available in Antigravity, Claude Code, and Codex: solo-browser, browser-devtools
- Dedicated subagent available in each CLI: browser-ops
- Global rule snippet (if not already in ~/.gemini/GEMINI.md, ~/.claude/CLAUDE.md, ~/.codex/AGENTS.md):
    browser-workflow/rules/browser-solo-bridge.md
EOF
