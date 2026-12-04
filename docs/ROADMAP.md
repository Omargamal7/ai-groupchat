# Current development roadmap

Updated 2026-12-04 (post-0dbd0053 UI efficiency Steps 1–6 + mention picker).
The goal is a modular, lightweight local agent workbench, not another full
framework merged into the application. Preserve optional orchestration.
Security and privacy tasks are handled separately; use secrets/env for any
logins or API keys.

| Priority | Deliverable | Acceptance gate |
|---|---|---|
| **Next (v1 Done)** | Builder → cross-vendor reviewer loop | After a builder seat produces a change, a read-only reviewer from a different vendor reviews the diff (passed inline, tools forbidden); the third vendor is tie-breaker or fallback when the reviewer fails or disagrees; findings appear in the thread with Stop/cancel honored; never auto-merges or pushes; deterministic tests with fake CLIs, no real inference |
| P1 (Done) | Global Agent Manager | Discover installed CLIs/ACP/RPC/local endpoints on explicit scan; list version, transport, provider/model, auth status, price class and health separately; approve/register individual routes with local configuration; revoke cleanly; model catalog and Free preset work across all modes |
| P2 (Partly done) | Local execution adapters | Done: slices 2.0–2.3 (Pi RPC, Goose/Kilo ACP, Codex app-server RPC). Remaining: Kimi (pending `kimi login --region global` on pong), Kiro, direct OpenRouter CLI, `dsh`, Gemini API. Original gate: Validate Kimi login/ACP on pong; negotiate Kilo and Goose; integrate Pi RPC with tools disabled, exact model confirmation and cancellation; repair/verify Codex ACP on pong or use native RPC; support ORI, DeepSeek Harness, Gemini API and other proven transports where useful; add each adapter only with its own test gates |
| P3 | Account/budget identity | Provider/account/credential-source metadata (using secrets/env for keys); actual usage and rate limits where available; separate subscription/free/API pools; durable per-thread billing policy, budget limits and explicit fallback opt-in; no same-pool double-counting or false independent-review claims |
| P4 | Team workflow expansion | Optional coordinator/scheduler and reusable role presets; persistent sessions only when supported; validated task dependencies, bounded parallelism, cancellation and retry/correction/reverification loops; Team MCP injection only under explicit tool and workspace configuration; clean activity UI and final-answer synthesis |
| P5 | Multi-host execution | Laptop/pong discovery, resource-aware scheduling and explicit host/route selection; lazy process startup, bounded RAM/concurrency, reconnect/cleanup; read-only status by default |
| P6 | Verification and usability | Done: incremental streaming DOM updates, visibility-aware polling, Activity pane, inline `@` mention picker, keyboard shortcuts, per-agent Skip. Remaining: review relevant context/artifacts, stronger evidence and correction feedback, per-thread drafts, accessible model/role pickers, retention/trash and controlled memory learning; evaluate via held-out fake/offline replay before changing routing priors |

P1 and P2 slices 2.0–2.3 are implemented. The next feature is the
Builder → cross-vendor reviewer loop; the remaining P2 adapters follow.
Do not expand scope into P4–P6 before the corresponding interfaces and gates
are ready. Use existing kernel contracts, avoid large framework imports.

## Review loop suggested slices

1. Pick the reviewer from the builder's vendor: GPT → Gemini or Claude, and so on;
   seats map to their base CLI (`config.base_cli`). Same-vendor review is never
   reported as independent.
2. Pass the diff inline and forbid tools. Tested manually on pong: `agy --mode plan`
   with a diff file path hangs waiting for file-read permission, while
   `agy --output-format text --print-timeout 120s -p "...Do NOT run any tools. $DIFF"`
   works; run Codex reviews as `exec -s read-only --ephemeral --skip-git-repo-check`.
3. Bound diff size, call count and time; Stop cancels the reviewer subprocess tree.
4. Use the third vendor only on reviewer failure or an explicit disagreement.
5. Show findings in the thread; the user decides whether to apply them. No
   automatic fixes, merges or pushes.
6. Tests: fake CLIs for each vendor pair, oversize diff, reviewer failure → fallback,
   Stop mid-review, and no call when no other vendor is available.

## Operating constraints

All phases require isolated regression tests and incremental commits. Preserve
native chat and user history. Explicitly report live inference vs mocked results,
account cost implications, device-specific approvals and deployment status.
