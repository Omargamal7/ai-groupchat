## Browser Automation (Solo Bridge)
- Use the **`agent-browser` CLI** (`/usr/bin/agent-browser`) as the sole browser bridge for browsing, UI automation, and Chrome DevTools inspection (`console`, `errors`, `network`, `har`, `trace`, `profiler`, `vitals`, `a11y`, screenshots). Do not use vendor browser extensions (`claude-in-chrome`, OpenAI Chrome plugin) unless explicitly asked.
- For multi-step browsing, scraping, or debugging, delegate to the **`browser-ops`** agent (or activate the `solo-browser` / `browser-devtools` skills) so noisy snapshots stay out of the main context.
- Isolate concurrent sessions with `export AGENT_BROWSER_SESSION="$(agent-browser session id --scope worktree --prefix task)"` and run `agent-browser close` when done.
- **Modes:**
  - **Headless (default, fast/isolated):** `agent-browser open <url>` → `agent-browser snapshot -i -c` → act on `@eN` refs.
  - **Live Chrome GUI (active logins, DevTools GUI, or sites blocking headless):** `agent-browser --auto-connect open <url>` (connects to running Chrome via `chrome://inspect/#remote-debugging`).
  - **Visible isolated Chrome:** `agent-browser --headed open <url>`.
  - **Headless with saved auth (Chrome closed):** pass `--state ~/.config/agent-browser/auth.json` (or `toddle-state.json`); refresh via `agent-browser --auto-connect state save <file>`. Never delete saved login/state files.
- Only invoke `npx -y chrome-devtools-mcp@latest` on demand if specifically asked for Lighthouse audits, JS heap snapshots, or Chrome logpoints.
