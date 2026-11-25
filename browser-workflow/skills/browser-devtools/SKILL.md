---
name: browser-devtools
description: >-
  Chrome DevTools inspection, console/error capture, network debugging and
  mocking, HAR recording, performance traces, Core Web Vitals, axe-core
  accessibility audits, and React render profiling via agent-browser CLI (with
  on-demand chrome-devtools-mcp fallback only for Lighthouse, JS heap
  snapshots, or logpoints). Use when debugging web apps, verifying frontend
  fixes, inspecting failing requests, or auditing page performance/a11y.
---

# Browser DevTools (`agent-browser` CLI)

Use `agent-browser` over CDP for frontend debugging without paying always-on MCP schema overhead. Always start with an isolated session (`export AGENT_BROWSER_SESSION="$(agent-browser session id --scope worktree --prefix debug)"`) and run `agent-browser close` when done.

Add `--auto-connect` to any command when debugging a tab already open in live desktop Chrome.

## 1. Console & Runtime Errors

```bash
agent-browser open http://localhost:3000
agent-browser console               # all console logs
agent-browser errors                # uncaught page/JS errors only
agent-browser eval "document.title" # inspect live DOM/window state
```

Pass `--clear` to reset buffers before reproducing an action.

## 2. Network Inspection, Mocking & HAR

```bash
agent-browser network requests --filter "/api/"
agent-browser network har start
# ...trigger UI flow...
agent-browser network har stop /tmp/debug.har

# Stub or block endpoints while testing edge cases:
agent-browser network route "**/api/checkout" --body '{"error":"timeout"}'
agent-browser network route "**/*.png" --abort
agent-browser network unroute "**/api/checkout"
```

## 3. Performance, Traces & Core Web Vitals

```bash
agent-browser vitals http://localhost:3000 --json

# CPU profile & Chrome DevTools trace (loadable in Chrome Performance panel):
agent-browser trace start
agent-browser open http://localhost:3000 && agent-browser wait --load networkidle
agent-browser trace stop /tmp/trace.json

agent-browser profiler start
# ...interact...
agent-browser profiler stop /tmp/profile.cpuprofile
```

## 4. Accessibility Audit (axe-core)

```bash
agent-browser a11y http://localhost:3000 --json
agent-browser a11y --selector "#checkout-form" --tags wcag2a,wcag2aa --json
```

## 5. React Component & Re-Render Profiling

Must pass `--enable react-devtools` on `open`:

```bash
agent-browser open --enable react-devtools http://localhost:3000
agent-browser react tree
agent-browser react inspect <fiber-id>
agent-browser react renders start
# ...trigger interaction...
agent-browser react renders stop --json
agent-browser react suspense --only-dynamic --json
```

## 6. Visual Diffing & Video Capture

```bash
agent-browser diff snapshot
agent-browser diff screenshot --baseline /tmp/before.png
agent-browser record start /tmp/repro.mp4 http://localhost:3000
# ...repro steps...
agent-browser record stop
```

## 7. On-Demand Fallback (`chrome-devtools-mcp`)

Only use `chrome-devtools-mcp` if the task specifically requires **Lighthouse audits**, **V8 JS heap snapshots**, or **Chrome DevTools logpoints** (the three things `agent-browser` does not cover). Run it on demand via CLI/npx instead of keeping it always-on in MCP config:

```bash
npx -y chrome-devtools-mcp@latest --help
```
