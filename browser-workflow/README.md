# Solo Browser Workflow (`agent-browser` CLI)

A lightweight, zero-MCP-overhead browser automation and DevTools workflow shared across **Antigravity (`agy`)**, **Claude Code (`claude`)**, and **Codex (`codex`)**.

Instead of running vendor-specific browser extensions (`claude-in-chrome`, OpenAI Chrome plugin) or paying ~6.5k–20k tokens per turn for always-on browser MCP schemas, every CLI drives Chrome through one local CLI bridge: **`agent-browser`**.

## Why This Architecture

| Concern | Always-on Browser MCP / Extensions | This Workflow (`agent-browser` CLI + Skills + `browser-ops`) |
| :--- | :--- | :--- |
| **Upfront token cost** | ~6.5k–20.4k tokens of tool schemas every session | **0 tokens** until a skill or subagent is invoked |
| **Cross-CLI parity** | Separate Anthropic / OpenAI extensions or duplicated MCP configs | **One bridge** across `agy`, `claude`, `codex`, and shell scripts |
| **Headless ↔ Live GUI Chrome** | Fixed at MCP startup (`--headless` vs `--autoConnect` conflict) or GUI-only | **Dynamic per command** (`open`, `--auto-connect`, `--headed`, `--state`) |
| **Context cleanliness** | Raw DOM/snapshot chatter fills the main chat | Offloaded to isolated **`browser-ops`** subagent |

## What's Included

```text
browser-workflow/
├── install.sh                                   # Idempotent cross-CLI installer
├── rules/browser-solo-bridge.md                 # Concise global rule block
├── skills/
│   ├── solo-browser/
│   │   ├── SKILL.md                             # Core 4-mode navigation, refs, session hygiene
│   │   └── references/recipes.md                # Auth state, batching, HAR, annotated vision, Electron
│   └── browser-devtools/
│       └── SKILL.md                             # Console, network/mocking, traces, vitals, a11y, React + on-demand fallback
└── agents/
    ├── agy/browser-ops/agent.md                 # Antigravity custom agent (mainAgent + subagent)
    ├── claude/browser-ops.md                    # Claude Code custom subagent
    └── codex/browser-ops.toml                   # Codex CLI custom agent role
```

## Quick Install

```bash
chmod +x browser-workflow/install.sh
./browser-workflow/install.sh
```

The installer copies the canonical skills into `~/.agents/skills/` and symlinks them into:
- `~/.gemini/skills/` & `~/.gemini/config/skills/` (Antigravity / Gemini CLI)
- `~/.claude/skills/` (Claude Code)
- `~/.codex/skills/` (Codex CLI)

And installs the native `browser-ops` agent definition for each CLI:
- `~/.gemini/config/agents/browser-ops/agent.md`
- `~/.claude/agents/browser-ops.md`
- `~/.codex/agents/browser-ops.toml`

## Modes at a Glance

```bash
# Always isolate concurrent runs
export AGENT_BROWSER_SESSION="$(agent-browser session id --scope worktree --prefix task)"

# 1. Headless (default — fast, isolated)
agent-browser open https://example.com && agent-browser snapshot -i -c

# 2. Live logged-in Chrome GUI (requires chrome://inspect/#remote-debugging enabled once)
agent-browser --auto-connect open https://app.example.com

# 3. Visible isolated Chrome window
agent-browser --headed open http://localhost:3000

# 4. Headless with saved Chrome auth (works even when Chrome is closed)
agent-browser --auto-connect state save ~/.config/agent-browser/auth.json
agent-browser --state ~/.config/agent-browser/auth.json open https://app.example.com

agent-browser close
```

## Using the `browser-ops` Agent

- **Antigravity:** `agy --agent browser-ops` (or let the main agent delegate via `invoke_subagent`)
- **Claude Code:** `claude --agent browser-ops` (or automatic subagent delegation)
- **Codex:** spawns `browser-ops` from `~/.codex/agents/browser-ops.toml`

## Rare Fallback

Only **Lighthouse audits**, **V8 JS heap snapshots**, and **Chrome logpoints** require `chrome-devtools-mcp` — invoke `npx -y chrome-devtools-mcp@latest` on demand rather than keeping it always-on in MCP config.
