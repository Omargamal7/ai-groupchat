# AI Group Chat — on your own subscriptions

One chat thread with you, **GPT**, **Gemini** and **Claude**. They take turns and read each other's replies. Every model runs on the plan you already pay for, with no API keys:

| In the chat | Engine (official CLI) | Signed in with |
|---|---|---|
| GPT | OpenAI Codex CLI: `codex exec` | your ChatGPT plan |
| Gemini | Google Antigravity CLI: `agy -p` | your Google AI Pro account |
| Claude | Claude Code: `claude -p` | your Claude plan |

The app is a normal chat page in your browser (phone or laptop). The CLIs are only the engine underneath.

## Normal vs CLI mode (per thread, per AI)

Use the **Normal | CLI** switch above the message box to flip the whole thread, or set each AI separately in its picker.

| | **Normal**: chat assistant, like the web/desktop apps | **CLI**: coding agent, as the CLI ships it |
|---|---|---|
| GPT (Codex) | Codex's built-in coding-agent instructions are replaced with a chat-assistant prompt (`model_instructions_file`). Optional live web search. | Codex's own prompt. Read-only sandbox in the thread's folder. |
| Gemini (agy) | Runs as the custom agent `groupchat-normal` (`~/.ai-groupchat/workdir/.agents/agents/`), whose system prompt is a chat assistant. If your `agy` build doesn't pick the agent up, it falls back to the default agent. | Antigravity's default agent in the thread's folder. Tool actions that need approval are refused. |
| Claude (Claude Code) | `--system-prompt` fully replaces Claude Code's prompt. Tools are limited to `WebSearch`/`WebFetch`, or none. | Claude Code's own prompt with the group-chat rules appended. `--permission-mode dontAsk`, in the thread's folder. |

**Folder (CLI mode):** each thread can point CLI-mode agents at a folder, for example a repo you want them to discuss. They can read it but not change it. Blank means an empty sandbox folder.

**Normal is close to the web apps, not identical.** chatgpt.com, the Gemini app and claude.ai add their own hidden system prompts, memory, and tools (image generation, canvases, uploads) that no CLI exposes. Driving those web apps with automation isn't an option. OpenAI's Terms of Use forbid automatically or programmatically extracting Output. Anthropic does not permit third-party apps to route requests through Free/Pro/Max credentials. Both sources are listed below.

## Per-thread lineup

Tap a name above the message box to set, **for this thread only**:
- **mode**: Normal or CLI (see above), plus web search for GPT and Claude
- whether that AI is in the thread
- **model / version**: GPT's list comes from `codex debug models`, Gemini's from `agy models`, and Claude's from the documented `--model` aliases plus pinned full names. "Custom…" accepts any id the CLI takes.
- **reasoning effort**, using the levels each CLI accepts
- **speaking order**

A new thread starts with the current thread's lineup. Old threads keep their own.

Other controls:
- `@gpt` / `@gemini` / `@claude` / `@all` decides who answers one message.
- **Keep discussing** gives the AIs another round to answer each other. Any of them can reply `PASS`.
- Settings → **Sequential** (each AI reads the replies before it) or **Parallel** (faster, independent answers).
- Export a thread as Markdown. Threads are saved in `~/.ai-groupchat/chats/`.

## Setup (MacBook, Arch Linux)

```bash
# 1) Install the CLIs (skip what you already have — Codex is already at /usr/bin/codex)
sudo npm i -g @openai/codex @anthropic-ai/claude-code
curl -fsSL https://antigravity.google/cli/install.sh | bash     # installs ~/.local/bin/agy

# 2) Unpack the app
unzip ~/Downloads/ai-groupchat.zip -d ~

# 3) Sign in once with each subscription, from the app's working folder
mkdir -p ~/.ai-groupchat/workdir && cd ~/.ai-groupchat/workdir
codex                 # choose "Sign in with ChatGPT", then exit
claude auth login     # sign in with the Claude account that has your plan
agy                   # sign in with your Google AI Pro account, then exit

# 4) Run it
python3 ~/ai-groupchat/groupchat.py --open
```

To use it from your phone on the same Wi-Fi:

```bash
python3 ~/ai-groupchat/groupchat.py --host 0.0.0.0
```

The terminal prints a link like `http://192.168.x.x:8765/?t=…`. Open it on the phone. The `?t=` token is required for every API call. To revoke old links, rotate it with `--new-token`.

Settings → **CLIs & sign-in** shows the path, version and sign-in state of each CLI (`codex login status`, `claude auth status`).

## How it keeps you on the subscription

- Before launching each CLI, the app removes API-key environment variables (`OPENAI_API_KEY`, `CODEX_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, …). That way each CLI uses the account you signed in with. Claude's `--bare` mode is never used, because it ignores subscription logins and requires an API key.
- Nothing can change your files. Normal mode runs in an empty folder (`~/.ai-groupchat/workdir`). CLI mode runs in the thread's folder, read-only:
  - Codex always uses its read-only sandbox
  - Claude in Normal mode gets only the web tools (or none); in CLI mode, `dontAsk` refuses anything that would need permission
  - `agy` never gets `--dangerously-skip-permissions`
- `agy` gets its stdin closed. Older builds could hang in print mode with an open stdin pipe (antigravity-cli issue #76).
- Each AI is the **unmodified official CLI, signed in by you, on your own machine**. Claude Code's legal page says Anthropic does not permit third-party apps to route requests through Free/Pro/Max credentials, and that this does not prevent an end user from signing in to the unmodified Claude Code binary with their own subscription. The same page notes that Pro/Max usage limits assume ordinary, individual use. Keep this app personal: don't host it for other people on your logins. Source: code.claude.com/docs/en/legal-and-compliance

## What draws on which allowance (official sources, checked Nov 2026)

- **ChatGPT:** Codex usage draws from your plan's Codex allowance, a pool shared with ChatGPT Work and some other agent features. Your regular ChatGPT chat limits are separate. Source: help.openai.com/en/articles/11369540
- **Google AI Pro:** since **June 18, 2026**, Gemini CLI no longer serves AI Pro accounts. Antigravity CLI is the replacement. Source: developers.googleblog.com, "Transitioning Gemini CLI to Antigravity CLI"
- **Claude:** per the help-center note dated Oct 7, 2026, `claude -p` still draws from your subscription limits when you're signed in with your plan. The separate "Agent SDK credit" announced for June 15 was paused. Claude Code's docs say **Fable** usage can bill to usage credits instead of plan limits, so pick Opus/Sonnet/Haiku to stay inside the plan. Sources: support.claude.com/en/articles/15036540, code.claude.com/docs/en/model-config

## More sources & notes

- OpenAI Terms of Use (programmatic extraction of Output): openai.com/policies/terms-of-use
- Codex config keys used (`model_instructions_file`, `web_search`, `model_reasoning_effort`): developers.openai.com/codex/config-sample
- Antigravity custom agents and headless flags (`--agent`, `--effort`, `--output-format json`): antigravity.google/docs/subagents?tab=cli and antigravity.google/docs/cli/headless
- Claude Code tool names and permissions (`WebSearch`, `WebFetch`): code.claude.com/docs/en/tools-reference
- Each AI receives the newest ~16,000 characters of the thread (`history_chars` in `~/.ai-groupchat/config.json`).
- Python 3.9+ with the standard library only; there's nothing to `pip install`. Tested on Linux with the real Codex and Claude Code CLIs plus stand-in CLIs. Windows and macOS are untested.
