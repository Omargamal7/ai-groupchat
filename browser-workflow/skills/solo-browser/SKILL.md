---
name: solo-browser
description: >-
  Fast, zero-MCP browser automation and web inspection using the agent-browser
  CLI across headless Chrome, live logged-in Chrome (--auto-connect), headed
  isolated Chrome, and saved auth states. Use whenever browsing web pages,
  filling forms, clicking UI elements, extracting structured data, capturing
  screenshots, or interacting with logged-in web apps.
---

# Solo Browser (`agent-browser` CLI)

Use `/usr/bin/agent-browser` as the sole browser bridge. Do not load browser MCP servers or vendor extensions (`claude-in-chrome`, OpenAI Chrome plugin) unless explicitly asked.

## 1. Mandatory Session Hygiene

Always isolate your session first so parallel agents do not hijack tabs:

```bash
unset AGENT_BROWSER_STATE
export AGENT_BROWSER_SESSION="$(agent-browser session id --scope worktree --prefix task)"
```

Always finish with `agent-browser close` when done (for `--auto-connect`, `close` detaches without killing the user's Chrome). Never delete saved login files in `~/.config/agent-browser/`.

## 2. Pick the Right Mode

| Situation | Command Prefix | Notes |
| :--- | :--- | :--- |
| **Default** (fast, isolated, public sites, local dev) | `agent-browser open <url>` | Headless Chrome (~1s cold start). |
| **Live logged-in Chrome** (active logins, 2FA, anti-bot/Cloudflare sites, GUI debugging) | `agent-browser --auto-connect open <url>` | Attaches via `chrome://inspect/#remote-debugging`. Chrome must be running. |
| **Visible isolated window** (watch actions without touching user profile) | `agent-browser --headed open <url>` | Clean throwaway GUI window. |
| **Headless with saved Chrome logins** (desktop Chrome closed / background jobs) | `agent-browser --state ~/.config/agent-browser/auth.json open <url>` | Refresh state anytime via `agent-browser --auto-connect state save <file>`. |

## 3. Token-Efficient Interaction Loop

1. **Open & check for WebMCP:** If `open` reports page WebMCP tools matching the task, inspect one with `agent-browser webmcp list <tool> --json` and invoke via `webmcp invoke`.
2. **Compact interactive snapshot:**
   ```bash
   agent-browser open <url> && agent-browser snapshot -i -c
   ```
3. **Act on `@eN` refs & chain commands** (persistent daemon keeps state across chained calls):
   ```bash
   agent-browser fill @e3 "query" && agent-browser click @e4 && agent-browser wait --load networkidle
   ```
4. **Use delta snapshots after the first turn** to cut repeated token output:
   ```bash
   agent-browser snapshot -i -c --delta
   ```
   Use `--full` only if refs drift or the layout changes completely.
5. **Quick text reading (no refs needed):** `agent-browser read <url>` or `agent-browser get text main`.

## 4. Handling Common Obstacles

- **Bot check / HTTP2 error / Cloudflare in headless:** Do not spoof headers or bypass CAPTCHAs. Switch to `agent-browser --auto-connect` on the user's real Chrome; if a CAPTCHA/human gate appears, stop and ask the user to complete it in the visible window.
- **Canvas / non-DOM UI:** Use `agent-browser screenshot --annotate /tmp/view.png` (numbered element overlays) and `agent-browser mouse move <x> <y>` / `mouse down` / `mouse up`.
- **Stale auth state in headless:** Refresh from live Chrome with `agent-browser --auto-connect state save ~/.config/agent-browser/<name>.json`.
- **Slow SPAs:** Wait explicitly (`agent-browser wait --text "..."` or `agent-browser wait "#selector"`) instead of blind sleeps.

## 5. Deep References (Load Only When Needed)

- Local recipes (auth state, HAR/API capture, batching, Electron apps): [references/recipes.md](./references/recipes.md)
- Exhaustive version-matched CLI flags: run `agent-browser skills get core --full`
- Specialized built-in guides: `agent-browser skills list` (`electron`, `dogfood`, `derive-client`, `webmcp-gen`)
