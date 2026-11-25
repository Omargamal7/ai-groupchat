# ORCTL — Gemini-first Multi-Agent Control Unit (prototype v0.1)

Location: Termux `~/orchestrator/`
Entry point: `~/.local/bin/orctl`

## Commands

- `orctl doctor` — inspect available adapters and quota pool labels
- `orctl run --dry-run "Compare earbuds on Noon"` — preview routing without model usage
- `orctl run "Explain Python subprocess exit codes"` — Gemini 3.8 Flash Low first pass, automatically reviewed
- `orctl status` — list recent jobs
- `orctl show JOB_ID` — read a saved result without new model calls
- `orctl usage` — reported token totals per provider pool (NOT remaining quota)
- `orctl health` — check temporarily unavailable reviewers
- `orctl resume JOB_ID` — reuse the saved Gemini first pass and any available earlier review, rather than repeating those model calls
- `python3 -m unittest test_orctl -v` — seven offline state-machine tests

## Current accounts and quota handling

First pass: Antigravity CLI model `gemini-3.8-flash-low`. This spends Antigravity's quota, NOT Gemini Chat's quota.
Codex review: `codex-termux` launcher, using the existing Termux proxy and ChatGPT login.
Claude Code review: authenticated Pro session now works when launched with isolated empty MCP settings, tools disabled, and a limited system prompt. A live review returned REVISE in about 12 seconds. Its quota is separate from Antigravity.
Antigravity Sonnet and GPT-OSS review: configured but reported individual quota exhaustion. Cooldowns use reported reset times. Usage reporting distinguishes cache-read, uncached input, and output tokens; this is not the remaining subscription quota.
Gemini CLI login: not installed and consumer OAuth eligibility is unconfirmed. No paid API key is used.

## Architecture

Subprocess adapters launch models under a read-only/plan-mode policy; first-pass output is passed to an independent reviewer. APPROVE delivers an accepted result, REVISE triggers one correction and one repeat review, ESCALATE or unsupported results lead to an explicit attention state. SQLite holds local task history; `state/` is private to the Termux user.

This is a prototype: agent skill rules, initial routing, limited fallback, token reporting and failure isolation are implemented; model competence-based adaptive routing, multi-model debate, dynamic remaining quotas, production cross-device operation and the ChatGPT built-in-browser handoff are not implemented.

## Toddle restriction

Any Toddle request is recorded as WAITING_GPT_BROWSER. Toddle authentication must use the ChatGPT built-in browser and Continue with Google; never login through CLI or a headless/browser automation fallback. This prototype does not automatically read Toddle or authenticate.

## Safety

No API keys are used. Selected API key environment variables are stripped from child processes.
Models run with read-only / plan-mode constraints. All purchases, publishing, flashing, destructive file changes or account actions remain outside v0.1 and require approval.
The browser + connector entry point is optional; CLI operation is local. Toddle and Alex/Sam school homework automatically use the browser-gated route even without the word Toddle. A compact CORE.md policy is injected into model prompts; the full SKILL.md remains the orchestration reference.
