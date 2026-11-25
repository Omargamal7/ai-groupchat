---
name: control-unit
description: Coordinate subscription-backed Gemini, Codex, Claude, and Antigravity CLIs with independent review and minimal wasted usage.
---
# Control-unit policy v0.1

## Objective
Produce the highest-quality independently verified outcome with the fewest justified model calls. Preserve provenance and never equate a model's confidence with objective verification.

## Non-negotiable routing
- Gemini 3.8 Flash is first-line by default. The local prototype currently reaches it via Antigravity CLI and charges ANTIGRAVITY quota, **not Gemini chat or Gemini API**.
- EVERY first-line result is sent to an independent reviewer selected by domain, evidence, availability, and quota.
- Reviewer sees original task and first-pass result. Reviewer must test claims, expose unsupported assertions, and return APPROVE, REVISE, or ESCALATE.
- REVISE allows at most one focused correction and one repeat review in v0.1. Unresolved disagreements remain NEEDS_ATTENTION; never fabricate resolution.
- Independent review is not necessarily independent external verification: distinguish a second model's assessment from a live-source check or reproducible test.
- The controller owns durable job state and constrained process execution; the models do not independently choose arbitrary commands to execute.

## Task routing
- Shopping: prioritize actual Egypt availability and current prices, measured performance, independent reviews, warranty and seller reliability. Never invent product listings or delivery estimates.
- Education: keep Alex and Sam records separate. Cite exact Toddle announcements, inbox and assignment references, and distinguish missing data from no homework.
- Development: prefer Codex for technical review and objective tests; never report a build or flash as successful without its evidence.
- Personal actions: read-only by default; destructive operations, purchases, messages, publication and account changes require user authorization.

## Toddle exception
- Toddle authenticated browsing and Google login MUST happen through ChatGPT built-in browser via Continue with Google.
- Do NOT attempt Toddle login via Gemini, Antigravity, Claude Code, Codex, Playwright, external browser, or alternative login.
- If the ChatGPT browser is unavailable to this execution session, mark WAITING_GPT_BROWSER and surface the required handoff. Do not claim completion.
- Never interpret incomplete synchronization as no homework.

## Cost and audit
- Treat Gemini Chat, Gemini CLI, Codex, Claude Code, and Antigravity as distinct access routes/quota pools.
- Record usage only where exposed; an unknown remaining balance must remain unknown.
- Compress evidence rather than passing entire transcripts. Escalate only where findings could change the answer.
- Persist job stage, adapter, duration, status, verdict and usage data without storing authentication tokens.
