# Solo Browser Recipes

Load this file only when you need one of these specific workflows.

## 1. Refresh & Reuse Chrome Auth State (Headless)

Capture cookies + localStorage from an active tab in live Chrome (e.g., while logged into the target app):

```bash
unset AGENT_BROWSER_STATE
agent-browser --auto-connect state save ~/.config/agent-browser/app-state.json
```

Use that state headlessly later (even with desktop Chrome closed):

```bash
unset AGENT_BROWSER_STATE
export AGENT_BROWSER_SESSION="$(agent-browser session id --scope worktree --prefix auth)"
agent-browser --state ~/.config/agent-browser/app-state.json open https://app.example.com/
agent-browser snapshot -i -c
agent-browser close
```

## 2. Batch Multiple Actions in One Call

Reduces shell turns for deterministic form fills or multi-step checks:

```bash
agent-browser batch --bail \
  "open https://example.com/login" \
  "wait '#email'" \
  "fill '#email' 'user@example.com'" \
  "click 'button[type=submit]'" \
  "wait --load networkidle" \
  "snapshot -i -c"
```

## 3. Annotated Vision Screenshot (Complex / Canvas UI)

```bash
agent-browser screenshot --annotate /tmp/page-annotated.png
# Inspect the image, then act on refs or coordinates:
agent-browser mouse move 420 310 && agent-browser mouse down && agent-browser mouse up
```

## 4. Reverse-Engineer an App's API via HAR

```bash
agent-browser network har start
agent-browser open https://app.example.com/dashboard && agent-browser wait --load networkidle
agent-browser network har stop /tmp/session.har
```

Parse `/tmp/session.har` locally with `jq` or `python3` instead of dumping huge responses into context.

## 5. Automate Electron Desktop Apps

Launch the Electron app with `--remote-debugging-port=9222`, then connect via CDP:

```bash
agent-browser --cdp 9222 snapshot -i -c
```

For full Electron patterns, run `agent-browser skills get electron`.
