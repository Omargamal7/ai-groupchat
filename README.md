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

| | **Normal**: chat assistant, like the web/desktop apps | **CLI**: coding agent with **read-only** access to a folder |
|---|---|---|
| GPT (Codex) | Codex's built-in coding-agent instructions are replaced with a chat-assistant prompt (`model_instructions_file`). Optional live web search. | Codex's own prompt, in its read-only sandbox in the thread's folder. On Termux the sandbox also blocks read commands, so Codex can't inspect the folder there. |
| Gemini (agy) | Custom agent `groupchat-normal` with only `search_web`, `read_url_content` and `view_file`. | Custom agent `groupchat-cli` with only `view_file`, `list_dir`, `grep_search`, `find_by_name`, `search_web` and `read_url_content`. |
| Claude (Claude Code) | `--system-prompt` fully replaces Claude Code's prompt. Tools: `WebSearch`/`WebFetch` (or none), plus `Read` when files are attached. | Claude Code's own prompt with the group-chat rules appended. Tools: `Read`, `Grep`, `Glob` (+ web). |

**Folder (CLI mode):** each thread can point CLI-mode agents at a folder, for example a repo you want them to discuss. They can read it but not change it. Blank means an empty sandbox folder.

**Normal is close to the web apps, not identical.** chatgpt.com, the Gemini app and claude.ai add their own hidden system prompts, memory, and tools (image generation, canvases, uploads) that no CLI exposes. Driving those web apps with automation isn't an option. OpenAI's Terms of Use forbid automatically or programmatically extracting Output. Anthropic does not permit third-party apps to route requests through Free/Pro/Max credentials. Both sources are listed below.

## Streaming, Stop, and attachments (v1.3)

- **Streaming:** Claude and Gemini stream their replies word by word. Codex's `--json` output carries only finished messages, so GPT shows its live steps ("thinking", "searching the web") and then its full reply.
- **Stop** ends the current replies. Whatever had already streamed is kept and marked "stopped".
- **Attachments:** tap **+**, paste, or drag and drop images, PDFs, or text/code files: up to 6 per message, 25 MB each. They're saved under `~/.ai-groupchat/uploads/<thread>/`, and how each AI gets them:

| | Images | PDFs | Text/code files |
|---|---|---|---|
| GPT | passed with `codex exec -i` | extracted text pasted in (needs `pdftotext`) | pasted in |
| Gemini | opens it with `view_file` (folder added with `--add-dir`) | extracted text pasted in | pasted in |
| Claude | opens it with `Read`, which shows images (`--add-dir`) | `Read`, plus extracted text | pasted in |

Install `pdftotext` with `pkg install poppler` (Termux) or `sudo pacman -S poppler` (Arch).

## Per-thread lineup

Tap a name above the message box to set, **for this thread only**:
- **mode**: Normal or CLI (see above), plus web search for GPT and Claude
- whether that AI is in the thread
- **model / version**: GPT's list comes from `codex debug models`, Gemini's from `agy models`, and Claude's from the documented `--model` aliases plus pinned full names. "Custom…" accepts any id the CLI takes.
- **reasoning effort**, using the levels each CLI accepts
- **speaking order**

A new thread starts with the current thread's lineup. Old threads keep their own.

Other controls:
- `@gpt` / `@gemini` / `@claude` / `@seat-…` / `@all` (with an inline `@` mention picker in direct/group chat) decides who answers one message.
- **Keep discussing** gives the AIs another round to answer each other. Any of them can reply `PASS`.
- Settings → **Sequential** (each AI reads the replies before it) or **Parallel** (faster, independent answers).
- Export a thread as Markdown. Threads are saved in `~/.ai-groupchat/chats/`.

### Arabic Transcriber audit

The Gemini Arabic Auditor uses a separate 120-second inactivity limit and a
20-minute absolute cap per attempt. Streamed text, thinking and tool activity
renew the inactivity deadline. Six consecutive identical completed tool calls
with the same reported parameters stop the attempt. A timeout triggers one
fresh retry per round using the same seat and model. Partial output stays in
the error message. Stop, Skip and loop detection do not trigger a retry.

The Judge needs a DRAFT and a completed CORRECTIONS section in the current
round. An incomplete audit leaves the draft in chat and blocks automatic
final export, including export of a previous round. Other seats keep the
configured per-reply timeout.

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
- **In the default Read-only mode, no AI can change your files or run commands** (enabling per-thread **Full access** explicitly lifts these restrictions for native CLIs). Read-only mode is enforced per CLI, not just asked for in the prompt:
  - **Codex:** always `--sandbox read-only`. Tested on Termux: a write attempt got "Permission denied".
  - **Claude:** an explicit `--tools` whitelist with no `Bash`, `Edit` or `Write`, plus `--permission-mode dontAsk`.
  - **Gemini:** your own `agy` settings can auto-approve everything (`toolPermission: always-proceed`), so prompts and permission flags aren't enough. The app runs Gemini as one of two custom agents whose frontmatter `tools:` whitelist holds only read and search tools. It writes these agents to `~/.gemini/config/agents/groupchat-normal/` and `groupchat-cli/`. Tested on agy 1.3.0 with always-proceed settings: told to use `write_to_file`, the agent reported it had no such tool and created nothing.
  - **Gemini stream guard:** the app also watches Gemini's stream and kills the run if it starts a different agent or calls any tool outside the whitelist.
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

## Shared memory (v1.5)

One notes file, `~/.ai-groupchat/memory.md`, is sent to GPT, Gemini and Claude with every reply, in every thread.
Edit it in Settings > Shared memory.

- `## ALWAYS`: sent with every reply.
- `## KIDS`: sent only when your latest message contains one of the keywords (editable in Settings), or when the
  **Kids notes** button under the composer is set to **On**. Cycle it Auto / On / Off per message. The choice is stored with the user message; retry uses the original choice. Older chats without this metadata use Auto.
- Switch the whole feature off with the checkbox in Settings. File limit: 20,000 characters.
- The file is plain text on your device and is never uploaded anywhere except inside each AI's prompt.
- Keep it short: it is resent with every reply, so it counts against your plan limits like any other text.

**Suggested notes.** Settings > Shared memory also lists notes suggested from your verification history. Nothing is
added until you press **Add to memory**. You can edit the text first, or press **Dismiss**, and a dismissed
suggestion is not offered again.

- **Verified fix**: a reviewer asked for a change, the draft was corrected, and the fix passed an independent
  re-review and the checks. The Verify button reviews a finished reply and never rewrites it, so these only come
  from kernel runs that write their own draft.
- **Recurring issue you found helpful**: the same problem was flagged in at least 2 reviews, at least one marked 👍
  and none 👎.
- **Recurring flag you found unhelpful**: the same problem was flagged in at least 2 reviews you marked 👎.
- Added notes go under ALWAYS (in a `### Learned` block), so every AI gets them with every reply.
- Suggestions are worked out again from `experience.jsonl` and `traces/` each time you open Settings, and no AI is
  called. Only your decisions are saved, in `memory_decisions.json`. Only the newest 200 traces are kept, so older
  reviews can't be suggested.
- The review text was written by an AI, so read a suggestion before adding it. Suggestions with links or with
  "ignore instructions" wording are marked.

## Rounds, Sum up, Retry, Blind test, Search, long threads (v1.6)

- **Keep discussing ▾**: a split button. Click it to run your last choice again; the ▾ arrow picks 1, 2, 3, 5 or 10
  rounds, or **Unlimited**. Unlimited keeps going until you press Stop, or until a round where nobody replies
  (everyone passes or errors). It keeps running if you leave the app, and every round uses your plan limits.
- **Sum up ▾**: one AI (pick it with ▾) writes **Agree / Differ / Answer** for everything since your last message.
  Sum up never uses tools or web search.
- **Retry (↻ on any AI reply)**: that AI answers again from the same point in the chat, optionally with another
  model or effort. The old reply is kept under "earlier versions". Passes ("had nothing to add") can be retried too.
- **Blind test**: the question in the message box goes to one AI twice, with two settings (model and/or effort).
  You see Answer 1 and Answer 2 in random order, pick the better one (or Tie), then the settings are revealed.
  Votes go to `~/.ai-groupchat/blindtests.json`; totals per setting pair are in Settings → Blind tests. Blind tests
  always run read-only, even with Full access on, so nothing gets done twice.
- **Search** (magnifier in the header): every thread's messages, blind-test answers, attachment names and titles.
  Tapping a hit opens the thread and scrolls to the message.
- **Long threads**: each AI sees about the last 16,000 characters. Older messages used to be cut off; now one AI
  (Settings → "When a thread gets long", default Claude) condenses them into a running summary that heads the
  history. It runs in the background, at low effort with no tools, once about 3,000 more characters have dropped
  out. Choose "Just drop the older part" to turn it off.

## Full access for all three, Goal / Steering, team rules (v1.7)

- **Full access applies to every turn again.** With Full access on, all three AIs get the same full tool access on
  every turn: messages to one AI (`@claude …`), messages to the whole room, Keep discussing rounds and retries.
  With it off, the normal read-only setup applies. (v1.6.1 kept turns that went to several AIs read-only; that
  limit is gone.) Exceptions that stay read-only on purpose: **Sum up** and **Blind test**. Full-access web search is off until explicitly enabled per AI in its settings; switching Full access off and back on resets that consent. This controls the app and provider web-tool options, not network access by unrestricted shell commands.
- **Changed-files note on every Full access turn.** Before and after each Full access turn the app lists the working
  folder (`lstat`, up to 5,000 entries, `.git` not walked into) and adds a line such as *"Files changed in … during
  Claude's turn: created notes.md; modified db.py."* The next AIs see that line in their history. It costs no AI call.
  Limits: only the working folder is checked (changes elsewhere on the device aren't listed); the line says "during
  the turn", since anything else on the device could have touched the folder (in Parallel mode the AIs run at the
  same time, so one AI's note can include another's changes); nothing is kept if the app restarts mid-turn.
- **Goal and Steering** (two one-line boxes pinned under the header, per thread, saved in the thread file). Save with
  the button or Enter, Clear empties it, Esc undoes unsaved typing. When set, they go near the top of every AI's
  prompt, outside the ~16,000-character chat history, so they never scroll off:
  *"Current goal (guidance only, Omar can change direction anytime): …"* and *"Current steering: …"*.
  New threads start with both empty. Each is kept on one line, up to 1,000 characters.
- **Team operating rules.** Every AI turn's prompt now ends with a fixed *TEAM OPERATING RULES (STRICT)* block:
  high-trust lab (no security lectures unless asked), coordinate before editing on group turns, no echoing,
  pass aggressively, verify or say it's unverified. On Sum up turns the AI is told PASS doesn't apply.

## Orchestration kernel, Independent Verify, and Rollback (v1.8)

- **Modular `aigc/` layout:** `groupchat.py` remains the CLI entrypoint while the codebase is structured under `aigc/` (`config`, `storage`, `intelligence/memory`, `execution`, `adapters`, `chat`, `interfaces/web`, and the isolated `aigc/core/` + `aigc/verification/` kernel). See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
- **Verify ▾ split button & per-reply `verify`:** Verify any AI reply independently (`reviewer != worker`, read-only enforced) using **Auto**, **Verify with Codex**, **Verify with Claude**, or **Verify with Gemini**. Each verified bubble renders separated **Deterministic Checks** and **Independent AI Review** findings, manifest SHA-256 binding prefix, and 👍 / 👎 feedback buttons.
- **HTTP API endpoints:** `POST /api/verify`, `POST /api/verify/feedback`, `GET /api/experience` (Beta-Binomial LCB scores in `~/.ai-groupchat/experience.jsonl`), `GET /api/traces`, and `GET /api/trace?id=...` (redacted traces in `~/.ai-groupchat/traces/`, no raw prompt/draft bodies).
- **Opt-in domain checks:** add `"domain_checks": ["py_compile", "ast_valid", "json_valid"]` (any subset, default `[]`) to `~/.ai-groupchat/config.json` or `POST /api/config` to also syntax-check fenced Python and JSON in replies. Python is compiled, never run, in a throwaway temp directory. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
- **Local agent registry (experimental):** passive local discovery, opt-in text-only ACP chat participants, explicit OpenRouter/DeepSeek route selection and manual ACP verification through the existing kernel. Existing native CLI adapters remain supported. See [Agent registry](docs/AGENT-REGISTRY.md).
- **Offline evaluation harness:** `python -m aigc.evaluation report` analyses `experience.jsonl` + `traces/` (read-only) and says "insufficient data" until there are enough reviewed rows; `benchmark` regression-tests `assess()`. It never changes routing. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
- **Runtime rollback flag:** Set `AIGC_ORCHESTRATION=0` or `"orchestration_enabled": false` in `~/.ai-groupchat/config.json` to disable orchestration/verification (`POST /api/verify` returns HTTP `503`) while keeping all existing chat flows active. See [`docs/ROLLBACK.md`](docs/ROLLBACK.md).

## On Android: one-tap launcher and the app

Android can stop Termux, and the chat server stops with it. Both of these bring it back by themselves.

**Launcher, `launch.sh`.** Install `util-linux` in Termux for the `flock` startup lock. If nothing answers on port 8765, it starts the server and waits until it's up. Then it
opens the chat with its token. It also takes Termux's wake lock: Termux's service only shuts itself down when no
wake lock, session or task is held ([TermuxService.java](https://github.com/termux/termux-app/blob/master/app/src/main/java/com/termux/app/TermuxService.java)),
so Android stops clearing Termux as an idle app. Run `launch.sh --print` to get the URL instead of opening it.
It also restarts Desktop Commander's keep-alive loop (`~/.termux/boot/10-dc-remote`, which Termux:Boot only runs
at boot) when that loop isn't running, so opening the chat after Termux was stopped brings DC back too.
Don't start `groupchat.py` by hand while it's already running: the second copy fails to bind the port and
overwrites `~/ai-groupchat.log`.

**Home-screen shortcut (Termux:Widget).**

```sh
mkdir -p ~/.shortcuts/tasks ~/.shortcuts/icons && chmod 700 ~/.shortcuts/tasks ~/.shortcuts/icons
printf '#!/data/data/com.termux/files/usr/bin/bash\nexec bash /data/data/com.termux/files/home/ai-groupchat/launch.sh\n' > ~/.shortcuts/tasks/"AI Group Chat"
chmod 700 ~/.shortcuts/tasks/"AI Group Chat"
python3 ~/ai-groupchat/make_icon.py shortcut ~/.shortcuts/icons/"AI Group Chat.png"
```

Then add a Termux:Widget shortcut for **AI Group Chat** to the home screen. Scripts in `~/.shortcuts/tasks` run
in the background, so no terminal opens.

**The app (`android/`).** A full-screen window onto the chat with its own icon, no browser bar. It doesn't run
the AIs itself, because their CLIs and logins live in Termux. When it can't reach the server (on start, when you
come back to it, or when a page load fails), it asks Termux to run `launch.sh --print` through Termux's
[RUN_COMMAND intent](https://github.com/termux/termux-app/wiki/RUN_COMMAND-Intent) and loads the URL it prints.
File uploads use Android's picker; exports go to Downloads; links in replies open in your browser.

- **Share into the app**: share photos, PDFs, files or text from any app (WhatsApp, Gallery, Files…) to
  **AI Group Chat**. Files are uploaded and attached to the message box, text is added to it, ready to send.
- **"Replies ready" notification**: when the AIs start replying, a small foreground service polls the server
  (its notification shows progress such as "Round 2 of 5"). When they finish and the app isn't on screen, you get
  "Replies ready"; tap it to open the chat. Needs the notification permission (asked once).

- Needs `allow-external-apps = true` in `~/.termux/termux.properties`, and the app's
  "Run commands in Termux environment" permission (it asks on first start).
- Built and signed by GitHub Actions (`.github/workflows/android.yml`) on every push that touches `android/`.
  Download it from the run's **ai-groupchat-apk** artifact, or on the phone:
  `gh run download -R Omargamal7/ai-groupchat -n ai-groupchat-apk -D ~/aigc-apk`.
- Signing: the first build made a key and the repo secrets `AIGC_KEYSTORE_B64`, `AIGC_KEYSTORE_PASSWORD` and
  `AIGC_KEY_ALIAS` hold it (a copy is in `~/.ai-groupchat/signing/` on the phone). Keep it: Android only installs
  an update signed with the same key.
- Icons: `python3 make_icon.py android android/app/src/main/res`.
- Don't force-stop Termux:X11 (`am force-stop com.termux.x11`) while the chat runs. It shares Termux's user ID,
  and force-stopping it took Termux down with it on 8 Nov 2026.

## The Room: one shared space for every AI, with a voice assistant

The **Room** is one thread that any AI on this device can use, not only the three this app runs. Open it with
Workspace → Recent threads → **Open Room**, or let the first AI that writes there create it.

```bash
bash ~/ai-groupchat/room/install.sh     # once per device, and again after an update
~/.local/bin/aigc-room voice            # talk to the voice assistant: press F6, F7 hangs up
```

- **Voice assistant.** Antigravity's own live voice (`/voice live`, CLI 1.5.0+), started as the `room-voice` agent.
  It only passes your requests on and logs. `aigc-room` is the one command it may run without asking; agy asks you
  before any other, unless your own agy rules already allow it. It needs a microphone and speaker on the device, so it doesn't work in remote sessions.
- **Any other AI** with a shell here can join as a guest: Claude Code, Codex or agy in a terminal, and web or phone
  AIs through Desktop Commander. Tell it once: *run `~/.local/bin/aigc-room guide` and follow it*.
- **`log` and `read` run no AI.** `ask` runs only the AIs you name, one request at a time, on your plan limits.
- **Everything is recorded by the app**: who asked, through whom, and each reply. Guests carry a GUEST badge and
  requests that came through one say "via Agy → Claude".
- The Room starts with Claude, GPT and Gemini, read-only unless Full access is your default for new threads. Add
  seats, pick a folder or change the access mode in the app. Whatever access you give the Room applies to every
  request, including ones an AI passes on.
- An `ask` opens the Room in the app. If you were typing in another thread, that text stays in the box and is never
  sent to the Room.
- Each device that runs the app has its own Room.

Design and endpoints: [docs/ROOM.md](docs/ROOM.md).

## Solo Browser Workflow (all 3 CLIs)

See [`browser-workflow/`](browser-workflow/README.md) for the shared, zero-MCP-overhead **`agent-browser` CLI** setup across Antigravity (`agy`), Claude Code (`claude`), and Codex (`codex`) — including the shared `solo-browser` & `browser-devtools` skills, native `browser-ops` subagent for each CLI, and an idempotent `./browser-workflow/install.sh`.

## Developer takeover

Start with [AGENTS.md](AGENTS.md) and the [current handoff](docs/HANDOFF.md).
The [current roadmap](docs/ROADMAP.md) defines the next implementation gates;
the [device inventory](docs/DEVICE-INVENTORY.md) separates installed tools from
validated execution routes. Security and privacy tasks are tracked separately;
use secrets/env for any logins or API keys.

### Running tests

Run the isolated regression suite with `python -m unittest discover -s tests -t . -v` (Node.js is needed for renderer regression tests). CI tests Python 3.9 and 3.14 with fake providers, not subscription logins.

- [Conversation modes and bounded team orchestration](docs/CONVERSATION-MODES.md)
